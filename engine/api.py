"""The HTTP server: the agents' tools (hx), the page's reads, the person's steering, and the checks of a finding."""
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import schedule, target, usage
from .graph import Graph

ROOT = Path(__file__).resolve().parents[1]
TASKS = Path(os.environ.get("HADES_TASKS") or ROOT / "tasks")
LAUNCHERS = ROOT / "launchers.json"
PAGE = Path(__file__).resolve().with_name("page.html")
PLURAL = {"entry": "entries", "file": "files", "function": "functions"}
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
ENGINES = {}  # task id -> run.Engine
START = threading.Lock()
GRAPHS, TOKENS, CHECKING = {}, {}, {}  # task -> Graph; token -> task; task -> the lock one finding's checks hold
LOCK = threading.Lock()
REPRODUCES = re.compile(r"^REPRODUCES: (.+?) \| ", re.M)
SETTING = {"recipe": str, "loop": str, "workers": int, "planner_min": (int, float), "worker_min": (int, float), "spend": int,
           "hours": (int, float), "continuous": bool, "prove": bool, "refute": bool, "refute_recipe": str,
           "model": str, "refute_model": str}


class Refused(Exception):
    """A request answered with an error: (status, reason)."""


def folder(task):
    must(isinstance(task, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", task) and (TASKS / task / "task.json").is_file(), 404, "no task %r" % (task,))
    return TASKS / task


def graph(task):
    with LOCK:
        if task not in GRAPHS:
            GRAPHS[task] = Graph(folder(task) / "graph.db")
        return GRAPHS[task]


def task_json(task):
    return json.loads((folder(task) / "task.json").read_text(encoding="utf-8"))


def write_task(task, info):
    """Replace task.json whole, so a reader never sees half of it."""
    new = folder(task) / "task.json.new"
    new.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    os.replace(str(new), str(folder(task) / "task.json"))


def task_ids():
    return sorted(p.parent.name for p in TASKS.glob("*/task.json")) if TASKS.is_dir() else []


def state(task):
    e = ENGINES.get(task)
    g = graph(task)
    return e.state if e else ("paused" if g.get_meta("paused") == "1" else g.get_meta("ended") or "idle")


def by_token(token):
    """(task, run) for a run under way, from its X-Run token."""
    must(token, 401, "no X-Run token")
    for task in ([TOKENS[token]] if token in TOKENS else []) + task_ids():
        run = graph(task).run_by_token(token)
        if run:
            TOKENS[token] = task
            return task, run
    raise Refused(401, "the token names no run under way")


def run_log(task, run, most=200000, kind="log"):
    """A run's output (or, with kind "brief", what it was told), its last most bytes, saying how many were left out."""
    must(isinstance(run, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,40}", run), 400, "a run is named like p1 or w3")
    path = folder(task) / "runs" / (run + (".brief" if kind == "brief" else ".log"))
    must(path.is_file(), 404, "no output of run %s" % run)
    with open(str(path), "rb") as f:
        size = f.seek(0, 2)
        f.seek(max(0, size - most))
        text = f.read().decode("utf-8", "replace")
    return ("(the first %d bytes are left out)\n" % (size - most) if size > most else "") + text


# ---------- the checks
def artifact_hash(path):
    """A short hash of the artifact and of the input_file or exploit_file it names beside it."""
    raw = path.read_bytes()
    h = hashlib.sha256(raw)
    try:
        given = json.loads(raw.decode("utf-8"))
    except ValueError:  # UnicodeDecodeError is one
        given = None
    for key in ("input_file", "exploit_file"):
        name = given.get(key) if isinstance(given, dict) else None
        f = (path.parent / name).resolve() if isinstance(name, str) else None
        if f and f.is_file() and path.parent.resolve() in f.parents:
            h.update(b"\0" + key.encode() + b"\0" + f.read_bytes())
    return h.hexdigest()[:16]


def keep(task, name, path):
    """Copy a finding's artifact, and the input_file or exploit_file it names beside it, to findings/<name>/ in the task."""
    there = folder(task) / "findings" / name
    there.mkdir(parents=True)
    shutil.copy2(str(path), str(there / path.name))
    try:
        given = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        given = {}
    for key in ("input_file", "exploit_file"):
        name = given.get(key) if isinstance(given, dict) else None
        f = (path.parent / name).resolve() if isinstance(name, str) else None
        if f and f.is_file() and path.parent.resolve() in f.parents:
            (there / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(f), str(there / name))
    return there / path.name


def one_check(check, home, artifact, where, env):
    """(verdict, output) of one check: exit 0 passed, 2 could not run (tried up to 3 times, then error), else failed."""
    fill = {"{python}": sys.executable, "{kit}": str(target.KIT), "{task}": str(home)}
    command = [re.sub(r"\{python\}|\{kit\}|\{task\}", lambda m: fill[m.group(0)], str(a)) for a in check.get("command") or []] + [str(artifact)]
    minutes = check.get("timeout_min") or max(20, -(-target.load(home)[0].get("seconds", 20) * 8 // 60) + 10)
    out = ""
    for _ in range(3):
        try:
            done = subprocess.run(command, cwd=str(where), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, timeout=minutes * 60)
        except subprocess.TimeoutExpired:
            return "error", "the check did not finish in %s minutes" % minutes
        except OSError as e:
            return "error", "the check could not start: %s" % e
        out = done.stdout.decode("utf-8", "replace")[-4000:]
        if done.returncode != 2:
            return ("passed" if done.returncode == 0 else "failed"), out
    return "error", out


KIT_WORDS = (("claim it on its own Results line, without [", "claim it with hx finding, without --further ["),
             (" If this takes that claim further, start its Results line with [", " If this takes that claim further, claim it with hx finding --further ["),
             ("the sanitizer build (the target names no release build)", "the target as built here (it names no release build)"))


def run_checks(task, finding_id, artifact_path, folder_path, url=None):
    """Run the task's checks on one finding, record each with add_check and settle it. The required checks run in
    order and stop at the first that does not pass; the extra checks run only when every required one passed.
    Returns (status, [(name, verdict, output, required)])."""
    home, g = folder(task), graph(task)
    info = task_json(task)
    checks, nosource = info.get("checks") or target.kit_checks(), info.get("nosource")
    env = dict(os.environ, HADES_CLAIM="k%d" % finding_id, PROJECT_VIEW_URL=url or "http://127.0.0.1:8765")
    done, fault = [], None

    def one(check, required):
        name = str(check.get("name") or "check")
        verdict, out = one_check(check, home, artifact_path, folder_path, env)
        for old, new in KIT_WORDS:  # the kit's sentences name the old loop's ways; the record holds the engine's
            out = out.replace(old, new)
        if nosource:  # no sanitizer speaks for a program with no source
            out = out.replace("no sanitizer report (exit", "the target did not die of a fault signal (exit")
        g.add_check(finding_id, name, verdict, out, required)  # recorded at once: distinct reads the earlier verdicts
        done.append((name, verdict, out, required))
        return verdict, (REPRODUCES.search(out) if verdict == "passed" else None)

    required = [c for c in checks if c.get("required", True) is not False]
    for check in required:
        verdict, found = one(check, True)
        fault = fault or (found.group(1) if found else None)
        if verdict != "passed":
            break
    status = "confirmed" if required and all(d[1] == "passed" for d in done) else "rejected"
    g.settle_finding(finding_id, status, fault=fault)
    if status == "confirmed":
        for check in [c for c in checks if c.get("required", True) is False]:
            one(check, False)
    return status, done


# ---------- what an agent reads
def overview(task):
    """The task as it stands, in the words the planner's brief uses."""
    from . import briefs
    e = ENGINES.get(task)
    return briefs.overview(task_json(task), graph(task), e.left() if e else "The task is not running.")


def asset_lines(g, q):
    rows = g.assets(untested=bool(q.get("untested")), match=q.get("match") or None)
    out = ["[%d] %s %s%s %s%s%s" % (a["id"], a["kind"], a["key"].split(":", 1)[1], " (%d lines)" % a["lines"] if a["lines"] else "",
                                    "touched" if a["tested"] else "untouched", "" if a["in_scope"] else ", out of scope",
                                    ", findings " + " ".join("[%d]" % f for f in a["findings"]) if a["findings"] else "") for a in rows[:3000]]
    return "\n".join(out + (["(%d more)" % (len(rows) - 3000)] if len(rows) > 3000 else [])) or "(no assets)"


def node_text(g, id):
    n = g.node(id)
    if not n:
        raise Refused(404, "no node [%s]" % id)
    out = ["[%d] %s, %s, by %s, %s" % (n["id"], n["kind"], n["status"] or "-", n["by"], time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(n["ts"]))), n["text"]]
    out += ["%s: %s" % (k, n[k]) for k in ("priority", "tries", "result", "artifact", "folder", "hash", "fault", "proof", "findings") if n.get(k) not in (None, "")]
    if n.get("refute"):  # one more model's argument, not a check
        out.append("refuter %s says the sentence %s: %s" % (n["refute"]["by"], n["refute"]["verdict"], n["refute"]["text"]))
    out += ["parent [%d] %s (%s, %s): %s" % (p["id"], p["kind"], p["edge"], p["status"] or "-", p["text"][:200]) for p in n["parents"]]
    out += ["child [%d] %s (%s, %s): %s" % (c["id"], c["kind"], c["edge"], c["status"] or "-", c["text"][:200]) for c in n["children"]]
    out += ["asset [%d] %s" % (a["id"], a["key"]) for a in n["assets"]]
    for c in n["checks"]:
        out += ["", "check %s: %s%s" % (c["name"], c["verdict"], "" if c["required"] else " (extra)"), c["detail"] or "(no output)"]
    return "\n".join(out)


def traces(task, text):
    """The lines of every run's output that hold text, any case: a plain search, so no pattern can stall the server."""
    must(text and len(text) <= 200, 400, "a text of 1 to 200 characters")
    hits, scanned, want = [], 0, text.lower()
    logs = sorted((folder(task) / "runs").glob("*.log"), key=lambda p: p.stat().st_mtime)
    for p in logs:
        with open(str(p), "rb") as f:
            for n, raw in enumerate(f, 1):
                scanned += 1
                line = raw[:2000].decode("utf-8", "replace").rstrip("\n")
                if want in line.lower():
                    hits.append("%s:%d: %s" % (p.stem, n, line[:300]))
                if len(hits) >= 200 or scanned >= 300000:
                    return "\n".join(hits + ["(stopped after %d matches and %d lines)" % (len(hits), scanned)])
    return "\n".join(hits) or "(no match in %d lines of %d runs)" % (scanned, len(logs))


def research(task):
    """One row per finding, in the shape kit/vr.py's record, shown and distinct read."""
    g, rows = graph(task), []
    snap = g.snapshot()
    checks = {}
    for c in snap["checks"]:
        checks.setdefault(c["finding"], {})[c["name"]] = {"verdict": c["verdict"], "detail": c["detail"], "live": True}
    for n in snap["nodes"]:
        if n["kind"] == "finding":
            # "supported" is a legacy record label. No check grades the author's prose.
            rows.append({"id": "k%d" % n["id"], "text": n["text"], "claim_verification": "not_assessed",
                         "artifact": n.get("artifact"), "folder": n.get("folder"),
                         "born": n["ts"], "status": "supported", "further": "k%d" % n["further"] if n.get("further") else None, "checks": checks.get(n["id"], {}),
                         "bucket": {"confirmed": "confirmed", "rejected": "not_passed"}.get(n["status"], "checking")})
    return rows


# ---------- the routes
def num(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        raise Refused(400, "%r is not a number" % (v,))


def listed(body, key):
    v = body.get(key) or []
    return v if isinstance(v, list) else must(False, 400, "%s is a list" % key)


def must(ok, status, reason):
    """ok, or the request refused with reason."""
    if not ok:
        raise Refused(status, reason)
    return ok


ROLE = {p: "planner" for p in ("/api/intent", "/api/cancel", "/api/todo", "/api/prove")}
ROLE.update({p: "worker" for p in ("/api/finding", "/api/done")})
ROLE["/api/refute"] = "refuter"
READS = {"/api/overview": lambda task, g, q: overview(task), "/api/assets": lambda task, g, q: asset_lines(g, q),
         "/api/node": lambda task, g, q: node_text(g, num(q.get("id"))), "/api/traces": lambda task, g, q: traces(task, q.get("q")),
         "/api/trace": lambda task, g, q: run_log(task, q.get("run"))}
WRITES = {  # each returns what the run is told, which is also the activity line
    "/api/asset": lambda g, r, b, t: must(b.get("kind") == "function" and str(b.get("name") or "").strip() and b.get("file"), 400, "an asset here is a function with its file")
    and "function [%d] recorded" % g.add_asset("function", str(b["name"]).strip()[:200], file=str(b["file"])),
    "/api/intent": lambda g, r, b, t: "intent [%d] queued" % g.add_intent(t, r["id"], assets=listed(b, "assets"), priority=num(b.get("priority", 3)),
                                                                        parents=[num(p) for p in listed(b, "parents")]),
    "/api/cancel": lambda g, r, b, t: must(g.cancel_intent(num(b.get("id"))), 409, "[%s] is not a queued intent" % b.get("id")) and "intent [%s] cancelled" % b["id"],
    "/api/prove": lambda g, r, b, t: must(g.prove_goal([num(f) for f in listed(b, "findings")], t, r["id"]), 409, "no goal is open")
    and "the goal is proven with %s" % ", ".join("[%s]" % f for f in b["findings"]),
    "/api/fact": lambda g, r, b, t: fact(g, r, b, t),
    "/api/done": lambda g, r, b, t: must(g.finish_intent(r["intent"], "failed" if b.get("failed") else "done", t), 409, "intent [%d] is not running" % r["intent"])
    and "intent [%d] is %s" % (r["intent"], g.node(r["intent"])["status"])}


def fact(g, run, body, text):
    """A worker's fact goes under its intent, a planner's under the goal."""
    under = run.get("intent")
    if not under:
        must(run["role"] == "planner", 409, "this run holds no intent")
        under = must(([n["id"] for n in g.nodes("goal")] or [0])[-1], 409, "the task has no goal")
    id = g.add_fact(text, run["id"], under, assets=listed(body, "assets"))
    on = g.anchored(id)  # said back, because an address given as an asset becomes the function it is in
    return "fact [%d] recorded under %s [%d]%s" % (id, "intent" if run.get("intent") else "the goal", under, ", on " + ", ".join(on) if on else "")


def agent(self, task, run, path, q, body):
    g, need = graph(task), ROLE.get(path)
    must(not need or run["role"] == need, 403, "%s only" % need)
    g.set_meta("spoke:" + run["id"], "1")
    if path == "/api/overview" and run["role"] == "planner":
        g.set_meta("planner_saw", g.version())
    must(need != "worker" or run.get("intent"), 409, "this run holds no intent")
    if path in READS:
        return READS[path](task, g, q)
    must(run["role"] != "refuter" or path == "/api/refute", 403, "a refuter writes one thing: hx refute")
    text = str(body.get("text") or "").strip()[:20000]
    must(text or path in ("/api/asset", "/api/cancel", "/api/todo"), 400, "text is empty")
    if path == "/api/todo":
        g.set_meta("todo", text)
        return "todo list saved"
    if path == "/api/finding":
        return finding(self, task, run, text, body)
    if path == "/api/refute":
        fid = must(num(g.get_meta("refuting:" + run["id"]) or 0), 409, "this run holds no finding")
        try:
            g.add_refute(fid, body.get("verdict"), text, run["id"])
        except ValueError as e:
            raise Refused(400, str(e))
        said = "finding [%d]: the refuter says its sentence %s" % (fid, {"holds": "holds", "overstated": "is overstated", "wrong": "is wrong"}[body["verdict"]])
        g.log(said + ": " + text[:200], run=run["id"])
        return said + ". The checks' verdicts stay as they are."
    must(path != "/api/prove" or (task_json(task).get("settings") or {}).get("prove"), 409,
         "this task's goal is not closed by one finding (its prove setting is off)")
    said = WRITES[path](g, run, body, text)
    g.log(said + (": " + text[:200] if text and path != "/api/prove" else ""), run=run["id"])
    return said


def finding(self, task, run, text, body):
    """Record a finding and run its checks now: the reply holds every check's verdict and output."""
    g, rid = graph(task), run["id"]
    work, path = (folder(task) / "work" / run["slot"]).resolve(), Path(str(body.get("artifact") or ""))
    path = path.resolve() if path.is_absolute() else None
    must(path and work in path.parents and path.is_file(), 400, "the artifact %s is not a file inside this run's work folder %s" % (body.get("artifact"), work))
    with LOCK:
        lock = CHECKING.setdefault(task, threading.Lock())
    further = num(body["further"]) if body.get("further") is not None else None
    with lock:  # one finding's checks at a time: distinct compares with the findings before it
        must(g.get_meta("seal") in (None, target.seal(folder(task))), 409, "the task's src/ or target.json has changed since the task was made: "
             "the checks build and run what is there, so no finding is checked until it is put back or the task is made again")
        digest, assets = artifact_hash(path), listed(body, "assets")
        try:  # the entry the artifact goes in through is an asset this finding tested, whether or not the run named it
            entry = json.loads(path.read_text(encoding="utf-8")).get("entry")
            assets += [a["id"] for a in g.assets(kind="entry") if a["name"] == entry and a["id"] not in assets and a["name"] not in assets]
        except (OSError, ValueError, AttributeError):
            pass
        kept = keep(task, "%s-%x" % (digest, time.time_ns() % (1 << 32)), path)  # the checks run on a copy the run cannot change under them, and the record keeps it
        fid = g.add_finding(text, rid, run["intent"], str(kept), str(kept.parent), digest, assets=assets, further=further)
        g.log("finding [%d]: %s" % (fid, text[:200]), run=rid)
        status, done = run_checks(task, fid, str(kept), str(kept.parent), "http://127.0.0.1:%d" % self.server.server_address[1])
    g.log("finding [%d] %s" % (fid, status), run=rid)
    out = ["finding [%d] is %s" % (fid, status)]
    out += ["the check %s could not run (3 tries), so the finding is rejected; nothing was said about the artifact" % d[0] for d in done if d[1] == "error" and d[3]]
    for name, verdict, detail, required in done:
        out += ["", "== %s: %s%s" % (name, verdict, "" if required else " (extra check)"), detail.strip() or "(no output)"]
    return "\n".join(out)


def interruption(record, graph, attached):
    """Read-only context for saved runs left open with no coordinator."""
    if attached:
        return None
    unfinished = [r for r in record["runs"] if r.get("ended") is None and not r.get("void")]
    if not unfinished:
        return None
    last = max(float(graph.get_meta("beat") or 0), max(r["started"] for r in unfinished))
    return {"count": len(unfinished), "last_seen": last}


def tasks_list():
    out = []
    for t in task_ids():
        g, info = graph(t), task_json(t)
        attached = t in ENGINES
        summary = g.summary()
        summary["interruption"] = interruption(summary, g, attached)
        if not attached:
            summary["runs"] = []
        out.append(dict(summary, id=t, state=state(t), coverage=g.coverage(), spent=g.spent(attached), about=info.get("about") or "",
                        nosource=bool(info.get("nosource")), limit={k: (info.get("settings") or {}).get(k) or 0 for k in ("spend", "hours")}))
    return out


def command_of(recipe, model=""):
    """An agent's command from launchers.json with the model put in. An argument that is {model}, and the flag before it,
    are left out when no model is named: the agent then uses its own default."""
    try:
        command = [str(a) for a in json.loads(LAUNCHERS.read_text(encoding="utf-8"))[recipe]["command"]]
        must(command, 400, "")
    except (OSError, ValueError, KeyError, TypeError, Refused):
        raise Refused(400, "no agent %r with a command in %s" % (recipe, LAUNCHERS))
    must(not model or any("{model}" in a for a in command), 400,
         "the agent %r takes no model: its command in %s has no {model}" % (recipe, LAUNCHERS))
    out = []
    for a in command:
        if a == "{model}" and not model:
            if out and out[-1].startswith("-"):
                out.pop()
            continue
        out.append(a.replace("{model}", model))
    return out


TRY = "Reply with the one word ready and nothing else. Run no command and write no file.\n"


def try_agent(recipe, model="", limit=180):
    """Run an agent once on a one-line brief, in an empty folder: whether it starts, and what it prints. It spends a little usage."""
    import tempfile
    command = command_of(recipe, model)
    with tempfile.TemporaryDirectory(**({"ignore_cleanup_errors": True} if sys.version_info >= (3, 10) else {})) as d:
        brief = Path(d) / "try.brief"
        brief.write_text(TRY, encoding="utf-8")
        cmd = [a.replace("{brief_file}", str(brief)).replace("{shared}", d) for a in command]
        began = time.time()
        try:
            with open(str(brief), "rb") as stdin:
                p = subprocess.run(cmd, cwd=d, stdin=subprocess.DEVNULL if any("{brief_file}" in a for a in command) else stdin, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, timeout=limit)
            code, out = p.returncode, p.stdout.decode("utf-8", "replace")
        except subprocess.TimeoutExpired as e:
            code, out = None, (e.stdout or b"").decode("utf-8", "replace") + "\nno answer in %d seconds" % limit
        except OSError as e:
            code, out = None, "the command could not start: %s" % e
    tail = "\n".join(out.strip().splitlines()[-12:])[-1500:]
    return {"ok": code == 0 and "ready" in out.lower(), "exit": code, "seconds": round(time.time() - began, 1), "output": tail, "command": cmd[:1]}


def person(self, path, q, body):
    if path == "/api/usage":
        history = q.get("history") == "1"
        return [dict(id=t, **usage.by_task(folder(t) / "runs", graph(t).finished_runs(), history)) for t in task_ids()]
    if path == "/api/try":
        return try_agent(str(body.get("recipe") or "claude"), str(body.get("model") or "").strip())
    if path == "/api/recipes":  # the agents a task can be run with: the names in launchers.json
        try:
            found = json.loads(LAUNCHERS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            found = {}
        return sorted(k for k, v in found.items() if isinstance(v, dict) and v.get("command")) if isinstance(found, dict) else []
    if path == "/api/recipe":  # one more agent in launchers.json; one that is there is changed by hand, not from here
        name, command = str(body.get("name") or "").strip(), body.get("command")
        must(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}", name), 400, "name: letters, digits, dot, dash and underscore, 40 at most")
        if isinstance(command, str):
            try:
                command = [a.strip('"') for a in shlex.split(command, posix=os.name != "nt")]
            except ValueError as e:
                raise Refused(400, "command: %s" % e)
        must(isinstance(command, list) and command and all(isinstance(a, str) and a for a in command) and len(json.dumps(command)) <= 4000,
             400, "command: the words of one command line")
        with START:
            try:
                found = json.loads(LAUNCHERS.read_text(encoding="utf-8"))
            except OSError:
                found = {}
            except ValueError:
                raise Refused(409, "%s is not JSON: mend it by hand" % LAUNCHERS)
            must(isinstance(found, dict) and name not in found, 409, "an agent named %r is there already: change it in %s" % (name, LAUNCHERS))
            found[name] = {"command": command}
            new = LAUNCHERS.with_name(LAUNCHERS.name + ".new")
            new.write_text(json.dumps(found, indent=2) + "\n", encoding="utf-8")
            os.replace(str(new), str(LAUNCHERS))
        return {"name": name, "command": command}
    if path in ("/api/tasks", "/api/research", "/api/new"):
        return tasks_list() if path == "/api/tasks" else research(q.get("project")) if path == "/api/research" else target.new_task(TASKS, body)
    task = q.get("task") or body.get("task")
    g, url = graph(task), "http://127.0.0.1:%d" % self.server.server_address[1]
    if path == "/api/graph":
        # The page asks every two seconds: when nothing was written since the answer it has, it is told so.
        attached = task in ENGINES
        info = task_json(task)
        n, rule = schedule.workers(dict(target.SETTINGS, **(info.get("settings") or {})))
        tag = "%d.%s.%d.%d.%d" % (g.changes(), state(task), (folder(task) / "task.json").stat().st_mtime_ns, attached, n)
        if q.get("have") == tag:
            return {"unchanged": True}
        record = g.snapshot()
        # workers: what the settings ask for at this machine's clock, and the schedule rule that gives it, if one does
        return dict(record, task=info, workers={"now": n, "rule": schedule.words(rule) if rule else None,
                                                "clock": time.strftime("%a %H:%M")}, state=state(task), coverage=g.coverage(), spent=g.spent(attached),
                    interruption=interruption(record, g, attached), todo=g.get_meta("todo") or "",
                    started=float(g.get_meta("started") or 0) or None,  # the hours limit counts from this start
                    tag=tag)
    if path == "/api/activity":
        return g.activity(num(q.get("after") or 0))
    if path in ("/api/log", "/api/overview"):  # overview: the text a run reads, for the person
        return {"text": run_log(task, q.get("run"), kind=q.get("kind") or "log") if path == "/api/log" else overview(task)}
    if path == "/api/hint":
        text = must(str(body.get("text") or "").strip(), 400, "text is empty")[:20000]
        id = g.add_hint(text, "person")
        g.log("hint [%d] from the person: %s" % (id, text[:200]))
        return {"id": id}
    if path == "/api/task":
        info = task_json(task)
        if isinstance(body.get("goal"), str) and body["goal"].strip():
            info["goal"] = body["goal"].strip()
            g.add_goal(info["goal"])
        if isinstance(body.get("rules"), str):
            info["rules"] = body["rules"]
            g.set_scope(body["rules"])
        if "schedule" in (body.get("settings") or {}):  # workers by day and hour; an empty list removes it
            try:
                info.setdefault("settings", {})["schedule"] = schedule.clean(body["settings"].pop("schedule"))
            except ValueError as e:
                raise Refused(400, "settings: %s" % e)
        for k, v in (body.get("settings") or {}).items():
            must(k in SETTING and isinstance(v, SETTING[k]) and (SETTING[k] is bool or not isinstance(v, bool)) and (k in ("recipe", "loop", "continuous", "prove", "refute", "refute_recipe", "model", "refute_model") or v >= 0),
                 400, "settings: %s is not a known setting, or not of its kind" % k)
            must(k != "loop" or v in target.LOOPS, 400, "settings: loop is one of " + ", ".join(target.LOOPS))
            info.setdefault("settings", {})[k] = v
        if "tools" in body:  # the tools the agents have that Hades cannot see: free text, never read as found
            try:
                info["tools"] = dict(info.get("tools") or {}, declared=target.declared_tools(body["tools"]))
            except ValueError as e:
                raise Refused(400, str(e))
        write_task(task, info)
        if "paused" in body:
            g.set_meta("paused", "1" if body["paused"] else "0")
        return dict(info, paused=g.get_meta("paused") == "1")
    e = ENGINES.get(task)
    if path == "/api/start":
        with START:  # two starts at once would make two engines for one task
            e = ENGINES.get(task)
            must(not (e and e.is_alive()), 409, "the task is running")
            s = task_json(task).get("settings") or {}
            command = command_of(s.get("recipe") or "claude", s.get("model") or "")
            from . import run  # loaded here, so the server runs without it
            must(not run.unbounded(s), 409, run.UNBOUNDED)
            info = task_json(task)  # what is installed where Hades runs, looked for again at each start
            info["tools"] = dict(info.get("tools") or {}, found=target.detect_tools(), checked=time.time())
            write_task(task, info)
            g.set_meta("paused", "0")
            g.set_meta("ended", "")
            # the refuter's own agent and model, where the task names them; what it leaves out is the task's
            refuter = command_of(s.get("refute_recipe") or s.get("recipe") or "claude", s.get("refute_model") or s.get("model") or "")
            e = ENGINES[task] = run.Engine(str(folder(task)), url, list(command), list(refuter))
            e.start()
            return {"state": e.state}
    if path == "/api/stop":
        must(e and e.is_alive(), 409, "the task is not running")
        e.stop()
        return {"state": e.state}
    raise Refused(404, "no route %s" % path)


POSTS = {"/api/new", "/api/recipe", "/api/try", "/api/task", "/api/hint", "/api/start", "/api/stop", "/api/todo", "/api/finding", "/api/refute"} | set(WRITES)
AGENT = set(READS) | set(ROLE) | set(WRITES)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status, obj, kind="application/json"):
        data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def handle_one(self, method):
        try:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)) if method == "POST" else b""
            host = (self.headers.get("Host") or "").strip()
            name = host[1:host.find("]")] if host.startswith("[") else host.rsplit(":", 1)[0] if host.count(":") == 1 else host
            must(name.lower() in LOOPBACK, 403, "the Host header names no loopback address")
            url = urlparse(self.path)
            path, q = url.path.rstrip("/") or "/", {k: v[-1] for k, v in parse_qs(url.query).items()}
            # A page of another site can send a form or plain text here, never JSON with this header: that is what keeps it out.
            must(method == "GET" or (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() == "application/json", 415, "POST takes Content-Type: application/json")
            body = json.loads(raw or b"{}")
            must(isinstance(body, dict), 400, "the body is a JSON object")
            if method == "GET" and path == "/":
                return self.reply(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if method == "GET" and path in ("/favicon.ico", "/favicon.svg"):
                kind = "image/svg+xml" if path.endswith(".svg") else "image/x-icon"
                return self.reply(200, PAGE.with_name(path[1:]).read_bytes(), kind)
            if (method == "POST") != (path in POSTS):
                raise Refused(405 if path.startswith("/api/") else 404, "%s %s is not a route" % (method, path))
            token = self.headers.get("X-Run")
            if path in AGENT and not (path == "/api/overview" and not token and q.get("task")):
                task, run = by_token(token)
                return self.reply(200, {"text": agent(self, task, run, path, q, body)})
            return self.reply(200, person(self, path, q, body))
        except Refused as e:
            self.reply(e.args[0], {"error": e.args[1]})
        except ValueError as e:  # the store's and the target's refusals, and a body that is not JSON
            self.reply(400, {"error": str(e)})
        except Exception as e:  # a fault in the server: said, and the server goes on
            self.reply(500, {"error": "%s: %s" % (type(e).__name__, e)})

    do_GET = lambda self: self.handle_one("GET")  # noqa: E731
    do_POST = lambda self: self.handle_one("POST")  # noqa: E731


def make_server(port=None):
    """The server, bound to 127.0.0.1 (port HADES_PORT, default 8765; 0 picks a free one), not yet serving."""
    port = int(os.environ.get("HADES_PORT", 8765)) if port is None else port
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    return httpd


def serve(port=None):
    httpd = make_server(port)
    print("Hades engine on http://127.0.0.1:%d/ (tasks in %s)" % (httpd.server_address[1], TASKS), flush=True)
    def stop(*_):  # a kill or a service's stop ends the runs as Ctrl-C does
        raise KeyboardInterrupt
    try:
        signal.signal(signal.SIGTERM, stop)
    except ValueError:
        pass  # not the main thread
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for e in list(ENGINES.values()):
            if e.is_alive():
                e.stop()
