#!/usr/bin/env python3
"""The engine's server, for real on a free port: a task made through /api/new, a planner run and a worker run
registered through Graph, and every agent route driven through engine/hx.py as a subprocess. Stub checks stand in for
Docker (reproduces and executes); distinct is the kit's own, so it reads /api/research as it will in use.

  python3 tests/check_engine_api.py
"""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from engine import api  # noqa: E402
from engine.graph import Graph  # noqa: E402

STUB = r'''
import json, sys
which, art = sys.argv[1], sys.argv[-1]
given = json.load(open(art))
how, fn = given.get("how", "pass"), given.get("fn", "f")
if which == "executes":
    print("the target did not start /tmp/hades-win")
    sys.exit(1)
if how == "error":
    open(art + ".tries", "a").write("x")
    print("could not run the check: docker did not answer")
    sys.exit(2)
if how == "fail":
    print("no sanitizer report (exit 0)")
    sys.exit(1)
line = "REPRODUCES: heap-buffer-overflow in %s | src/a.c:3 | through cli | 4 byte input | 3 of 3" % fn
print(line + "\n==1==ERROR: AddressSanitizer: heap-buffer-overflow\n    #0 0x1 in %s /work/src/a.c:3\n" % fn + line)
'''


def check(tmp):
    api.TASKS, api.LAUNCHERS = tmp / "tasks", tmp / "launchers.json"
    api.LAUNCHERS.write_text(json.dumps({"stand-in": {"command": ["true"]}}))
    httpd = api.make_server(0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d" % httpd.server_address[1]

    def call(path, body=None, headers=None):
        req = urllib.request.Request(url + path, None if body is None else json.dumps(body).encode(),
                                     dict({"Content-Type": "application/json"}, **(headers or {})))
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read().decode()) if "json" in r.headers["Content-Type"] else r.read()
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    # A task, made through the server.
    tree = tmp / "tree"
    (tree / "src").mkdir(parents=True)
    (tree / "src" / "a.c").write_text("int a;\n" * 60)
    code, made = call("/api/new", {"task": "demo", "goal": "Find a heap fault.", "source": str(tree), "build": "make",
                                   "entries": {"cli": "./tool /in"}, "settings": {"prove": True}})
    assert code == 200 and made["task"] == "demo" and made["files"] == 1 and "vr.py build" in made["command"], made
    assert call("/api/new", {"task": "demo", "source": str(tree), "build": "make", "entries": {"cli": "./t /in"}})[0] == 400
    home = api.TASKS / "demo"
    stub = tmp / "stub.py"
    stub.write_text(STUB)
    info = json.loads((home / "task.json").read_text())
    info["checks"] = [{"name": "reproduces", "command": ["{python}", str(stub), "reproduces"]},
                      {"name": "distinct", "command": ["{python}", "{kit}/vr.py", "distinct", "{task}"]},
                      {"name": "executes", "command": ["{python}", str(stub), "executes"], "required": False}]
    (home / "task.json").write_text(json.dumps(info))

    # Two runs, registered as run.py would.
    g = Graph(home / "graph.db")
    g.start_run("p1", "planner", "planner", "tok-p")
    g.start_run("w1", "worker", "w1", "tok-w")
    work = home / "work" / "w1"
    work.mkdir(parents=True)

    def hx(token, *args):
        env = dict(os.environ, HX_URL=url, HX_RUN=token)
        done = subprocess.run([sys.executable, str(ROOT / "engine" / "hx.py")] + list(args), cwd=str(work), env=env,
                              capture_output=True, text=True, timeout=120)
        return done.returncode, done.stdout, done.stderr

    def ok(token, *args):
        code, out, err = hx(token, *args)
        assert code == 0, (args, code, err)
        return out

    def no(token, words, *args):
        code, out, err = hx(token, *args)
        assert code == 1 and words in err, (args, code, out, err)

    # Reads, and the roles.
    out = ok("tok-p", "overview")
    assert "GOAL [1] (open)\nFind a heap fault." in out and "COVERAGE" in out and "files 0/1" in out and "LEFT\nThe task is not running." in out, out
    assert "[3] file src/a.c (60 lines) untouched" in ok("tok-w", "assets", "--untouched") or "src/a.c (60 lines) untouched" in ok("tok-w", "assets")
    out = ok("tok-p", "intent", "Read src/a.c for length checks", "--asset", "a.c", "--priority", "4")
    intent = int(out.split("[")[1].split("]")[0])
    no("tok-p", "duplicate of [%d]" % intent, "intent", "read src/a.c for length checks.", "--asset", "src/a.c")
    no("tok-p", "unknown asset", "intent", "Something else", "--asset", "nowhere.c")
    no("tok-w", "planner only", "intent", "A worker's intent")
    no("tok-w", "planner only", "prove", "--finding", "1", "why")
    assert "recorded under the goal" in ok("tok-p", "fact", "a planner's fact")
    no("tok-p", "worker only", "done", "x")
    no("tok-w", "holds no intent", "fact", "before a claim")
    assert g.claim_intent("w1")["id"] == intent
    assert "fact [" in ok("tok-w", "fact", "a.c copies with memcpy", "--asset", "src/a.c")
    assert "function [" in ok("tok-w", "asset", "function", "parse", "--file", "src/a.c")
    assert ok("tok-p", "todo", "1. a.c\n2. the rest").strip() == "todo list saved" and g.get_meta("todo") == "1. a.c\n2. the rest"
    assert "list, written by its last run)\n1. a.c" in ok("tok-p", "overview")

    # Findings: one that passes, the same fault again, one that fails, one whose check cannot run, one outside.
    def artifact(name, **given):
        (work / name).write_text(json.dumps(dict({"entry": "cli", "input_text": "AAAA"}, **given)))
        return name

    out = ok("tok-w", "finding", "overflow in f", "--artifact", artifact("a.json"), "--asset", "src/a.c")
    first = int(out.split("[")[1].split("]")[0])
    assert out.startswith("finding [%d] is confirmed" % first) and "== reproduces: passed" in out and "DISTINCT: no other claim holds heap-buffer-overflow in f" in out, out
    assert "== executes: failed (extra check)" in out and "did not start" in out, out
    n = g.node(first)
    assert n["status"] == "confirmed" and n["fault"] == "heap-buffer-overflow in f" and "/findings/" in n["folder"].replace(os.sep, "/") and Path(n["artifact"]).is_file() and len(n["hash"]) == 16
    assert [(c["name"], c["verdict"], c["required"]) for c in n["checks"]] == [("reproduces", "passed", 1), ("distinct", "passed", 1), ("executes", "failed", 0)]
    out = ok("tok-w", "finding", "the same overflow", "--artifact", artifact("b.json", input_text="BBBB"))
    second = int(out.split("[")[1].split("]")[0])
    assert out.startswith("finding [%d] is rejected" % second) and "the same fault as [k%d]" % first in out and "executes" not in out, out
    out = ok("tok-w", "finding", "nothing", "--artifact", artifact("c.json", how="fail"))
    third = int(out.split("[")[1].split("]")[0])
    assert "is rejected" in out and "== reproduces: failed" in out and "distinct" not in out and len(g.node(third)["checks"]) == 1, out
    out = ok("tok-w", "finding", "flaky", "--artifact", artifact("d.json", how="error"))
    assert "is rejected" in out and "the check reproduces could not run (3 tries)" in out and "== reproduces: error" in out, out
    assert [f.read_text() for f in (home / "findings").glob("*/d.json.tries")] == ["xxx"]  # tried three times, on the copy the server took
    (tmp / "outside.json").write_text("{}")
    os.symlink(str(tmp / "outside.json"), str(work / "link.json"))
    no("tok-w", "not a file inside this run's work folder", "finding", "x", "--artifact", str(tmp / "outside.json"))
    no("tok-w", "not a file inside this run's work folder", "finding", "x", "--artifact", "link.json")
    out = ok("tok-w", "node", str(first))
    assert "finding, confirmed" in out and "check distinct: passed" in out and "fault: heap-buffer-overflow in f" in out and "parent [%d] intent (proves" % intent in out, out

    # The kit's view of the record.
    code, rows = call("/api/research?project=demo")
    assert code == 200 and [r["id"] for r in rows] == ["k%d" % i for i in (first, second, third, third + 1)], rows
    r = rows[0]
    assert r["bucket"] == "confirmed" and r["status"] == "supported" and r["further"] is None and r["artifact"] == g.node(first)["artifact"] and Path(r["artifact"]).name == "a.json"
    assert r["checks"]["reproduces"]["live"] is True and r["checks"]["reproduces"]["detail"].startswith("REPRODUCES: heap-buffer-overflow in f | ")
    assert [x["bucket"] for x in rows[1:]] == ["not_passed"] * 3 and isinstance(r["born"], float)

    # A confirmed finding taken further: the same fault is no duplicate when the claim names the finding it goes beyond.
    no("tok-w", "is not a confirmed finding", "finding", "beyond a rejected one", "--artifact", "b.json", "--further", str(third))
    out = ok("tok-w", "finding", "f again, to code execution", "--artifact", "b.json", "--further", "k%d" % first)
    beyond = int(out.split("[")[1].split("]")[0])
    assert out.startswith("finding [%d] is confirmed" % beyond) and "== distinct: passed" in out and g.node(beyond)["further"] == first, out
    assert call("/api/research?project=demo")[1][-1]["further"] == "k%d" % first
    # The checks ran on the server's copy: the artifact changed afterwards is not what the record holds.
    kept = Path(g.node(beyond)["artifact"])
    (work / "b.json").write_text("{}")
    assert kept.read_text() != "{}" and kept.parent.parent == home / "findings"
    # The tree the checks build is sealed when the task is made: changed, no finding is checked until it is put back.
    (home / "src" / "src" / "a.c").write_text("int planted;\n")
    no("tok-w", "has changed since the task was made", "finding", "on a changed tree", "--artifact", "a.json")
    (home / "src" / "src" / "a.c").write_text("int a;\n" * 60)
    # A POST that is not JSON by its header is refused: a page of another site cannot send one that is.
    try:
        urllib.request.urlopen(urllib.request.Request(url + "/api/hint", b'{"task": "demo", "text": "x"}', {"Content-Type": "text/plain"}), timeout=10)
        raise AssertionError("a text/plain POST was taken")
    except urllib.error.HTTPError as e:
        assert e.code == 415

    # Proof: refused without a confirmed finding, accepted with one.
    no("tok-p", "no confirmed finding", "prove", "--finding", str(third), "a reason")
    assert "the goal is proven" in ok("tok-p", "prove", "--finding", str(third), "--finding", str(first), "f overflows")
    assert g.nodes("goal")[0]["status"] == "proven"
    no("tok-p", "no goal is open", "prove", "--finding", str(first), "again")

    # Traces, bounded and kept to the task's runs folder.
    (home / "runs" / "w1.log").write_bytes(b"starting\nfound the needle here\n")
    (home / "runs" / "p1.log").write_text("no match\n")
    assert ok("tok-p", "traces", "The NEEDLE").strip() == "w1:2: found the needle here"
    assert "no match in 3 lines of 2 runs" in ok("tok-p", "traces", "absent")
    assert "no match" in ok("tok-p", "traces", "(a+)+$")  # a plain search: a pattern is only its own characters
    no("tok-p", "1 to 200 characters", "traces", "x" * 201)
    assert ok("tok-w", "trace", "w1") == "starting\nfound the needle here\n"
    no("tok-w", "a run is named like", "trace", "../task")
    no("tok-w", "no output of run w9", "trace", "w9")

    # Done, once.
    assert ok("tok-w", "done", "looked at a.c").strip() == "intent [%d] is done" % intent
    no("tok-w", "is not running", "done", "again")

    # Tokens and the Host check.
    no("wrong", "names no run under way", "overview")
    assert call("/api/assets")[0] == 401 and "no X-Run" in call("/api/assets")[1]["error"]
    g.end_run("p1", 0)
    no("tok-p", "names no run under way", "overview")
    c = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
    c.request("GET", "/api/tasks", headers={"Host": "evil.example:%d" % httpd.server_address[1]})
    r = c.getresponse()
    assert r.status == 403 and "loopback" in json.loads(r.read())["error"]
    c.request("GET", "/api/tasks", headers={"Host": "localhost"})
    assert c.getresponse().status == 200
    c.close()

    # The page's and the person's routes.
    code, page = call("/")
    assert code == 200 and b"<html" in page.lower()
    code, tasks = call("/api/tasks")
    assert code == 200 and tasks[0]["id"] == "demo" and tasks[0]["state"] == "idle" and tasks[0]["counts"]["confirmed"] == 2, tasks
    code, snap = call("/api/graph?task=demo")
    assert snap["tag"] and call("/api/graph?task=demo&have=" + snap["tag"])[1] == {"unchanged": True} and "nodes" in call("/api/graph?task=demo&have=x")[1]
    assert code == 200 and snap["task"]["goal"] == "Find a heap fault." and snap["state"] == "idle" and snap["spent"]["worker"] == 1
    assert all("token" not in run for run in snap["runs"]) and len(snap["checks"]) == 10
    code, acts = call("/api/activity?task=demo&after=0")
    assert code == 200 and any(a["text"].startswith("finding [%d] confirmed" % first) and a["run"] == "w1" for a in acts), acts
    assert call("/api/log?task=demo&run=w1")[1]["text"].endswith("needle here\n")
    assert "(proven with finding" in call("/api/overview?task=demo")[1]["text"]
    assert call("/api/hint", {"task": "demo", "text": "look at parse"})[0] == 200 and g.nodes("hint")[0]["text"] == "look at parse"
    code, saved = call("/api/task", {"task": "demo", "rules": "exclude: src/*", "settings": {"workers": 2, "recipe": "nope"}, "paused": True})
    assert code == 200 and saved["settings"]["workers"] == 2 and saved["paused"] is True and g.coverage()["file"] == [0, 0]
    assert call("/api/tasks")[1][0]["state"] == "paused"
    assert call("/api/task", {"task": "demo", "settings": {"workers": "many"}})[0] == 400
    assert call("/api/task", {"task": "demo", "settings": {"spend": -1}})[0] == 400
    api.LAUNCHERS.write_text(json.dumps({"zed": {"command": ["z"]}, "alpha": {"command": ["a"]}, "broken": {}}))
    assert call("/api/recipes") == (200, ["alpha", "zed"])
    code, made = call("/api/recipe", {"name": "mine", "command": 'agent -p "two words" @{brief_file}'})
    assert code == 200 and made["command"] == ["agent", "-p", "two words", "@{brief_file}"], made
    assert call("/api/recipes")[1] == ["alpha", "mine", "zed"] and json.loads(api.LAUNCHERS.read_text())["zed"] == {"command": ["z"]}
    assert call("/api/recipe", {"name": "mine", "command": "other"})[0] == 409 and call("/api/recipe", {"name": "bad name", "command": "x"})[0] == 400
    assert call("/api/recipe", {"name": "empty", "command": "  "})[0] == 400 and call("/api/recipe", {"name": "list", "command": ["a", ""]})[0] == 400
    # The model is its own setting: {model} in a command is filled in, and with no model it and its flag are left out.
    api.LAUNCHERS.write_text(json.dumps({"m": {"command": ["agent", "--model", "{model}", "--fast", "{model}", "x={model}", "-"]}, "plain": {"command": ["agent"]},
                                         "echo": {"command": [sys.executable, "-c", "import sys; print(sys.stdin.read().split()[5], sys.argv[1:])", "--model", "{model}"]},
                                         "file": {"command": [sys.executable, "-c", "import sys; print('READY' if open(sys.argv[1]).read() else '')", "{brief_file}"]},
                                         "dead": {"command": [sys.executable, "-c", "import sys; print('no key'); sys.exit(3)"]}}))
    assert api.command_of("m", "big") == ["agent", "--model", "big", "--fast", "big", "x=big", "-"] and api.command_of("m") == ["agent", "x=", "-"]
    assert call("/api/try", {"recipe": "plain", "model": "big"})[0] == 400 and call("/api/try", {"recipe": "nope"})[0] == 400
    code, tried = call("/api/try", {"recipe": "echo", "model": "big"})
    assert code == 200 and tried["ok"] and "ready ['--model', 'big']" in tried["output"], tried
    assert call("/api/try", {"recipe": "echo"})[1]["output"].endswith("ready []") and call("/api/try", {"recipe": "file"})[1]["ok"]
    code, tried = call("/api/try", {"recipe": "dead"})
    assert code == 200 and not tried["ok"] and tried["exit"] == 3 and "no key" in tried["output"], tried
    code, saved = call("/api/task", {"task": "demo", "settings": {"model": "big", "refute_model": "other"}})
    assert code == 200 and saved["settings"]["model"] == "big" and saved["settings"]["refute_model"] == "other"
    assert call("/api/task", {"task": "demo", "settings": {"model": 5}})[0] == 400
    assert call("/api/task", {"task": "demo", "settings": {"model": "", "refute_model": ""}})[0] == 200
    code, saved = call("/api/task", {"task": "demo", "settings": {"refute": True, "refute_recipe": "other"}})
    assert code == 200 and saved["settings"]["refute"] is True and saved["settings"]["refute_recipe"] == "other", saved
    assert call("/api/task", {"task": "demo", "settings": {"refute": "yes"}})[0] == 400
    assert call("/api/task", {"task": "demo", "settings": {"refute": False, "refute_recipe": ""}})[0] == 200
    # The loop: with a planner unless the task says otherwise; workers alone are not started without a limit.
    assert call("/api/graph?task=demo")[1]["task"]["settings"]["loop"] == "planner"
    assert call("/api/task", {"task": "demo", "settings": {"loop": "none"}})[0] == 400 and call("/api/task", {"task": "demo", "settings": {"loop": 1}})[0] == 400
    code, saved = call("/api/task", {"task": "demo", "settings": {"loop": "workers", "recipe": "plain"}})
    assert code == 200 and saved["settings"]["loop"] == "workers", saved
    code, err = call("/api/start", {"task": "demo"})
    assert code == 409 and "set spend or hours" in err["error"], (code, err)
    assert call("/api/task", {"task": "demo", "settings": {"loop": "planner", "recipe": "nope"}})[0] == 200
    no("tok-w", "refuter only", "refute", "--verdict", "wrong", "a worker is not the refuter")
    rule = {"days": ["sun", "sat"], "from": "00:00", "to": "00:00", "workers": 0}
    code, saved = call("/api/task", {"task": "demo", "settings": {"schedule": [rule]}})
    assert code == 200 and saved["settings"]["schedule"] == [dict(rule, days=["sat", "sun"])] and saved["settings"]["workers"] == 2, saved
    code, err = call("/api/task", {"task": "demo", "settings": {"schedule": [{"days": ["mon"], "workers": 1, "from": "25:00", "to": "26:00"}]}})
    assert code == 400 and "rule 1" in err["error"], err
    code, saved = call("/api/task", {"task": "demo", "settings": {"schedule": [{"days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], "workers": 5}]}})
    code, snap = call("/api/graph?task=demo")
    assert snap["workers"]["now"] == 5 and snap["workers"]["rule"] == "mon to sun", snap["workers"]
    assert call("/api/task", {"task": "demo", "settings": {"schedule": []}})[0] == 200 and [call("/api/graph?task=demo")[1]["workers"][k] for k in ("now", "rule")] == [2, None]
    code, err = call("/api/start", {"task": "demo"})
    assert code == 400 and "no agent 'nope'" in err["error"], err
    assert call("/api/stop", {"task": "demo"})[0] == 409
    assert call("/api/graph?task=nope")[0] == 404 and call("/api/graph?task=../demo")[0] == 404
    assert call("/api/tasks", {})[0] == 405 and call("/api/nothing")[0] == 404
    programs(tmp, call)
    httpd.shutdown()
    httpd.server_close()


ADVICE = ("should", "try to", "make sure", "remember")


def programs(tmp, call):
    """A task of programs with no source: the tools declared and found, the shared folder, and what the briefs say."""
    from engine import briefs, target
    target.APPS = []  # no install folders: only the PATH is looked at
    tree = tmp / "progs"
    (tree / "bin").mkdir(parents=True)
    (tree / "bin" / "tool").write_bytes(b"\x7fELF" + b"\0" * 60)
    code, made = call("/api/new", {"task": "bin", "goal": "Find a crash.", "source": str(tree), "crashes": True,
                                   "entries": {"cli": "./bin/tool /in"}, "tools": ["ghidra-mcp"]})
    assert code == 200, made
    home = api.TASKS / "bin"
    info = json.loads((home / "task.json").read_text())
    assert info["nosource"] is True and info["tools"]["declared"] == ["ghidra-mcp"], info
    assert (home / "shared" / "notes").is_dir() and (home / "shared" / "db").is_dir()

    # The briefs: the tools, the shared folder, and the words of a task with no source.
    info["tools"]["found"] = []
    (home / "task.json").write_text(json.dumps(info))
    g = Graph(home / "graph.db")
    intent = g.node(g.add_intent("Read the parser of bin/tool", "p0"))
    text = target.target_text(home)
    shared = str(home / "shared")
    for b in (briefs.planner(info, text, g, "left", "deadline", "hx", "/w/planner", shared=shared),
              briefs.worker(info, text, g, intent, "left", "deadline", "hx", "/w/w1", shared=shared)):
        assert "\nTOOLS\n" in b and "Declared by the person: ghidra-mcp." in b and "No disassembler or decompiler was found." in b, b
        assert "\nSHARED\n" + shared in b and "notes/ has one notes file per program" in b, b
        assert "programs with no source" in b and "source tree" not in b, b
        assert not any(w in b.lower() for w in ADVICE), b
    assert "SHARED" not in briefs.planner(info, text, g, "left", "deadline", "hx", "/w/planner")
    assert g.cancel_intent(intent["id"])  # so the first run is the planner's
    out = call("/api/overview?task=bin")[1]["text"]
    assert "\nTOOLS\n" in out and "No disassembler or decompiler was found." in out, out

    # Declared tools, replaced through /api/task and refused when too many or too long.
    assert call("/api/task", {"task": "bin", "tools": ["t%d" % i for i in range(13)]})[0] == 400
    assert call("/api/task", {"task": "bin", "tools": ["x" * 201]})[0] == 400
    code, saved = call("/api/task", {"task": "bin", "tools": "ida-mcp\nbinja"})
    assert code == 200 and saved["tools"]["declared"] == ["ida-mcp", "binja"] and saved["tools"]["found"] == [], saved

    # A start looks for the tools again and gives each run the shared folder, in its environment and its command.
    api.LAUNCHERS.write_text(json.dumps({"probe": {"command": [sys.executable, "-c", "import os, sys; open('marker', 'w').write(os.environ['HADES_SHARED'] + '|' + sys.argv[1])", "{shared}"]}}))
    assert call("/api/task", {"task": "bin", "settings": {"recipe": "probe", "spend": 1}})[0] == 200
    before = time.time()
    code, started = call("/api/start", {"task": "bin"})
    assert code == 200, started
    marker = home / "work" / "planner" / "marker"
    for _ in range(100):
        if marker.is_file() and marker.read_text():
            break
        time.sleep(0.1)
    assert marker.is_file(), call("/api/activity?task=bin&after=0")[1]
    halves = marker.read_text().split("|")
    assert halves == [shared, shared], halves
    call("/api/stop", {"task": "bin"})
    tools = json.loads((home / "task.json").read_text())["tools"]
    assert tools["checked"] >= before and isinstance(tools["found"], list) and tools["declared"] == ["ida-mcp", "binja"], tools


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(**({"ignore_cleanup_errors": True} if sys.version_info >= (3, 10) else {})) as folder:  # Windows keeps an open graph.db
        check(Path(folder).resolve())
    print("Engine API: a task made over HTTP, the roles, four findings (confirmed, a duplicate, rejected, a check that could not run), "
          "two artifacts outside the work folder, proof refused and accepted, traces, the kit's research view, tokens, the Host check, the page's routes, "
          "and a task of programs with no source (tools declared and found, the shared folder in a run's environment and command, its briefs) passed.")
