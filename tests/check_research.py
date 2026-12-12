"""Exercise the person's standing direction, research priority, the handoff record and terminal messages through the HTTP API, without a model.

A stand-in `claude` replies to each round at once, so a launched worker can be messaged and restarted for real."""
import datetime as dt
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
os.environ["HADES_WORK"] = tempfile.mkdtemp(prefix="hades-work-")  # never the person's own work folder; each server below gets its own
WINDOWS = os.name == "nt"
FAKE_CLAUDE = """#!/usr/bin/env python3
import json, sys, time
sys.stdin.readline()
time.sleep(1)
print(json.dumps({"type": "result", "subtype": "success", "result": "Handoff: tried the parser; the length check holds."}), flush=True)
for line in sys.stdin:
    print(json.dumps({"type": "result", "subtype": "success", "result": "Heard you."}), flush=True)
"""


def alive(pid):
    """Whether a process is running, without signals on Windows (os.kill there would end it)."""
    if WINDOWS:
        shown = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True, text=True).stdout
        return f'"{pid}"' in shown
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def check(directory):
    work = Path(directory)
    for name in ("server.py", "index.html", "AGENTS.md"):
        shutil.copy(ROOT / name, work)
    (work / "scripts").mkdir()
    for name in ("loop.py", "sub.py"):
        shutil.copy(ROOT / "scripts" / name, work / "scripts")
    (work / "bin").mkdir()
    if WINDOWS:  # Windows starts a .cmd, not a script with a #! line
        (work / "bin" / "claude.py").write_text(FAKE_CLAUDE)
        claude = work / "bin" / "claude.cmd"
        claude.write_text(f'@echo off\r\n"{sys.executable}" "{work / "bin" / "claude.py"}" %*\r\n')
    else:
        claude = work / "bin" / "claude"
        claude.write_text(FAKE_CLAUDE.replace("python3", sys.executable, 1))
        claude.chmod(0o755)
    batch = [sys.executable, "-c", "import sys; sys.stdin.read(); print('Handoff: nothing')"]
    recipes = {"fake": {"command": [str(claude), "-p"], "rounds": 200, "timeout_min": 1},
               "wrap": {"label": "Wrapper", "command": [*batch, "-m", "base-model"], "models": ["base-model", "other"], "rounds": 200},
               "bare": {"command": batch}, "broken": {"command": []}}
    (work / "launchers.json").write_text(json.dumps(recipes))
    for project, cfg in (("plain", {"goal": "Find the parser bug", "checks": []}),
                         ("lean", {"target": "parser.c", "goal": "Find the parser bug", "rules": "Stay local.", "checks": []}),
                         ("blank", {"goal": ""}),
                         ("style", {"goal": "Map the parser", "checks": []}),
                         ("old", {"goal": "A project from before", "phase": "run", "simple": False, "metric": {"verify": "python3 score.py"}})):
        (work / "projects" / project).mkdir(parents=True)
        (work / "projects" / project / "project.json").write_text(json.dumps(cfg))
    # A log written before runs, verdicts, findings and tasks were removed still loads; only what is still known is kept.
    (work / "projects/old/events.jsonl").write_text("\n".join([
        json.dumps({"type": "run", "id": "r1", "text": "an attempt", "artifact": {}}), json.dumps({"type": "verdict", "run": "r1", "ok": True}),
        json.dumps({"type": "finding", "text": "a finding"}), json.dumps({"type": "task", "id": "t4", "text": "a task", "status": "queued"}),
        "not json", json.dumps({"type": "research", "id": "k2", "status": "open", "text": "Old lead"})]) + "\n")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"

    def call(route, data=None, headers=None):
        body = json.dumps(data).encode() if data is not None else None
        with urlopen(Request(base + route, body, {"Content-Type": "application/json", **(headers or {})}), timeout=20) as response:
            raw = response.read()
            return json.loads(raw) if response.headers.get_content_type() == "application/json" else raw.decode()

    def refused(route, data, code=400, headers=None):
        try:
            call(route, data, headers)
        except HTTPError as error:
            assert error.code == code, (route, data, error.code, error.read())
            return error.read().decode("utf-8", "replace")  # why, for a test that checks the reason
        raise AssertionError(f"{route} accepted {data}")

    def start():
        proc = subprocess.Popen([sys.executable, "server.py"], cwd=work, env={**os.environ, "PROJECT_VIEW_PORT": str(port), "HADES_WORK": str(work / "work")})
        for _ in range(100):
            try:
                call("/api/projects")
                return proc
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    brief = lambda project, agent="a1": call(f"/api/brief?project={project}&agent={agent}")
    config = lambda project: next(p["config"] for p in call("/api/projects") if p["id"] == project)
    server = start()
    try:
        # The old log: its research thread survives, the rest is left out, and a new thread never takes an id already in use.
        assert [e["type"] for e in call("/api/events?project=old")["events"]] == ["research"]
        assert next(p for p in call("/api/projects") if p["id"] == "old")["count"] == 1
        fresh = call("/api/events", {"project": "old", "type": "research", "status": "open", "text": "New lead"})
        assert fresh["id"] != "k2" and sorted(t["text"] for t in call("/api/research?project=old")) == ["New lead", "Old lead"], fresh
        assert "A project from before" in brief("old") and "Old lead" in brief("old")
        for gone in ("run", "verdict", "finding", "task", "tool", "review", "proposal"):
            refused("/api/events", {"project": "old", "type": gone, "text": "x", "run": "r1", "id": "t4"})
        # A mistyped project id is refused everywhere; it never starts a second project.
        for route, body in (("/api/events", {"type": "activity", "text": "x"}), ("/api/leads", {"leads": ["somewhere"]}), ("/api/project", {"goal": "g"}), ("/api/launch", {})):
            refused(route, {"project": "odl", **body})
        for route in ("events", "research", "project", "brief", "checks", "sent", "messages", "status", "report", "artifact", "writeup", "terminal", "run-details"):
            refused(f"/api/{route}?project=odl&id=k1&name=x&agent=a", None, 404)  # a read about a project that does not exist says so
        assert not (work / "projects" / "odl").exists()
        try:
            call("/api/events", {"project": "old", "type": "question", "id": "q999", "answer": "no", "source": "you"})
            raise AssertionError("an answer to an assumption that does not exist was accepted")
        except HTTPError as error:
            assert "no assumption has the id q999" in json.loads(error.read())["error"]
        try:
            call("/api/events", {"project": "old", "type": "research", "id": "k2", "gate": "refutation", "verdict": "passed"})
            raise AssertionError("a reported verdict was accepted")
        except HTTPError as error:
            assert "recorded by the loop" in json.loads(error.read())["error"]
        for gone in ("/api/claim", "/api/slot", "/api/approve", "/api/coordinate", "/mcp"):
            refused(gone, {"project": "old", "agent": "a1"}, 404)

        # A. The standing direction: set, shown first in the brief, removed with an empty string.
        steer = "Focus on the length check in parse_header; skip the network code."
        for project in ("plain", "lean"):
            assert config(project)["direction"] == ""
            assert call("/api/project", {"project": project, "direction": "  " + steer + "\n"})["direction"] == steer
            assert config(project)["direction"] == steer
            text = brief(project)
            assert text.startswith("THE PERSON'S CURRENT DIRECTION") and text.splitlines()[1] == steer, text[:300]
            assert "outranks your own choice of next step" in text
        refused("/api/project", {"project": "plain", "direction": "x" * 4001})
        refused("/api/project", {"project": "plain", "direction": 5})
        call("/api/project", {"project": "plain", "direction": ""})
        assert config("plain")["direction"] == "" and "direction" not in json.loads((work / "projects/plain/project.json").read_text())
        assert "CURRENT DIRECTION" not in brief("plain")
        call("/api/project", {"project": "plain", "direction": steer})

        # B. Priority: the person's partial update marks a thread without touching anything else; an agent's update keeps the mark.
        for project in ("plain", "lean"):
            ev = lambda **k: call("/api/events", {"project": project, "type": "research", **k})
            ev(id="old", agent="a1", status="open", text="Older lead", next="Fuzz the footer")
            ev(id="len", agent="a1", status="open", text="Header length is trusted", next="Send a 70000-byte header")
            ev(id="new", agent="a1", status="open", text="Newest lead")
            ev(id="dead", agent="a1", status="contradicted", text="Footer overflows", conditions="footer is bounds-checked")
            assert call(f"/api/research?project={project}")[0]["id"] == "dead"
            ev(id="len", priority=True, source="you")
            threads = call(f"/api/research?project={project}")
            top = threads[0]
            assert top["id"] == "len" and top["priority"] is True and all(t["priority"] is False for t in threads[1:])
            assert (top["text"], top["status"], top["next"], top["agent"], top["bucket"], top["place"]) == \
                ("Header length is trusted", "open", "Send a 70000-byte header", "a1", "queued", 1) and "kind" not in top, top
            assert top.get("source") != "you" and len(top["history"]) == 2 and top["history"][-1]["priority"] is True
            assert [t["id"] for t in threads[1:]] == ["dead", "new", "old"]  # a mark does not make a thread look recently worked on
            ev(id="len", agent="a1", status="supported", text="Header length is trusted", priority=False)
            top = call(f"/api/research?project={project}")[0]
            assert top["id"] == "len" and top["priority"] is True and top["status"] == "supported" and top["next"] == "Send a 70000-byte header"
            refused("/api/events", {"project": project, "type": "research", "id": "nope", "priority": True, "source": "you"})
            call("/api/events", {"project": project, "type": "research", "id": "told", "agent": "a1", "status": "open", "text": "A request that names what it takes further", "further": "len"})
            assert "further" not in next(t for t in call(f"/api/research?project={project}") if t["id"] == "told")  # only a handoff says that
            call("/api/events", {"project": project, "type": "research", "id": "told", "status": "superseded", "source": "you"})
            refused("/api/events", {"project": project, "type": "research", "id": "len", "priority": "yes", "source": "you"})
            refused("/api/events", {"project": project, "type": "research", "id": "len", "priority": True})  # an agent's partial update
            # A focused round is given one lead: the oldest open one. The rest are titles; a claim the person marked says so.
            text = brief(project)
            begin = text.partition("A PLACE TO START (round 1 of 3 on it)")[2]
            assert "- [old] Older lead" in begin and "Next test: Fuzz the footer" in begin, text
            assert "start your Next line with [old]" in begin and "settled one way" not in begin and "no other loop" not in text, begin  # how to settle it by id is said once, above
            assert "Work as if this frame pays off" not in text  # nothing here can say no, so nothing is assumed
            assert "- [new] Newest lead" in text.partition("ALSO QUEUED")[2].partition("RULED OUT")[0], text
            assert "- [len] Header length is trusted (the person's priority)" in text.partition("CLAIMED (another round's word")[2].partition("ALSO QUEUED")[0], text
            assert "Footer overflows" not in text.partition("RULED OUT")[0]
            plan = call(f"/api/brief?project={project}&agent=a1&as=json")
            assert plan["lead"] == "old" and plan["brief"] == text
            ev(id="new", priority=True, source="you")  # Pursue: the person's mark goes to the front
            marked = brief(project).partition("A PLACE TO START (round 1 of 3 on it; the person marked it: start here)")[2]
            assert "- [new] Newest lead" in marked, brief(project)
            ev(id="new", priority=False, source="you")
        ev = lambda **k: call("/api/events", {"project": "plain", "type": "research", **k})
        ev(id="len", priority=False, source="you")
        assert call("/api/research?project=plain")[0]["priority"] is False
        assert "(the person's priority)" not in brief("plain")
        ev(id="len", priority=True, source="you")

        # 1. The brief asks for the work and the handoff only: no commands to run, nothing to report.
        lean = brief("lean")
        for expected in ("RULED OUT (each is one round's finding", "- Footer overflows (why: footer is bounds-checked)",
                         "Next test: Fuzz the footer", "This round is yours: go where you think the most is to be found. The end of this brief names a place to start if nothing better calls; what you do not get to goes on Leads lines.", "Nobody is watching.",
                         "every result you report is a claim", "TARGET: parser.c", "RULES: Stay local."):
            assert expected in lean, (expected, lean)
        for absent in ("POST", "curl", "http://", "checker", "verifier", "task"):
            assert absent not in lean, (absent, lean)
        assert len(lean.splitlines()) < 50, len(lean.splitlines())

        # A project with no goal yet asks for one instead of inventing work.
        assert "GOAL: none yet. Do not invent work: say in your handoff that the project has no goal, and stop." in brief("blank")
        call("/api/project", {"project": "blank", "direction": "Look at the tokenizer."})
        assert "GOAL: none yet. Work from the direction above." in brief("blank") and "Do not invent" not in brief("blank")
        # A project with no target has no checks: nothing is confirmed on a round's word, or on another round's failure to refute it.
        for bare in ("blank", "plain"):
            off = next(p for p in call("/api/projects") if p["id"] == bare)["config"]
            assert (off["checks"], off["fingerprint"]) == ([], "") and "default_gates" not in off, off
        assert "every result you report is a claim" in brief("blank") and "A RESULT COUNTS" not in brief("blank")
        assert "GOAL: none yet" not in lean and "AGENTS.md" not in lean

        # A new project is ready to run at once. Kinds of report that no longer exist are refused.
        refused("/api/new", {"project": "fresh", "goal": "Bound the constant", "target": "  the lemma in notes.tex "})  # words about a target are not a target
        refused("/api/new", {"project": "fresh", "goal": "Bound the constant", "agent_files": "/somewhere"})
        made = call("/api/new", {"project": "fresh", "goal": "Bound the constant"})
        assert made["goal"] == "Bound the constant" and "target" not in made and "sections" not in made, made
        refused("/api/project", {"project": "fresh", "target": "the lemma in notes.tex"})  # the target is set only with /api/target
        assert "target" not in config("fresh")
        assert "GOAL: Bound the constant" in brief("fresh") and call("/api/project?project=fresh")["hold"] is None
        refused("/api/new", {"project": "fresh", "goal": "again"})
        refused("/api/new", {"project": "bad name", "goal": "x"})
        call("/api/project", {"project": "fresh", "paused": True})
        assert call("/api/project?project=fresh")["hold"] == "paused by the person"
        for gone in ("topic", "item"):
            refused("/api/events", {"project": "fresh", "type": gone, "key": "A page", "body": "Because.", "section": "refs"})

        # 2. The handoff is the record: the current update, a thread per result, ruled-out approach and lead, a question per decision.
        before = len(call("/api/research?project=lean"))
        def note(project, body, agent="a1"):
            call("/api/events", {"project": project, "type": "note", "agent": agent, "key": f"Round · {time.time()}", "body": body})
        note("lean", "Earlier Handoff: a draft.\nMore work.\n\n**Handoff:** Checked the header path. Only you can say whether fuzzing is in scope.\n"
                     "**Results:**\n1. Parser crashes on empty input\n"
                     "- **Header length is trusted.**\n* parser crashes on empty  input\nRuled out:\n- Off-by-one in footer length: already known as CVE-2020-1\n"
                     "Decision needed: Is fuzzing the live service in scope?\nNext: try the footer")
        threads = call("/api/research?project=lean")
        made = [t for t in threads if t.get("origin") == "handoff"]
        assert len(threads) == before + 2 and len(made) == 2, made
        by = {t["text"]: t for t in made}
        off = by["Off-by-one in footer length: already known as CVE-2020-1"]  # already known is said on a Ruled out line
        assert (off["status"], off["agent"], off["bucket"]) == ("contradicted", "a1", "ruled_out") and "known" not in off
        crash = by["Parser crashes on empty input"]
        assert "known" not in crash
        assert all(e["type"] != "item" for e in call("/api/events?project=lean")["events"])  # the note is the record of a round; nothing is copied out of it
        # The decision reaches the person as a question; it is not asked twice, and their answer is given to later rounds as decided.
        asked = [e for e in call("/api/events?project=lean")["events"] if e["type"] == "question"]
        assert [q["text"] for q in asked] == ["Is fuzzing the live service in scope?"] and asked[0]["origin"] == "handoff", asked
        waiting = brief("lean", "a2")
        assert "ASSUMPTIONS IN FORCE (earlier rounds made them" in waiting and "Is fuzzing the live service in scope?" in waiting and "THE PERSON DECIDED" not in waiting
        assert "WAITING ON THE PERSON" not in waiting  # the loop never waits on anyone
        note("lean", "Handoff: again\nResults: none\nDecision needed: is fuzzing the live service in scope\nNext: x")
        assert len([e for e in call("/api/events?project=lean")["events"] if e["type"] == "question"]) == 1
        call("/api/events", {"project": "lean", "type": "question", "id": asked[0]["id"], "answer": "No. Local copies only.", "source": "you"})
        decided = brief("lean", "a2")
        assert "THE PERSON DECIDED (treat as fact)" in decided and "Answer: No. Local copies only." in decided and "ASSUMPTIONS IN FORCE" not in decided
        # What a round would once have asked, it now assumes, cautiously, and says so; that is in force until the person says otherwise.
        note("lean", "Handoff: again\nResults: none\nAssumed: the staging host is out of bounds, so I only used the local copy\nNext: x")
        assumed = [e for e in call("/api/events?project=lean")["events"] if e["type"] == "question"]
        assert len({e["id"] for e in assumed}) == 2 and assumed[-1]["text"] == "the staging host is out of bounds, so I only used the local copy", assumed
        assert "- the staging host is out of bounds" in brief("lean", "a2").partition("ASSUMPTIONS IN FORCE")[2]
        note("lean", "handoff: second round\nResult: nothing\nRULED OUT:\n* Brute force over 2^32: too slow\n  on this laptop\n"
                     "2) Fuzzing the footer: footer is bounds-checked\nNext: x")
        ruled = [t for t in call("/api/research?project=lean") if t.get("origin") == "handoff" and t["status"] == "contradicted"]
        assert sorted(t["text"] for t in ruled) == ["Brute force over 2^32: too slow on this laptop", "Fuzzing the footer: footer is bounds-checked", "Off-by-one in footer length: already known as CVE-2020-1"], ruled
        # Leads, in any style: open hypotheses, without repeating a thread that exists
        note("lean", "Handoff: wandered\nResults: none\nLeads:\n- Tokens over 64k wrap: send 65537 bytes\n- Header length is trusted\nLead: the footer\nNext: x")
        leads = [t for t in call("/api/research?project=lean") if t.get("origin") == "handoff" and t["status"] == "open"]
        assert sorted(t["text"] for t in leads) == ["Tokens over 64k wrap: send 65537 bytes", "the footer"] and all(t["status"] == "open" for t in leads), leads
        count = len(call("/api/events?project=lean")["events"])
        note("lean", "No marker here.\nResults:\n- something")
        tail = call("/api/events?project=lean")["events"][count:]  # the note itself, and a line in the log saying nothing was recorded from it
        assert [e["type"] for e in tail] == ["note", "activity"] and "without a Handoff block" in tail[1]["text"], tail
        note("plain", "Handoff: done\nResults:\n- a claim")
        assert [t["text"] for t in call("/api/research?project=plain") if t.get("origin")] == ["a claim"]
        lean = brief("lean", "a2")
        assert "- Brute force over 2^32: too slow on this laptop" in lean and "Parser crashes on empty input" in lean
        assert "THE LATEST HANDOFF FROM ANOTHER LOOP (a1)" in lean and "Handoff: wandered" in lean and "LATEST HANDOFF FROM ANOTHER" not in brief("lean", "a1")
        other = lean.partition("THE LATEST HANDOFF FROM ANOTHER LOOP (a1)\n")[2].partition("\n\n")[0]
        assert other == "Handoff: wandered\nNext: x", other  # its leads, results and dead ends are listed from the record already
        # The person's Drop and Reopen: a status change alone keeps everything else.
        call("/api/events", {"project": "lean", "type": "research", "id": crash["id"], "status": "contradicted", "source": "you"})
        dropped = next(t for t in call("/api/research?project=lean") if t["id"] == crash["id"])
        assert dropped["status"] == "contradicted" and dropped["text"] == crash["text"] and dropped["agent"] == "a1"
        assert "- Parser crashes on empty input" in brief("lean", "a2").split("RULED OUT (each is")[1]
        call("/api/events", {"project": "lean", "type": "research", "id": crash["id"], "status": "open", "source": "you"})
        assert next(t for t in call("/api/research?project=lean") if t["id"] == crash["id"])["status"] == "open"
        refused("/api/events", {"project": "lean", "type": "research", "id": crash["id"], "status": "gone", "source": "you"})
        # C. One launch per project; the live terminal is read-only, and only for this machine.
        started = call("/api/launch", {"project": "lean", "recipe": "fake"})["started"]
        assert started == ["fake-1"], started
        worker = next(x for x in call("/api/projects") if x["id"] == "lean")["launched"][0]
        assert worker["alive"] and "interactive" not in worker
        try:
            call("/api/launch", {"project": "lean", "recipe": "wrap"})
            raise AssertionError("a second loop started on the same project")
        except HTTPError as error:
            assert error.code == 400 and "already running on this project (fake-1)" in json.loads(error.read())["error"]
        refused("/api/terminal/send", {"project": "lean", "agent": "fake-1", "session": worker["session"], "text": "x"}, 404)  # nothing is sent to a round after its brief
        assert "text" in call(f"/api/terminal?project=lean&agent=fake-1&session={worker['session']}")
        refused(f"/api/terminal?project=lean&agent=fake-1&session={worker['session']}", None, 403, {"Host": "evil.example"})
        # The closing note loop.py saves after a round (the live round above stays open for a reply, so post one as it would)
        call("/api/events", {"project": "lean", "type": "note", "agent": "a1", "key": "Round 1 · a1",
                             "body": "Handoff: tried the parser; the length check holds."})
        text = brief("lean", "a1")
        assert "YOUR CLOSING NOTE FROM YOUR LAST ROUND" in text and "the length check holds" in text
        assert "YOUR CLOSING NOTE" not in brief("lean", "a2")

        # A restart forgets the launched loop, but it keeps going: a new launch is still refused, and stopping still reaches it.
        orphan = int((work / "work/.hades/loops/lean/fake-1/loop.pid").read_text())
        assert not list((work / "work/lean/fake-1").glob("loop.*"))  # Hades's own files about a loop are not in the folder its agent works in
        assert not (work / "agent-work").exists()  # the loops work outside the install
        server.terminate()
        server.wait(timeout=10)
        server = start()
        assert alive(orphan)
        refused("/api/launch", {"project": "lean", "recipe": "fake"})
        assert call("/api/stop", {"project": "lean"})["stopped"] == ["fake-1"]
        assert not alive(orphan), "the loop from before the restart was not stopped"

        def launch(project="lean", **settings):  # a project runs one loop, so the last one is stopped first
            call("/api/stop", {"project": project})
            for stale in (work / "work" / project).glob("*/argv.json"):
                stale.unlink()
            return call("/api/launch", {"project": project, **settings})

        # 4. Launchers as the page offers them, and the model chosen for one launch.
        listing = next(x for x in call("/api/projects") if x["id"] == "lean")
        offered = listing["launchers"]
        assert sorted(offered) == ["bare", "fake", "wrap"] and offered["wrap"]["label"] == "Wrapper"
        assert sorted(listing) == ["config", "count", "epoch", "hold", "id", "launched", "launcherError", "launchers", "retest", "spent", "writeups"], sorted(listing)
        assert offered["fake"] == {"label": "fake", "model": "", "models": ["fable", "opus", "sonnet", "haiku"],
                                   "command": [str(claude), "-p"], "rounds": 200, "timeout_min": 1, "keep_background": False, "workers": 1, "subagents": 4, "spend": 0, "second_look": False}, offered["fake"]
        assert offered["wrap"]["model"] == "base-model" and offered["wrap"]["models"] == ["base-model", "other"]
        assert offered["bare"]["models"] == [] and "broken" in listing["launcherError"]
        out = launch(recipe="fake", model="fable")
        assert out["model"] == "fable" and out["started"] == ["fake-1"]
        assert next(x for x in call("/api/projects") if x["id"] == "lean")["launched"][-1]["model"] == "fable"
        assert launch(recipe="wrap", model="other")["model"] == "other"
        assert launch(recipe="wrap")["model"] == "base-model"
        call("/api/stop", {"project": "lean"})
        refused("/api/launch", {"project": "lean", "recipe": "bare", "model": "opus"})
        refused("/api/launch", {"project": "lean", "recipe": "fake", "model": "bad model; rm"})
        (work / "launchers.json").write_text("{")
        listing = next(x for x in call("/api/projects") if x["id"] == "lean")
        assert listing["launchers"] == {} and "could not be read" in listing["launcherError"]
        (work / "launchers.json").write_text(json.dumps(recipes))
        assert next(x for x in call("/api/projects") if x["id"] == "lean")["launcherError"].startswith("Skipped")

        # Loop settings: saved once per project, validated, and resolved request > project > recipe > default.
        assert config("lean")["loop"] == {}
        assert offered["fake"]["rounds"] == 200 and offered["fake"]["timeout_min"] == 1 and "reply_wait" not in offered["fake"]
        assert offered["bare"]["rounds"] == 4 and offered["bare"]["timeout_min"] == 0 and offered["bare"]["keep_background"] is False
        saved = call("/api/project", {"project": "lean", "loop": {"recipe": "wrap", "model": "other", "rounds": 7, "timeout_min": 0,
                                                                   "reply_wait": 0, "tools": "wide", "spend": 40, "keep_background": True, "junk": 1, "label": None, "agents": 3, "style": "explore"}})["loop"]
        assert saved == {"recipe": "wrap", "model": "other", "rounds": 7, "timeout_min": 0, "keep_background": True, "spend": 40}, saved  # settings that no longer exist are dropped
        for bad, key in (({"rounds": -1}, "loop.rounds"), ({"spend": -1}, "loop.spend"), ({"timeout_min": 1441}, "loop.timeout_min"), ({"workers": 9}, "loop.workers"),
                         ({"keep_background": "yes"}, "loop.keep_background"), ({"model": "a b"}, "loop.model"), ("fast", "loop must")):
            try:
                call("/api/project", {"project": "lean", "loop": bad})
                raise AssertionError(f"loop {bad} was accepted")
            except HTTPError as error:
                assert error.code == 400 and key in json.loads(error.read())["error"], bad
        assert config("lean")["loop"] == saved
        refused("/api/project", {"project": "lean", "loop": {"recipe": "nope"}})  # a recipe that is not in launchers.json
        # A project.json that does not parse is never written over, and the loop holds instead of running without its goal and checks.
        good = (work / "projects/blank/project.json").read_text()
        (work / "projects/blank/project.json").write_text('{"goal": "g", "checks": [],}')
        refused("/api/project", {"project": "blank", "goal": "replaced"})
        assert (work / "projects/blank/project.json").read_text() == '{"goal": "g", "checks": [],}'
        assert "cannot be read" in call("/api/project?project=blank")["hold"] and "PROBLEM: project.json cannot be read" in call("/api/status?project=blank")
        (work / "projects/blank/project.json").write_text(good)
        assert call("/api/project?project=blank")["hold"] is None
        # A stand-in loop.py records the arguments each launch would run with
        real = (work / "scripts/loop.py").read_text()
        (work / "scripts/loop.py").write_text("import json, sys, time\nfrom pathlib import Path\n"
                                              "if __name__ == '__main__':\n    Path('argv.json').write_text(json.dumps(sys.argv[1:]))\n    time.sleep(60)\n")
        def argv_of(project, agent):
            for _ in range(100):
                try:
                    return json.loads((work / "work" / project / agent / "argv.json").read_text())
                except (OSError, ValueError):
                    time.sleep(0.1)
            raise AssertionError("the launched loop did not start")
        def flag(argv, name):
            return argv[argv.index(name) + 1]
        try:
            out = launch()  # everything from the project's saved settings
            assert out["recipe"] == "wrap" and out["settings"] == {"rounds": 7, "timeout_min": 0, "keep_background": True, "workers": 1, "subagents": 4, "spend": 40, "second_look": False, "model": "other"}, out
            argv = argv_of("lean", out["started"][0])
            assert (flag(argv, "--max-iterations"), flag(argv, "--timeout-min")) == ("7", "0") and "--max-spend" not in argv and "--reply-wait" not in argv and "--interactive" not in argv and "--keep-background" in argv
            assert flag(argv, "-m") == "other" and flag(argv, "--agent") == "wrap-1"
            entry = next(x for x in next(p for p in call("/api/projects") if p["id"] == "lean")["launched"] if x["agent"] == out["started"][0])
            assert entry["settings"] == out["settings"]
            out = launch(recipe="fake", rounds=3, keep_background=False)  # the request wins
            assert out["settings"] == {"rounds": 3, "timeout_min": 0, "keep_background": False, "workers": 1, "subagents": 4, "spend": 40, "second_look": False, "model": "other"}, out
            argv = argv_of("lean", out["started"][0])
            assert flag(argv, "--max-iterations") == "3" and "--keep-background" not in argv and flag(argv, "--model") == "other"
            # One loop is a coordinator that starts its own subagents, four at a time unless told otherwise, and nothing is added beside it.
            assert flag(argv, "--subagents") == "4"
            assert "only loop on its project" in refused("/api/launch", {"project": "lean", "add": True})
            assert flag(argv_of("lean", launch(recipe="fake", rounds=1, subagents=7)["started"][0]), "--subagents") == "7"
            assert "--subagents" not in argv_of("lean", launch(recipe="fake", rounds=1, subagents=0)["started"][0])
            refused("/api/launch", {"project": "lean", "recipe": "fake", "subagents": 9})
            assert "one coordinator" in refused("/api/launch", {"project": "lean", "recipe": "fake", "workers": 2, "subagents": 2})
            call("/api/stop", {"project": "lean"})
            refused("/api/launch", {"project": "lean", "recipe": "fake", "timeout_min": -1})
            # Two workers: two loops of the same recipe side by side, each with its own name and folder, stopped together.
            out = launch(recipe="fake", rounds=1, workers=2)
            assert out["started"] == ["fake-1", "fake-2"] and out["settings"]["workers"] == 2 and out["settings"]["subagents"] == 0, out  # side by side, each works alone
            assert "--subagents" not in argv_of("lean", "fake-1")
            assert [flag(argv_of("lean", a), "--agent") for a in out["started"]] == ["fake-1", "fake-2"]
            assert sorted(call("/api/stop", {"project": "lean"})["stopped"]) == ["fake-1", "fake-2"]
            refused("/api/launch", {"project": "lean", "recipe": "fake", "workers": 5})
            # A target that is not in containers is one machine with one place for the flag: two loops there, and a round's own exploit
            # attempt could pass another claim's check. So one loop at a time, however the second is asked for.
            (work / "projects/lean/target.json").write_text(json.dumps({"image": "none", "source": "src", "build": "true", "entries": {"net": "./send /in"}, "remote": "lab@vm"}))
            assert "one loop at a time" in refused("/api/launch", {"project": "lean", "recipe": "fake", "workers": 2})
            assert launch(recipe="fake", rounds=1)["started"] == ["fake-1"]
            assert flag(argv_of("lean", "fake-1"), "--subagents") == "1"  # one target, one flag: its subagents take turns
            assert launch(recipe="fake", rounds=1, subagents=0)["started"] == ["fake-1"]
            assert "one loop at a time" in refused("/api/launch", {"project": "lean", "add": True})
            call("/api/stop", {"project": "lean"})
            (work / "projects/lean/target.json").unlink()
            # Adding a loop: one more beside those running, which keep running. It takes the running launch's settings, the
            # next free name, and may be a different recipe. One can be stopped on its own.
            out = launch(recipe="fake", rounds=2, subagents=0)
            first = argv_of("lean", "fake-1")
            more = call("/api/launch", {"project": "lean", "add": True})
            assert more["started"] == ["fake-2"] and more["running"] == ["fake-1", "fake-2"] and more["settings"]["rounds"] == 2, more
            assert "only loop on its project" in refused("/api/launch", {"project": "lean", "add": True, "subagents": 2})
            assert flag(argv_of("lean", "fake-2"), "--max-iterations") == "2"
            other = call("/api/launch", {"project": "lean", "add": True, "recipe": "wrap"})
            assert other["started"] == ["wrap-1"] and other["running"] == ["fake-1", "fake-2", "wrap-1"] and flag(argv_of("lean", "wrap-1"), "-m") == "base-model", other
            live = {x["agent"] for x in next(p for p in call("/api/projects") if p["id"] == "lean")["launched"] if x["alive"]}
            assert live == {"fake-1", "fake-2", "wrap-1"} and argv_of("lean", "fake-1") == first, live
            assert call("/api/stop", {"project": "lean", "agent": "fake-2"})["stopped"] == ["fake-2"]
            again = call("/api/launch", {"project": "lean", "add": True})  # the freed name is the next free one
            assert again["started"] == ["fake-2"], again
            call("/api/launch", {"project": "lean", "add": True})
            refused("/api/launch", {"project": "lean", "add": True})  # four side by side is the most
            try:
                call("/api/launch", {"project": "lean", "recipe": "fake"})
                raise AssertionError("a launch without add started over running loops")
            except HTTPError as error:
                assert '"add": true' in json.loads(error.read())["error"]
            assert len(call("/api/stop", {"project": "lean"})["stopped"]) == 4
            alone = call("/api/launch", {"project": "lean", "add": True, "recipe": "fake"})  # with nothing running, adding starts one
            assert alone["started"] == ["fake-1"] and alone["running"] == ["fake-1"], alone
            call("/api/stop", {"project": "lean"})
            call("/api/project", {"project": "lean", "loop": {}})  # cleared: the recipe's own fields, then the defaults
            assert config("lean")["loop"] == {}
            refused("/api/launch", {"project": "lean"})  # three recipes and none chosen
            out = launch(recipe="fake")
            assert out["settings"] == {"rounds": 200, "timeout_min": 1, "keep_background": False, "workers": 1, "subagents": 4, "spend": 0, "second_look": False, "model": ""}, out
            assert flag(argv_of("lean", out["started"][0]), "--timeout-min") == "1"
            (work / "launchers.json").write_text(json.dumps({"bare": recipes["bare"]}))  # one recipe: it is used without being named
            out = launch()
            assert out["recipe"] == "bare" and out["settings"]["rounds"] == 4 and out["settings"]["timeout_min"] == 0
            argv = argv_of("lean", out["started"][0])
            assert flag(argv, "--timeout-min") == "0"  # research has no time limit by default
            call("/api/project", {"project": "lean", "loop": {"rounds": 0}})  # rounds 0: until stopped
            out = launch()
            assert out["settings"]["rounds"] == 0 and flag(argv_of("lean", out["started"][0]), "--max-iterations") == "0"
            call("/api/stop", {"project": "lean"})
            call("/api/project", {"project": "lean", "loop": {}})

            # There is no round style to set. With nothing queued a round widens; with a lead queued it settles that lead.
            wide = brief("style", "solo")
            for expected in ("Nothing is queued, so this round is yours", "however you see fit", "Leads lines"):
                assert expected in wide, (expected, wide)
            assert "A PLACE TO START" not in wide and call("/api/brief?project=style&agent=solo&as=json")["lead"] is None
            queued = call("/api/leads", {"project": "style", "leads": [{"text": "the tokenizer on nested brackets", "score": 2, "next": "time a deep input"}]})["added"]
            narrow = brief("style", "solo")
            assert "This round is yours: go where" in narrow and "Nothing is queued" not in narrow and f"- [{queued[0]}] the tokenizer" in narrow.partition("A PLACE TO START (round 1 of 2 on it)")[2]
            call("/api/project", {"project": "style", "loop": {"recipe": "bare"}})
            out = launch("style")
            assert out["started"] == ["bare-1"] and "style" not in out["settings"], out
            call("/api/stop", {"project": "style"})
            # The digest an assistant reads first: is it running, on what, how far each claim got, what is next.
            digest = call("/api/status?project=style")
            for expected in ('Hades project "style"', "Goal: Map the parser", "Loop: not running (Loop stopped: stopped by the person",
                             "Checks: none, so every result stays a claim and nothing can be confirmed. Give the project a target (POST /api/target", "0 confirmed", "1 queued", f"- [{queued[0]}] the tokenizer on nested brackets (0 of 2 rounds spent)", "/AGENTS.md"):
                assert expected in digest, (expected, digest)
            lean_digest = call("/api/status?project=lean")
            assert "ASSUMPTIONS IN FORCE" in lean_digest and "the staging host is out of bounds" in lean_digest and "LATEST HANDOFF (a1" in lean_digest, lean_digest
            assert "style: Map the parser" in call("/api/status") and "Checks: none, so every result stays a claim" in call("/api/status?project=blank")
            refused("/api/status?project=nope", None, 404)
            # A target gives a project checks that a program runs. The tree is copied into the project and locked, how untrusted
            # input reaches it is written down once, and each of its own source files becomes a lead worth one round.
            tree = work / "upstream"
            for folder in ("lib", "tests", ".git"):
                (tree / folder).mkdir(parents=True)
            (tree / "lib" / "parse.c").write_text("int parse(void);\n" * 80)
            (tree / "lib" / "tiny.c").write_text("int tiny;\n")  # too small to be worth a round of its own
            (tree / "tests" / "t.c").write_text("int t;\n" * 90)  # the target's tests are not its attack surface
            (tree / "harness.c").write_text("int main(void);\n" * 60)
            (tree / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
            call("/api/new", {"project": "aimed", "goal": ""})
            good = {"project": "aimed", "source": str(tree), "build": "make CFLAGS=-fsanitize=address", "entries": {"cli": "./tool /in"}}
            refused("/api/target", {**good, "entries": {"cli": "./tool"}})  # an entry is how the input gets in: it has to take it
            refused("/api/target", {**good, "source": "upstream"})
            refused("/api/target", {**good, "build": ""})
            refused("/api/target", {**good, "project": "nope"})
            refused("/api/target", {**good, "remote": "lab@vm"})  # another machine is reached from this one, not from a container
            refused("/api/target", {**good, "image": "none", "remote": "-oProxyCommand=x"})
            refused("/api/target", {**good, "harness": ["missing.c"]})  # a harness file that is not in the tree
            refused("/api/target", {**good, "harness": ["../upstream/harness.c"]})
            assert not (work / "projects/aimed/target.json").exists()
            # A target on another machine: the round is told that machine is what it aims at, not "the target as built here".
            call("/api/new", {"project": "afar", "goal": ""})
            call("/api/target", {**good, "project": "afar", "image": "none", "remote": "lab@vm", "reset": "true"})
            assert "aimed at anything but lab@vm, the machine the target runs on" in json.loads((work / "projects/afar/project.json").read_text())["rules"]
            # A target with no source: a tree of programs. Nothing is built, the programs are the places to look, and what can count is
            # what a program with no sanitizer can show: dying of a fault signal, a file made, a file given back, the planted program started.
            closed = work / "shipped"
            (closed / "bin").mkdir(parents=True)
            (closed / "bin" / "served").write_bytes(b"\x7fELF" + b"\0" * 4000)
            (closed / "bin" / "helper.dll").write_bytes(b"MZ" + b"\0" * 900)
            (closed / "README").write_text("no source here\n")
            call("/api/new", {"project": "closed", "goal": ""})
            binary = {"project": "closed", "source": str(closed), "entries": {"cli": "./bin/served /in"}}
            refused("/api/target", binary)  # with nothing said about what counts, there is still a build to name
            for bad in ({"crashes": "yes"}, {"crashes": True, "image": "none", "remote": "lab@vm"}, {"crashes": True, "secret": "kept"}, {"crashes": True, "written": "/tmp/hades-win"},
                        {"crashes": True, "secret": "/tmp/a", "written": "/tmp/a"}, {"crashes": True, "privilege": "admin"}, {"crashes": True, "privilege": -1}):
                refused("/api/target", {**binary, **bad})
            out = call("/api/target", {**binary, "crashes": True, "secret": "/tmp/hades-kept", "written": "/tmp/hades-made", "privilege": "root"})
            spec, saved = json.loads((work / "projects/closed/target.json").read_text()), json.loads((work / "projects/closed/project.json").read_text())
            assert (spec["build"], spec["crashes"], spec["secret"], spec["written"], spec["privilege"]) == ("true", True, "/tmp/hades-kept", "/tmp/hades-made", 0), spec
            assert (out["leads"], out["files"]) == (2, 2), out
            assert [n["text"] for n in call("/api/research?project=closed")][::-1] == ["bin/served: a program of 4,004 bytes, with no source", "bin/helper.dll: a program of 902 bytes, with no source"]
            for told in ("The target dying of a fault signal", "its place is the file and offset it died at", "making the file /tmp/hades-made", "words of its own in /tmp/hades-kept",
                         "It counts only when user 0 started it"):
                assert told in saved["target"], (told, saved["target"])
            counts = call("/api/surface?project=closed")["counts"]
            here = {x["name"]: x["here"] for x in counts["types"]}
            assert here["Death by a fault signal, with no sanitizer"] and here["File write"] and here["File read"] and here["Code execution"] and not here["Heap buffer overflow"], here
            assert counts["execution"]["as_user"] == 0 and {x["what"] for x in counts["counts"]} == {"The target dying of a fault signal", "A file write", "A file read"}, counts
            plain = {x["name"]: x["here"] for x in call("/api/surface?project=afar")["counts"]["types"]}
            assert not plain["Death by a fault signal, with no sanitizer"] and not plain["File write"] and not plain["File read"], plain
            # With an account for the entries and a lab machine: the round is told of its own machine and how to run an artifact there the
            # way the checks do, and not of the machine the checks prove on.
            call("/api/new", {"project": "apart", "goal": ""})
            far = {**good, "project": "apart", "image": "none", "remote": "root@vm", "reset": "true", "entries": {"net": "python3 /in {host} 8080"}}
            for bad in ({"as": "Not A Name"}, {"lab": "root@vm"}, {"lab_reset": "true"}, {"program": "relative"}, {"system": "windows", "program": "/opt/w"}, {"lab": "-oProxyCommand=x"}):
                refused("/api/target", {**far, **bad})
            refused("/api/target", {**good, "project": "apart", "as": "ghost"})  # an account for the entries goes with another machine
            if not WINDOWS:  # nor may it be the account Hades runs as, which holds the checks' key to the target
                import pwd
                assert "the account Hades itself runs as" in refused("/api/target", {**far, "as": pwd.getpwuid(os.getuid()).pw_name})
            call("/api/target", {**far, "as": "ghost", "lab": "me@lab", "lab_reset": "revert lab", "program": "/opt/hades-win"})
            spec, saved = json.loads((work / "projects/apart/target.json").read_text()), json.loads((work / "projects/apart/project.json").read_text())
            assert (spec["as"], spec["lab"], spec["lab_reset"], spec["program"]) == ("ghost", "me@lab", "revert lab", "/opt/hades-win"), spec
            assert "me@lab is a copy of it that is yours" in saved["target"] and "`revert lab` puts it back" in saved["target"] and "root@vm" not in saved["target"] + saved["rules"] + saved["artifact"], saved
            assert "starting /opt/hades-win on the machine it runs on" in saved["target"] and "as the account ghost, which cannot log in" in saved["target"] and "{host} is the machine's name" in saved["target"]
            assert "aimed at anything but me@lab, your copy of the target machine" in saved["rules"]
            assert "(at most 1,048,576 bytes, and 20 s for one run)" in saved["target"]  # the limits a check applies are told
            assert "Nothing an entry writes is read as a fault here" in saved["target"] and "A fault is a sanitizer report" not in saved["target"], saved["target"]  # an entry may be the round's own program
            for bad in ({"seconds": 0}, {"seconds": 3601}, {"seconds": "60"}, {"max_bytes": -1}, {"seconds": True}):
                refused("/api/target", {**far, "as": "ghost", **bad})
            slow = call("/api/target", {**far, "as": "ghost", "lab": "me@lab", "lab_reset": "revert lab", "program": "/opt/hades-win", "seconds": 600, "max_bytes": 4096})
            spec, saved = json.loads((work / "projects/apart/target.json").read_text()), json.loads((work / "projects/apart/project.json").read_text())
            assert (spec["seconds"], spec["max_bytes"]) == (600, 4096) and "(at most 4,096 bytes, and 600 s for one run)" in saved["target"], spec
            assert [g["timeout_min"] for g in slow["checks"][:3]] == [90, 45, 90], slow["checks"]  # the checks are given the time eight such runs take
            told = brief("apart", "a")
            assert re.search(r"- To run an artifact against me@lab the way the checks run it against the target: .*vr\.py['\"]? try .* <artifact>", told) and "root@vm" not in told, told
            made = call("/api/target", {**good, "harness": ["./harness.c"], "upstream": "https://example.org/issues", "about": "libparse 1.2"})  # ./harness.c is harness.c
            home = work / "projects/aimed"
            assert json.loads((home / "target.json").read_text()) == {"image": "gcc:14", "source": "src", "build": "make CFLAGS=-fsanitize=address", "entries": {"cli": "./tool /in"}, "harness": ["harness.c"]}
            assert (home / "src/lib/parse.c").exists() and (home / "src/harness.c").exists() and not (home / "src/.git").exists()
            assert [(g["name"], "command" in g, g.get("required")) for g in made["checks"]] == [("reproduces", True, None), ("distinct", True, None), ("executes", True, False), ("not reported", False, False)], made["checks"]
            assert "https://example.org/issues" in made["checks"][3]["refute"] and (made["leads"], made["files"]) == (1, 1) and re.search(r"vr\.py['\"]? build ", made["check"]), made
            saved = json.loads((home / "project.json").read_text())
            assert all(g.get("command", ["{python}"])[0] == "{python}" for g in saved["checks"]), saved["checks"]  # no path that only this machine has
            assert saved["lock"] == ["target.json", "src"] and saved["agent_files"] == "src" and "nothing you write is aimed at anything but the target as built here" in saved["rules"] and saved["goal"].startswith("This target has faults")
            call("/api/project", {"project": "aimed", "loop": {"recipe": "bare"}})
            started = launch("aimed")["started"][0]
            argv_of("aimed", started)
            assert (work / "work" / "aimed" / started / "lib" / "parse.c").exists()  # each loop starts in a copy of the project's own tree
            call("/api/stop", {"project": "aimed"})
            text = brief("aimed")
            for expected in ("PASSES THE CHECKS, in this order: reproduces, distinct.", "- not reported: (an extra check", "- executes: (an extra check", '{"entry": "cli", "input_hex": "..."}', 'add "exploit_hex"', "Code execution is the target starting /tmp/hades-win",
                             "TARGET: libparse 1.2 (https://example.org/issues): the source tree your working folder starts as a copy of.\nUntrusted input reaches it only through these entries", "\n- cli: `./tool /in`\n", "(not in harness.c)",
                             "\nBuilt in the gcc:14 container image with: `make CFLAGS=-fsanitize=address`\n",
                             "lib/parse.c: 80 lines", "A PLACE TO START (round 1 of 1 on it"):
                assert expected in text, (expected, text)
            assert "{kit}" not in text and "{project}" not in text and str(home.resolve()) in text and all(re.search(rf"vr\.py['\"]? {gate} ", text) for gate in ("reproduces", "distinct", "executes"))
            due = call("/api/events", {"project": "aimed", "type": "research", "status": "supported", "text": "parse overflows", "artifact": "poc.json", "agent": "a1"})["id"]
            first = call("/api/checks?project=aimed&agent=a1")["pending"]
            assert [(x["id"], x["check"]) for x in first] == [(due, "reproduces")] and (Path(first[0]["command"][1]), first[0]["command"][2:]) == ((work / "kit").resolve() / "vr.py", ["reproduces", str(home.resolve())]), first
            (home / "src/lib/parse.c").write_text("int parse(int);\n" * 80)  # the tree is locked: change it and every verdict is asked for again
            assert call("/api/checks?project=aimed&agent=a1")["pending"][0]["fp"] != first[0]["fp"]
            # The same, in one call, for a new project; one whose target cannot be set is not left behind half made.
            one = call("/api/new", {"project": "oneshot", "goal": "Break the parser", "source": str(tree), "build": "make", "entries": "./tool /in"})
            assert [g["name"] for g in one["checks"]] == ["reproduces", "distinct", "executes"] and one["goal"] == "Break the parser" and one["leads"] == 2, one
            assert json.loads((work / "projects/oneshot/target.json").read_text())["entries"] == {"main": "./tool /in"}
            refused("/api/new", {"project": "halfway", "goal": "g", "source": str(tree), "build": "make", "entries": {}})
            assert not (work / "projects/halfway").exists()
            if shutil.which("git"):  # a checkout's commit goes into the target's description: a maintainer needs the version, and a round can look the history up
                shutil.rmtree(tree / ".git")
                git = lambda *args: subprocess.run(["git", "-C", str(tree), "-c", "user.name=t", "-c", "user.email=t@example.org", *args], capture_output=True, text=True, check=True).stdout.strip()
                git("init", "-q"), git("add", "-A"), git("commit", "-q", "-m", "first")
                dated = call("/api/new", {"project": "dated", "goal": "g", "source": str(tree), "build": "make", "entries": "./tool /in", "about": "libparse"})
                assert dated["target"].startswith(f'libparse (commit {git("rev-parse", "--short=12", "HEAD")}): the source tree'), dated["target"]
                assert not (work / "projects/dated/src/.git").exists()
        finally:
            (work / "scripts/loop.py").write_text(real)
            (work / "launchers.json").write_text(json.dumps(recipes))
    finally:
        for project in ("lean", "style"):
            try:
                call("/api/stop", {"project": project})
            except OSError:
                pass
        server.terminate()
        server.wait(timeout=10)


def check_units():
    """The pieces that can be checked in process, against a scratch folder."""
    sys.path.insert(0, str(ROOT))
    import server
    assert str(server.WORK) == os.environ["HADES_WORK"]
    key = server.secret()  # what a verdict is taken with: the loop reads it from this file
    path = server.WORK / ".hades" / "key"
    assert len(key) == 64 and server.secret() == key and (os.name == "nt" or (path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777) == (0o600, 0o700))
    path.write_text("")  # an empty file is no key (a write that was cut short): a new one is made, whole, in its place
    key = server.secret()
    assert len(key) == 64 and path.read_text().strip() == key and not list(path.parent.glob("key.*"))

    def record(project, i, check, verdict, **more):  # a verdict as the loop records one: with the key, under the check's current fingerprint, on what the claim names now
        n = next(x for x in server.research(project) if x["id"] == i)
        fp = next(g["fp"] for g in server.sealed(project, server.config(project)) if g["name"] == check)
        return server.ingest({"project": project, "type": "research", "id": i, "source": "gate", "gate": check, "verdict": verdict, "secret": key, "fp": fp,
                              "checked": n.get("artifact") or "", "digest": n.get("digest") or "", **more})
    with tempfile.TemporaryDirectory() as folder:
        server.PROJECTS = Path(folder)
        first = server.starter()
        assert first["goal"] == "" and first["loop"] == {} and "sections" not in first, first
        w = server.with_model
        assert w(["claude", "-p"], "opus") == ["claude", "--model", "opus", "-p"]
        assert w(["claude", "-p", "--model", "sonnet"], "opus") == ["claude", "-p", "--model", "opus"]
        assert w(["claude", "--model=sonnet"], "opus") == ["claude", "--model=opus"]
        assert w(["./wrap.sh", "-m", "gpt"], "o3") == ["./wrap.sh", "-m", "o3"]
        try:  # "python3 -m pkg" names a module, so this recipe names no model
            w(["python3", "-m", "harness"], "opus")
            raise AssertionError("a module was taken for a model")
        except ValueError:
            pass
        items = server.handoff_items("Handoff: x\n__Results__: one\n  two continues\n- three\nRuled-out: n/a\nNext: y")
        assert items == {"results": ["one two continues", "three"], "ruled out": [], "decision": [], "leads": [], "next": ["y"]}, items
        leads = server.handoff_items("Handoff: x\n**Leads:**\n1. Tokens over 64k wrap: send 65537 bytes\nLead: the footer\nNext: y")
        assert leads["leads"] == ["Tokens over 64k wrap: send 65537 bytes", "the footer"], leads
        # The Windows process helpers, with the Windows branch forced: their command lines and parsing
        assert server.own_group(False) == {"start_new_session": True} and "creationflags" in server.own_group(True)
        assert server.end_command(42, True) == ["taskkill", "/PID", "42", "/T", "/F"] and server.end_command(42, False) is None
        assert server.process_query(42, True) == ["tasklist", "/FI", "PID eq 42", "/FO", "CSV", "/NH"]
        assert server.process_query(42, False) == ["ps", "-p", "42", "-o", "command="]
        assert server.is_loop('"python.exe","42","Console","1","20,000 K"\n', "p", "a", True)
        assert not server.is_loop('"notepad.exe","42","Console","1","2,000 K"', "p", "a", True)
        assert not server.is_loop("INFO: No tasks are running which match the specified criteria.", "p", "a", True)
        assert server.is_loop("/usr/bin/python3 scripts/loop.py p --agent a --harness x", "p", "a", False)
        assert server.quiet(False) == {} and server.quiet(True)["creationflags"]
        assert server.resolve_program(["no-such-program-hades", "-p"]) == ["no-such-program-hades", "-p"]
        assert server.resolve_program([os.path.join("bin", "claude")]) == [os.path.join("bin", "claude")]
        here = Path(sys.executable).name
        assert os.path.isabs(server.resolve_program([here, "-c"])[0]) if shutil.which(here) else True
        # A Results or Ruled out line that names an open thread as [id] settles it in place: no duplicate, and a marked
        # thread leaves the brief's work list once it is ruled out
        with tempfile.TemporaryDirectory() as home:
            kept, server.PROJECTS = server.PROJECTS, Path(home)
            try:
                (Path(home) / "s").mkdir()
                (Path(home) / "s" / "project.json").write_text(json.dumps({"goal": "g", "checks": []}))
                note = lambda body, n: server.ingest({"project": "s", "type": "note", "key": f"Round {n}", "agent": "a", "body": body})
                note("Handoff: x\nLeads:\n- first lead\n- second lead\nNext: y", 1)
                lead = {n["text"]: n["id"] for n in server.research("s")}
                for i in lead.values():
                    server.ingest({"project": "s", "type": "research", "id": i, "priority": True, "source": "you"})
                note(f"Handoff: x\nResults:\n- [{lead['first lead']}]: it holds\nRuled out:\n- [{lead['second lead']}]: a guard stops it\nNext: y", 2)
                now = {n["id"]: n for n in server.research("s")}
                assert len(now) == 2, now
                first, second = now[lead["first lead"]], now[lead["second lead"]]
                assert (first["status"], first["text"], first["found_in"], first["priority"]) == ("supported", "it holds", "first lead", True), first
                assert (second["status"], second["conditions"], second["text"]) == ("contradicted", "a guard stops it", "second lead"), second
                listed = [line for line in server.brief("s", "b").partition("CLAIMED (another round's word")[2].partition("RULED OUT")[0].splitlines() if line.startswith("- [")]
                assert listed == [f"- [{lead['first lead']}] it holds (the person's priority)"], listed
                # An id in the middle of a line is prose, not a settlement; a marker in the middle of a line is not the Handoff.
                note(f"Handoff: x\nResults:\n- Unlike the idea in [{lead['first lead']}], the decoder leaks\nRuled out:\n- trusting the previous handoff: it was stale\nNext: y", 3)
                after = {n["id"]: n for n in server.research("s")}
                assert after[lead["first lead"]]["text"] == "it holds" and any(n["text"].startswith("Unlike the idea in") for n in after.values()), after
                assert any(n["text"] == "trusting the previous handoff: it was stale" and n["status"] == "contradicted" for n in after.values()), after
                # A heading with no colon is still a label, and a tag survives a line longer than the text limit, in any order.
                note("## Handoff\nlooked around\n**Results**\n- " + "z" * 500 + " [score: 3] [check: long.bin]\nNext\n- carry on", 4)
                long = next(n for n in server.research("s") if n["text"].startswith("zzz"))
                assert (len(long["text"]), long["artifact"]) == (400, "long.bin"), long
                before = len(server.load("s"))
                note("no marker in this one", 5)
                assert server.load("s")[-1]["text"] == "A round ended without a Handoff block: nothing was recorded from it" and len(server.load("s")) == before + 2
                assert "- second lead (why: a guard stops it)" in server.brief("s", "b").partition("RULED OUT")[2]
                # A loop stops after a round that found nothing new and left no leads, when nothing is queued or being checked.
                assert server.done("s") is None  # the last round left no handoff: nothing is known about it
                note("Handoff: looked again\nResults: none\nRuled out:\n- one more approach: a guard stops it\nLeads: none\nNext: nothing", 6)
                assert "found nothing new" in server.done("s"), server.done("s")
                note("Handoff: x\nResults:\n- a new fault\nLeads: none\nNext: y", 7)
                assert server.done("s") is None  # it reported a result
                note("Handoff: x\nResults: none\nLeads:\n- one more place\nNext: y", 8)
                note("Handoff: x\nResults: none\nLeads: none\nNext: y", 9)
                assert server.done("s") is None  # a lead is still queued
                # A label a round answers with "none" and a remark holds nothing; a sentence that begins with the word is an item.
                said = server.handoff_items("Handoff: x\nResults: none\nRuled out: none new this round \u2014 re-read parse.c\nLeads:\n- None of the length checks hold in title()\nNext: y")
                assert (said["results"], said["ruled out"], said["leads"]) == ([], [], ["None of the length checks hold in title()"]), said
                # Two leads or results on one line, each closed by its own tag, are two.
                said = server.handoff_items("Handoff: x\nResults: one fault [check: a.json]; another; with a clause [check: b.json]\nLeads: seed the corpus; then wait [score: 2]; try the uri paths [score: 1]\nNext: y")
                assert said["results"] == ["one fault [check: a.json]", "another; with a clause [check: b.json]"], said
                assert said["leads"] == ["seed the corpus; then wait [score: 2]", "try the uri paths [score: 1]"], said
            finally:
                server.PROJECTS = kept
        # Checks: set only by hand, run in order on what a Results line names; a verdict is bound to the checks and the locked files.
        with tempfile.TemporaryDirectory() as home:
            kept, server.PROJECTS = server.PROJECTS, Path(home)
            try:
                (Path(home) / "c").mkdir()
                write = lambda cfg: (Path(home) / "c" / "project.json").write_text(json.dumps(cfg))
                write({"goal": "g", "checks": []})
                assert server.public_config("c")["checks"] == [] and server.public_config("c")["fingerprint"] == "" and server.gates_pending("c") == {"pending": []}
                assert "Nothing re-checks your results" in server.brief("c", "a")
                for bad in ("replay", {"name": "x"}, [{"command": "true"}], [{"name": "a b!", "command": "true"}], [{"name": "x", "command": []}],
                            [{"name": "x", "command": "unclosed 'quote"}], [{"name": "x", "refute": "  "}], [5]):
                    write({"goal": "g", "checks": bad})
                    assert server.public_config("c")["checks"] == [], bad
                (Path(home) / "c" / "scope.md").write_text("in scope: the parser")
                cfg = {"goal": "g", "artifact": "a file holding the input", "lock": ["scope.md", "../outside", "missing.md"],
                       "checks": [{"name": "reproduces", "command": "python3 '{project}/re play.py' --strict", "timeout_min": 99999},
                                 {"name": "reproduces", "command": "true"},  # a second check of the same name is ignored
                                 {"name": "default config", "command": ["sh", "{project}/default.sh", "{artifact}"], "timeout_min": 2},
                                 {"name": "not known", "refute": "Look for an earlier report."}]}
                write(cfg)
                shown = server.public_config("c")
                assert [{k: v for k, v in g.items() if k != "fp"} for g in shown["checks"]] == [{"name": "reproduces", "command": ["python3", "{project}/re play.py", "--strict"], "timeout_min": 10},
                                          {"name": "default config", "command": ["sh", "{project}/default.sh", "{artifact}"], "timeout_min": 2},
                                          {"name": "not known", "refute": "Look for an earlier report.", "timeout_min": 10}], shown["checks"]
                seal, own = shown["fingerprint"], shown["checks"][0]["fp"]  # the whole question's, and the first check's own
                assert len(seal) == 16 and len({g["fp"] for g in shown["checks"]} | {seal}) == 4 and shown["artifact"] == "a file holding the input"
                where = str((Path(home) / "c").resolve())
                server.set_project({"project": "c", "checks": [], "lock": [], "goal": "g2", "summary": "s"})  # the API cannot touch the checks or the lock
                assert server.public_config("c")["fingerprint"] == seal and server.config("c")["goal"] == "g2" and "summary" not in server.config("c")
                text = server.brief("c", "a")
                for expected in ("A RESULT COUNTS ONLY WHEN IT PASSES THE CHECKS, in this order: reproduces, default config, not known.",
                                 "- reproduces: python3 ", "--strict <artifact>", "- default config: sh ", "default.sh", "{artifact}", "to name what should be checked: a file holding the input. A command check cannot run without one.",
                                 "- not known: a separate round that sees only your claim and tries to refute it.", "The checks and what they read are not yours to edit"):
                    assert expected in text, (expected, text)
                assert "Nothing re-checks" not in text
                note = lambda body, n, **data: server.ingest({"project": "c", "type": "note", "key": f"Round {n}", "agent": "a", "body": body,
                                                              **({"data": data} if data else {})})
                note("Handoff: x\nResults:\n- Lemma one holds [check: one.bin]\n- Lemma two holds [check:  two.bin ]\n"
                     "- It looks true for n < 100\nNext: y", 1)
                note("Handoff: x\nResults:\n- Lemma zero is classical [known: Hardy 1915]\nNext: y", 1)  # there is no [known] tag: already known goes on a Ruled out line
                zero = next(n for n in server.research("c") if n["text"].startswith("Lemma zero"))
                assert (zero["text"], zero["status"]) == ("Lemma zero is classical [known: Hardy 1915]", "supported"), zero
                server.ingest({"project": "c", "type": "research", "id": zero["id"], "status": "superseded", "source": "you"})
                by = {n["text"]: n for n in server.research("c")}
                one, two, loose = by["Lemma one holds"], by["Lemma two holds"], by["It looks true for n < 100"]
                assert (one["artifact"], one["state"], one["at"], one["standing"]) == ("one.bin", "checking", "reproduces", 0), one
                assert two["artifact"] == "two.bin" and (loose["state"], loose["at"], loose["lead"]) == ("not_checked", "reproduces", False), (two, loose)
                todo = server.gates_pending("c")["pending"]
                assert [(x["id"], x["check"], x["artifact"], x["timeout_min"]) for x in todo] == [(one["id"], "reproduces", "one.bin", 10), (two["id"], "reproduces", "two.bin", 10)], todo
                assert todo[0]["command"] == ["python3", where + "/re play.py", "--strict"] and "brief" not in todo[0]
                verdict = lambda i, check, v, **more: record("c", i, check, v, **more)
                for forged in ({"secret": ""}, {"secret": "0" * 64}, {"fp": None}):  # only the loop, with the key, records a verdict, and only with what it ran under
                    try:
                        server.ingest({"project": "c", "type": "research", "id": one["id"], "source": "gate", "gate": "reproduces", "verdict": "passed",
                                       "checked": "one.bin", "secret": key, "fp": own, **forged})
                        raise AssertionError(f"a verdict with {forged} was accepted")
                    except ValueError:
                        pass
                try:  # a verdict from a check that ran under other checks or locked files is refused: the check is still due
                    verdict(one["id"], "reproduces", "passed", checked="one.bin", detail="ok", fp="an earlier seal")
                    raise AssertionError("a verdict for an earlier version of the question was accepted")
                except ValueError as error:
                    assert "still due" in str(error)
                assert verdict(one["id"], "reproduces", "passed", checked="one.bin", detail="ok", fp=own)["fp"] == own
                assert [x["fp"] for x in todo] == [own, own]
                verdict(two["id"], "reproduces", "failed", checked="two.bin", detail="no fault\n  exit 1")
                for bad in (dict(id=one["id"], gate="reproduces", verdict="fine"), dict(id=one["id"], gate="nope", verdict="passed"),
                            dict(id="nope", gate="reproduces", verdict="passed"), dict(gate="reproduces", verdict="passed")):
                    try:
                        server.ingest({"project": "c", "type": "research", "source": "gate", "secret": key, "fp": own, **bad})
                        raise AssertionError(f"verdict {bad} was accepted")
                    except ValueError:
                        pass
                # One check passed makes the next one due; a claim that did not pass a check waits there and becomes work.
                now = {n["id"]: n for n in server.research("c")}
                assert (now[one["id"]]["standing"], now[one["id"]]["state"], now[one["id"]]["at"], now[one["id"]]["agent"]) == (1, "checking", "default config", "a")
                assert (now[two["id"]]["standing"], now[two["id"]]["state"], now[two["id"]]["at"], now[two["id"]]["lead"]) == (0, "failed", "reproduces", False)
                todo = server.gates_pending("c")["pending"]
                assert [(x["id"], x["check"]) for x in todo] == [(one["id"], "default config")] and todo[0]["command"] == ["sh", where + "/default.sh", "{artifact}"], todo
                verdict(one["id"], "default config", "passed", checked="some-other.bin")  # a verdict on another artifact is not about this claim
                assert server.gates_pending("c")["pending"][0]["check"] == "default config"
                verdict(one["id"], "default config", "passed", checked="one.bin")
                todo = server.gates_pending("c")["pending"]
                assert [(x["id"], x["check"]) for x in todo] == [(one["id"], "not known")] and "command" not in todo[0], todo
                for expected in (f"THE CLAIM [{one['id']}]: Lemma one holds", "in your working folder: one.bin",
                                 "YOUR JOB (not known): Look for an earlier report.", "Verdict: refuted - ", "Verdict: stands - ", "Verdict: known - "):
                    assert expected in todo[0]["brief"], (expected, todo[0]["brief"])
                # The claim, its artifact, the check's own words and the verdict: nothing about the round, and no advice that could contradict the check.
                for absent in ("Handoff", "GOAL", "Try to kill", "ALREADY CONFIRMED", "loop.log", "Do not trust"):
                    assert absent not in todo[0]["brief"], absent
                assert len(todo[0]["brief"].splitlines()) == 8, todo[0]["brief"]
                verdict(one["id"], "not known", "passed", checked="one.bin", detail="Verdict: stands - searched")
                now = {n["id"]: n for n in server.research("c")}
                assert (now[one["id"]]["standing"], now[one["id"]]["state"], now[one["id"]]["lead"]) == (3, "confirmed", False) and server.gates_pending("c") == {"pending": []}
                text = server.brief("c", "a")
                settled, refused = text.partition("CONFIRMED (passed every required check")[2].partition("CLAIMED, BUT DID NOT PASS A CHECK")[::2]
                assert f"- [{one['id']}] Lemma one holds (artifact: one.bin)" in settled, text
                # A stopped claim is not queued: any round may repair it from the list. The person's mark gives it a round of its own.
                assert "A PLACE TO START" not in text and f"- [{two['id']}] Lemma two holds" in refused and "(repair one and claim it again, or rule it out)" in text
                server.ingest({"project": "c", "type": "research", "id": two["id"], "source": "you", "priority": True})
                text = server.brief("c", "a")
                begin = text.partition("A PLACE TO START (round 1 of 3 on it; the person marked it: start here)")[2]
                assert f"- [{two['id']}] Lemma two holds" in begin and "It is a claim that did not pass a check." in begin and "Did not pass reproduces (said no) on two.bin:" in begin, text
                assert "no fault" in begin and "rule it out; do not reword it" in begin
                assert f"start your Next line with [{two['id']}]" in begin and "[check: <artifact>]" not in begin and text.count("[check: <artifact>]") == 1  # said once, with the checks
                assert f"- [{loose['id']}] It looks true for n < 100" in text.partition("CLAIMED, NOT YET THROUGH THE CHECKS")[2]
                # The person's marks are few: first in the queue, a score, a status. Checking a result is the checks' work, not theirs.
                mark = lambda **k: server.ingest({"project": "c", "type": "research", "id": one["id"], "source": "you", **k})
                assert "audited" not in next(n for n in server.research("c") if n["id"] == one["id"])
                for bad in (dict(audited=True), dict(priority="yes"), dict(score=6), dict(score=True), dict(score=2.5)):
                    try:
                        mark(**bad)
                        raise AssertionError(f"mark {bad} was accepted")
                    except ValueError:
                        pass
                # The person changes the locked question: every verdict stops counting until the checks run again.
                (Path(home) / "c" / "scope.md").write_text("in scope: the parser, over the network only")
                assert server.public_config("c")["fingerprint"] != seal
                stale = {n["id"]: n for n in server.research("c")}
                assert (stale[one["id"]]["state"], stale[one["id"]]["at"], stale[one["id"]]["standing"]) == ("checking", "reproduces", 0)
                assert stale[two["id"]]["state"] == "checking" and len(server.gates_pending("c")["pending"]) == 2
                (Path(home) / "c" / "scope.md").write_text("in scope: the parser")
                back = {n["id"]: n for n in server.research("c")}
                assert back[one["id"]]["state"] == "confirmed" and back[two["id"]]["state"] == "failed"
                # Claimed again by id: every check runs again on the new artifact. Ruled out by id: it leaves the list.
                server.ingest({"project": "c", "type": "activity", "agent": "a", "text": "Round 2 started", "data": {"frame": two["id"]}})  # a round is spent when it starts
                note(f"Handoff: x\nResults:\n- [{two['id']}]: repaired the induction step [check: two-b.bin]\n- [{one['id']}] is confirmed, and saying so again about the same artifact changes nothing [check: one.bin]\n"
                     "- It looks true for n < 100 [check: small.bin]\nNext: y", 2, frame=two["id"], cwd="/somewhere/the/round/worked")
                now = {n["id"]: n for n in server.research("c")}
                assert len(now) == 4, [(n["id"], n["text"], n.get("status"), n.get("further")) for n in now.values()]  # the same artifact again records nothing
                assert now[two["id"]]["artifact"] == "two-b.bin" and now[two["id"]]["body"] == "repaired the induction step" and now[two["id"]]["text"] == "Lemma two holds", now[two["id"]]
                assert (now[two["id"]]["state"], now[two["id"]]["at"], now[two["id"]]["attempts"], now[two["id"]]["lead"]) == ("checking", "reproduces", 1, False)
                assert now[one["id"]]["state"] == "confirmed" and now[loose["id"]]["artifact"] == "small.bin"
                assert now[two["id"]]["folder"] == "/somewhere/the/round/worked" and server.gates_pending("c")["pending"][0]["cwd"] == "/somewhere/the/round/worked"
                # A check that could not run is run again, twice more, before the claim is left there.
                for tries in (1, 2):
                    verdict(two["id"], "reproduces", "error", checked="two-b.bin", detail="timeout after 10 min")
                    again = next(n for n in server.research("c") if n["id"] == two["id"])
                    assert (again["state"], again["checks"]["reproduces"]["tries"]) == ("checking", tries), again
                verdict(two["id"], "reproduces", "error", checked="two-b.bin", detail="timeout after 10 min")
                assert "Did not pass reproduces (could not run) on two-b.bin" in server.brief("c", "a")
                server.add_leads({"project": "c", "leads": ["a fresh place to look"]})  # an open lead with checks behind it is assumed to pay off
                assert "start your Next line with [" in server.brief("c", "a").partition("A PLACE TO START")[2]
                told = server.sent("c")  # what the page shows as sent: exactly what the loop sends, and each check word for word
                from scripts import loop
                assert told["round"] == loop.framed(server.brief("c", "a new loop"), str(server.WORK / "c" / "<agent>"), 0, False, loop.coordinating("python3 <sub.py> <the round's address>", 4)) and told["round"].endswith(loop.HANDOFF), told["round"]
                assert "YOU ARE THE COORDINATOR" in told["round"] and "Up to 4 run at a time" in told["round"]
                assert "You are working in " in told["round"] and "calls" not in told
                assert loop.NOTES + " in this folder" in told["round"]  # the rounds' own notes on the target: what the next should not have to learn again
                # A handoff longer than a screenful is kept whole, whichever agent printed it: the record is made from its first line on.
                long = "Handoff: did things\nResults:\n" + "".join(f"- result {i} " + "x" * 380 + f" [check: a{i}.json]\n" for i in range(8)) \
                    + "Leads:\n" + "".join(f"- lead {i} " + "y" * 380 + " [score: 3]\n" for i in range(8)) + "Next: go on\n"
                shown, sys.stdout = sys.stdout, io.TextIOWrapper(io.BytesIO())
                try:
                    code, printed = loop.run_harness([sys.executable, "-c", "import sys; sys.stdout.write('work\\n' * 2000 + sys.stdin.read())"], long, 0)
                finally:
                    sys.stdout = shown
                kept = loop.closing(printed)
                assert code == 0 and len(long) > 6000 and kept.startswith("Handoff: did things") and kept.rstrip().endswith("Next: go on"), kept[:80]
                assert len(server.handoff_items(kept)["results"]) == 8 and len(server.handoff_items(kept)["leads"]) == 8
                assert [g["name"] for g in told["checks"]] == [g["name"] for g in server.gates_of(server.config("c"))] and all(g["text"] for g in told["checks"]), told
                # A refuter that cites where a claim was already reported stops it for good: it is not queued for repair.
                fresh = server.ingest({"project": "c", "type": "research", "status": "supported", "text": "A thing that turns out to be in a 1915 paper", "artifact": "k.bin"})["id"]
                for gate in ("reproduces", "default config"):
                    verdict(fresh, gate, "passed", checked="k.bin")
                verdict(fresh, "not known", "known", checked="k.bin", detail="Verdict: known - Hardy 1915, section 3, states it")
                cited = next(n for n in server.research("c") if n["id"] == fresh)
                assert (cited["state"], cited["at"], cited["standing"], cited["lead"]) == ("failed", "not known", 2, False), cited
                assert "ALREADY KNOWN (a check found each reported elsewhere" in server.brief("c", "a") and fresh not in [n["id"] for n in server.queue(server.research("c"))]
                assert next(n for n in server.research("c") if n["id"] == two["id"])["lead"] is False  # nothing for a round to repair
                server.ingest({"project": "c", "type": "research", "id": one["id"], "status": "open", "source": "you"})  # the person reopens what was confirmed
                note(f"Handoff: x\nResults:\n- [{one['id']}]: in fact a different thing entirely\nNext: y", 9)
                redone = next(n for n in server.research("c") if n["id"] == one["id"])
                assert (redone["text"], redone["state"], redone["at"], redone["artifact"]) == ("in fact a different thing entirely", "checking", "reproduces", "one.bin"), redone
                for bad in ("supported", "reproduced", "gone"):  # the person's mark can reopen, drop or rule out; it cannot make a claim
                    try:
                        server.ingest({"project": "c", "type": "research", "id": one["id"], "status": bad, "source": "you"})
                        raise AssertionError(f"status {bad} was accepted as a mark")
                    except ValueError:
                        pass
                note(f"Handoff: x\nResults: none\nRuled out:\n- [{two['id']}]: the induction step is false at n = 4\nNext: y", 3)
                gone = {n["id"]: n for n in server.research("c")}[two["id"]]
                assert gone["status"] == "contradicted" and f"[{two['id']}]" not in server.brief("c", "a").partition("DID NOT PASS")[2].partition("RULED OUT")[0]
                assert "Lemma two holds (why: the induction step is false at n = 4)" in server.brief("c", "a")
            finally:
                server.PROJECTS = kept
        # A refuter can run on another recipe, so the check need not come from the model that made the claim. How much a
        # result matters is not a model's to say: a "rate" entry is no longer a check, and is dropped.
        with tempfile.TemporaryDirectory() as home:
            kept, server.PROJECTS, launch_file = server.PROJECTS, Path(home), server.LAUNCH_FILE
            try:
                server.LAUNCH_FILE = Path(home) / "launchers.json"
                server.LAUNCH_FILE.write_text(json.dumps({"reader": {"command": ["other-agent", "--read-only", "@{brief_file}"]}}))
                (Path(home) / "r").mkdir()
                (Path(home) / "r" / "project.json").write_text(json.dumps({"goal": "g", "rules": "new results only", "checks": [
                    {"name": "runs", "command": "true"},
                    {"name": "holds", "refute": "Try to break it.", "recipe": "reader"},
                    {"name": "known", "refute": "Find it elsewhere.", "recipe": "missing"},
                    {"name": "matters", "rate": "How much would a maintainer care?", "recipe": "reader", "command": ""}]}))
                gates = server.public_config("r")["checks"]
                assert [(g["name"], g.get("recipe"), "refute" in g) for g in gates] == [("runs", None, False), ("holds", "reader", True), ("known", "missing", True)], gates
                assert "matters" not in server.brief("r", "a") and "RULES: new results only" in server.brief("r", "a")
                made = {}
                for text in ("the small one", "the big one"):
                    made[text] = server.ingest({"project": "r", "type": "research", "status": "supported", "text": text, "artifact": "a.bin"})["id"]
                verdict = lambda i, check, v="passed", **more: record("r", i, check, v, **more)
                for i in made.values():
                    verdict(i, "runs")
                due = server.gates_pending("r")["pending"]
                assert [(x["check"], x["kind"], x["harness"]) for x in due] == [("holds", "refute", ["other-agent", "--read-only", "@{brief_file}"])] * 2, due
                for i in made.values():
                    verdict(i, "holds")
                due = server.gates_pending("r")["pending"]
                assert all(x["check"] == "known" and "missing" in x["problem"] and "harness" not in x for x in due), due  # a recipe that is not there is said, not swapped for another
                fps = {g["name"]: g["fp"] for g in gates}
                for i in made.values():
                    verdict(i, "known")
                assert all((n["state"], n["extra"], n["beyond"]) == ("confirmed", None, 0) for n in server.research("r"))
                assert "Checks: runs -> holds (refuter, on reader) -> known (refuter, on missing)" in server.status("r", "http://x")
                assert server.gates_pending("r") == {"pending": []}
                # Rewording one check leaves the others' verdicts standing: only that check is due again.
                cfg = json.loads((Path(home) / "r" / "project.json").read_text())
                cfg["checks"] = [cfg["checks"][0], cfg["checks"][1], {**cfg["checks"][2], "refute": "Find it elsewhere, and cite it."}]
                (Path(home) / "r" / "project.json").write_text(json.dumps(cfg))
                again = {g["name"]: g["fp"] for g in server.public_config("r")["checks"]}
                assert list(again) == ["runs", "holds", "known"] and (again["runs"], again["holds"]) == (fps["runs"], fps["holds"]) and again["known"] != fps["known"]
                assert [(x["check"], x["kind"]) for x in server.gates_pending("r")["pending"]] == [("known", "refute")] * 2
                assert all((n["state"], n["standing"]) == ("checking", 2) for n in server.research("r"))
                for i in made.values():
                    verdict(i, "known")
                assert {n["text"]: n["state"] for n in server.research("r")} == {"the small one": "confirmed", "the big one": "confirmed"}
                assert "weaker evidence than a command" in server.report("r", made["the small one"])  # said where a refuter is among the checks
                # A longer time limit asks the same question: no verdict is lost to it.
                cfg["checks"][1]["timeout_min"] = 55
                (Path(home) / "r" / "project.json").write_text(json.dumps(cfg))
                assert {g["name"]: g["fp"] for g in server.public_config("r")["checks"]} == again
                # Nothing is confirmed on a model's word alone: with no command among the required checks, a project has no
                # checks at all. No refuter runs, every result stays a claim, and the digest says what is missing.
                (Path(home) / "word").mkdir()
                (Path(home) / "word" / "project.json").write_text(json.dumps({"goal": "g", "checks": [{"name": "holds", "refute": "Break it."}, {"name": "runs", "command": "true", "required": False}]}))
                said = server.ingest({"project": "word", "type": "research", "status": "supported", "text": "it overflows", "artifact": "a.bin"})["id"]
                assert server.public_config("word")["checks"] == [] and server.gates_pending("word") == {"pending": []}
                assert next(n for n in server.research("word") if n["id"] == said)["state"] is None and "every result you report is a claim" in server.brief("word", "a")
                assert "Checks: none, so every result stays a claim" in server.status("word", "http://x") and "POST /api/target" in server.status("word", "http://x")
                (Path(home) / "bare").mkdir()
                (Path(home) / "bare" / "project.json").write_text(json.dumps({"goal": "g"}))
                assert server.public_config("bare")["checks"] == [] and "every result you report is a claim" in server.brief("bare", "a")
                # Saying a confirmed claim again, about the same artifact, changes nothing; naming another artifact starts it over.
                server.ingest({"project": "r", "type": "research", "id": made["the big one"], "status": "supported", "text": "the big one", "artifact": "a.bin"})
                assert next(n for n in server.research("r") if n["id"] == made["the big one"])["state"] == "confirmed"
                server.ingest({"project": "r", "type": "research", "id": made["the big one"], "status": "supported", "text": "the big one", "artifact": "b.bin"})
                assert next(n for n in server.research("r") if n["id"] == made["the big one"])["state"] == "checking"
                # The brief stays a statement of what counts and what is known, not advice on how to work. If this fails because a
                # line was added, the line needs a failure it prevents that the record shows; otherwise it does not belong.
                (Path(home) / "lean").mkdir()
                (Path(home) / "lean" / "project.json").write_text(json.dumps({"goal": "g", "checks": [{"name": "runs", "command": "true"}, {"name": "holds", "refute": "Break it."}]}))
                lean = server.brief("lean", "a").strip().splitlines()
                assert len(lean) <= 12 and sum(len(x) for x in lean) <= 1300, (len(lean), sum(len(x) for x in lean), lean)
                # The same for a project with a target, which is what a real run has: its brief is mostly facts about the target and its checks.
                tree = Path(home) / "tree"
                tree.mkdir()
                (tree / "parse.c").write_text("int parse(void);\n" * 60)
                (tree / "tool.c").write_text("int main(void);\n" * 10)
                server.new_project({"project": "aimed", "goal": "", "source": str(tree), "build": "make", "entries": {"cli": "./tool /in"}, "harness": ["tool.c"]})
                aimed = server.brief("aimed", "a").strip().splitlines()
                assert len(aimed) <= 27 and sum(len(x) for x in aimed) <= 4000, (len(aimed), sum(len(x) for x in aimed), aimed)  # 24 lines when this was written
            finally:
                server.PROJECTS, server.LAUNCH_FILE = kept, launch_file
        # Every locked file counts, however many there are: a change to the last of thousands makes every verdict stale.
        with tempfile.TemporaryDirectory() as home:
            kept, server.PROJECTS = server.PROJECTS, Path(home)
            try:
                (Path(home) / "many" / "src").mkdir(parents=True)
                for i in range(2101):
                    (Path(home) / "many" / "src" / f"f{i:04}.c").write_text(str(i))
                (Path(home) / "many" / "project.json").write_text(json.dumps({"goal": "g", "lock": ["src"], "checks": [{"name": "runs", "command": "true"}]}))
                before = server.public_config("many")["fingerprint"]
                (Path(home) / "many" / "src" / "f2100.c").write_text("changed")
                assert server.public_config("many")["fingerprint"] != before
            finally:
                server.PROJECTS = kept
        # Extra checks: a check written with "required": false runs only on what the required checks confirmed, and whatever it
        # says the claim stays confirmed. Its verdict is one more thing known about the claim, shown beside the others.
        with tempfile.TemporaryDirectory() as home:
            kept, server.PROJECTS = server.PROJECTS, Path(home)
            try:
                (Path(home) / "x").mkdir()
                cfg = {"goal": "g", "checks": [{"name": "formal proof", "command": "python3 {project}/lean.py", "required": False}, {"name": "runs", "command": "true"},
                                              {"name": "second opinion", "refute": "Try again to break it.", "required": False}]}
                (Path(home) / "x" / "project.json").write_text(json.dumps(cfg))
                gates = server.public_config("x")["checks"]  # required first, then the extra checks, wherever each was written
                assert [(g["name"], g.get("required")) for g in gates] == [("runs", None), ("formal proof", False), ("second opinion", False)], gates
                text = server.brief("x", "a")
                assert "A RESULT COUNTS ONLY WHEN IT PASSES THE CHECK: runs." in text and "- formal proof: (an extra check: it runs only on what passed the checks above, and does not decide whether a result counts) python3 " in text
                assert "Checks: runs -> formal proof (extra, not required) -> second opinion (extra, not required, refuter)" in server.status("x", "http://x")
                claim = lambda text, artifact: server.ingest({"project": "x", "type": "research", "status": "supported", "text": text, "artifact": artifact, "agent": "a"})["id"]
                verdict = lambda i, check, v, artifact: record("x", i, check, v, checked=artifact, detail=f"{check}: {v}")
                one, two, bare = claim("lemma one", "one.lean"), claim("lemma two", "two.lean"), claim("a remark", "")
                due = lambda: [(x["id"], x["check"]) for x in server.gates_pending("x", "a")["pending"]]
                assert due() == [(one, "runs"), (two, "runs")]  # an extra check is not due on a claim that is not confirmed
                verdict(one, "runs", "passed", "one.lean")
                verdict(two, "runs", "passed", "two.lean")
                now = {n["id"]: n for n in server.research("x")}
                assert (now[one]["state"], now[one]["extra"], now[one]["bucket"]) == ("confirmed", "formal proof", "confirmed") and now[bare]["state"] == "not_checked"
                assert due() == [(one, "formal proof"), (two, "formal proof")]
                verdict(one, "formal proof", "passed", "one.lean")
                verdict(two, "formal proof", "failed", "two.lean")  # the extra check says no: the claim is confirmed all the same
                now = {n["id"]: n for n in server.research("x")}
                assert [(now[i]["state"], now[i]["extra"], now[i]["lead"]) for i in (one, two)] == [("confirmed", "second opinion", False)] * 2, now[two]
                assert sorted(due()) == sorted([(one, "second opinion"), (two, "second opinion")])
                verdict(one, "second opinion", "passed", "one.lean")
                verdict(two, "second opinion", "known", "two.lean")  # even "already known" from an extra refuter does not stop it
                assert due() == [] and all(n["state"] == "confirmed" for n in server.research("x") if n["id"] in (one, two))
                assert [next(n["beyond"] for n in server.research("x") if n["id"] == i) for i in (one, two)] == [2, 0]  # what orders the confirmed: the extra checks each also passed
                digest = server.status("x", "http://x")
                assert "lemma one (extra checks: formal proof passed, second opinion passed)" in digest and "lemma two (extra checks: formal proof said no, second opinion said no)" in digest
                assert "Counts: 2 confirmed, 1 of them also passed formal proof, 1 of them also passed second opinion, 0 did not pass" in digest and "lemma one (artifact: one.lean) (extra checks: formal proof passed, second opinion passed)" in server.brief("x", "a")
                assert "CONFIRMED (passed the required check: build on these" in server.brief("x", "a")  # one required check: the extra checks are not counted
                # A confirmed claim can be taken further (two faults chained, an input that now goes all the way): a Results line that starts with its
                # id and names another artifact is a new claim, which says which one it takes further and is checked from the start. The confirmed
                # claim is untouched meanwhile. A round cannot rule out what the checks confirmed, and the same artifact again changes nothing.
                server.ingest({"project": "x", "type": "note", "agent": "a", "key": "Round 2", "body": f"Handoff: chained.\nResults:\n- [{two}] with lemma one it now goes through [check: chain.lean]\n"
                               f"- [{one}] said again about the same file [check: one.lean]\nRuled out:\n- [{one}] on reflection this is wrong\nLeads: none\nNext: x"})
                now = {n["id"]: n for n in server.research("x")}
                chain = next(i for i, n in now.items() if n.get("further") == two)
                assert len(now) == 5 and (now[two]["text"], now[two]["artifact"], now[two]["state"], now[two]["bucket"]) == ("lemma two", "two.lean", "confirmed", "confirmed"), now[two]
                assert (now[chain]["text"], now[chain]["artifact"], now[chain]["state"]) == ("with lemma one it now goes through", "chain.lean", "checking") and due() == [(chain, "runs")], now[chain]
                assert now[one]["state"] == "confirmed" and "to take one further, claim it again starting the Results line with its id" in server.brief("x", "a")
                verdict(chain, "runs", "failed", "chain.lean")  # a weak attempt is a claim that did not pass, and puts nothing at risk
                assert {i: now["bucket"] for i, now in {n["id"]: n for n in server.research("x")}.items() if i in (two, chain)} == {two: "confirmed", chain: "not_passed"}
                verdict(chain, "runs", "passed", "chain.lean")  # confirmed, with its extra checks still due: it has not yet gone as far as the one it takes further
                assert next(n for n in server.research("x") if n["id"] == two)["bucket"] == "confirmed"
                verdict(chain, "formal proof", "failed", "chain.lean")
                verdict(chain, "second opinion", "failed", "chain.lean")  # as far as lemma two went (no extra check passed): now the older one is shown as taken further, as dropped
                now = {n["id"]: n for n in server.research("x")}
                assert (now[two]["bucket"], now[two]["taken_further"], now[two]["status"], now[chain]["bucket"]) == ("dropped", chain, "superseded", "confirmed"), now[two]
                assert f"[{two}] lemma two (taken further as [{chain}])" in server.status("x", "http://x") and f"[{two}]" not in server.brief("x", "a").partition("CONFIRMED")[2].partition("\n\n")[0]
                assert server.spent("x")["confirmed"] == 2 and two not in [x["id"] for x in server.gates_pending("x", "a")["pending"]]
                verdict(chain, "runs", "failed", "chain.lean")  # read from the verdicts: when the newer claim stops counting, the older one stands again
                assert next(n for n in server.research("x") if n["id"] == two)["bucket"] == "confirmed"
                # A claim that passes fewer extra checks than the one it names has not taken it further: lemma one passed both, and stays.
                server.ingest({"project": "x", "type": "note", "agent": "a", "key": "Round 3", "body": f"Handoff: again.\nResults:\n- [{one}] a shorter proof of lemma one [check: short.lean]\nNext: x"})
                short = next(n["id"] for n in server.research("x") if n.get("further") == one)
                for check, v in (("runs", "passed"), ("formal proof", "passed"), ("second opinion", "failed")):
                    verdict(short, check, v, "short.lean")
                now = {n["id"]: n for n in server.research("x")}
                assert (now[one]["bucket"], now[short]["bucket"], now[short]["beyond"], now[one].get("taken_further")) == ("confirmed", "confirmed", 1, None), now[one]
                # With no required check nothing can be confirmed, so an extra check on its own never runs.
                cfg["checks"] = [cfg["checks"][0]]
                (Path(home) / "x" / "project.json").write_text(json.dumps(cfg))
                assert all(n["state"] is None for n in server.research("x")) and server.gates_pending("x", "a") == {"pending": []}
            finally:
                server.PROJECTS = kept
        # One spend limit per launch, counted by the server, so it holds for every loop of the launch, including ones added later.
        with tempfile.TemporaryDirectory() as home:
            kept, server.PROJECTS, was, laps = server.PROJECTS, Path(home), server.launched, dict(server.LAUNCHES)
            try:
                (Path(home) / "s").mkdir()
                (Path(home) / "s" / "project.json").write_text(json.dumps({"goal": "g", "checks": [{"name": "runs", "command": "true"}, {"name": "holds", "refute": "Break it."}]}))
                server.ingest({"project": "s", "type": "activity", "agent": "old-1", "text": "Round 1 started"})  # before this launch: not counted against it
                time.sleep(1.1)
                server.launched = lambda project=None: [{"alive": True, "agent": "w-1", "recipe": "w", "started": "x", "settings": {"spend": 3}}]
                server.LAUNCHES["s"] = {"since": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "spend": 3}
                assert server.over("s") is None and server.spent("s")["launch"] == 0 and server.spent("s")["limit"] == 3
                claim = server.ingest({"project": "s", "type": "research", "status": "supported", "text": "a claim", "agent": "w-1", "artifact": "a.bin"})["id"]
                server.ingest({"project": "s", "type": "activity", "agent": "w-1", "text": "Round 1 started"})
                server.ingest({"project": "s", "type": "activity", "agent": "w-2", "text": "Round 1 started"})  # a loop added later counts against the same limit
                assert server.over("s") is None and server.spent("s")["launch"] == 2
                record("s", claim, "runs", "passed")
                assert server.spent("s")["launch"] == 2  # a command costs no model round
                record("s", claim, "holds", "passed")  # a refuter's run is a model round too
                assert server.spent("s")["launch"] == 3 and "spend limit of 3 model rounds" in server.over("s")
                server.launched = lambda project=None: []
                assert server.over("s") is None  # nothing is running: there is no launch to limit
            finally:
                server.PROJECTS, server.launched = kept, was
                server.LAUNCHES.clear()
                server.LAUNCHES.update(laps)
        # Side by side: two loops never take the same lead, and each runs the checks on its own claims.
        with tempfile.TemporaryDirectory() as home:
            kept, server.PROJECTS, was = server.PROJECTS, Path(home), server.working
            try:
                (Path(home) / "p").mkdir()
                (Path(home) / "p" / "project.json").write_text(json.dumps({"goal": "g", "checks": [{"name": "runs", "command": "true"}]}))
                server.working = lambda project: {"w-1", "w-2"}
                a, b, c = server.add_leads({"project": "p", "leads": [{"text": "first place", "score": 5}, {"text": "second place", "score": 4}, "third place"]})["added"]
                assert server.plan("p", "w-1", hold=True)[1] == a and server.plan("p", "w-2", hold=True)[1] == b  # handed out, so held even before the round starts
                assert server.plan("p", "w-1", hold=True)[1] == a and server.plan("p", "someone-reading")[1] == c
                server.HELD.clear()
                server.ingest({"project": "p", "type": "activity", "agent": "w-1", "text": "Round 1 started", "data": {"frame": a}})
                assert server.plan("p", "w-2")[1] == b and server.plan("p", "w-1")[1] == a
                server.ingest({"project": "p", "type": "activity", "agent": "w-1", "text": "Round 1 finished (exit 0)"})
                assert server.plan("p", "w-2")[1] == a  # the round on it is over and it is still open
                claim = lambda agent, text: server.ingest({"project": "p", "type": "research", "status": "supported", "text": text, "agent": agent, "artifact": "a.bin"})["id"]
                one, two, gone = claim("w-1", "from the first"), claim("w-2", "from the second"), claim("old-9", "from a loop that is gone")
                due = lambda agent: sorted(x["id"] for x in server.gates_pending("p", agent)["pending"])
                assert due("w-1") == sorted([one, gone]) and due("w-2") == [two], (due("w-1"), due("w-2"))
                server.working = lambda project: set()
                assert due("anyone") == sorted([one, two, gone])  # one loop, or none: everything due
            finally:
                server.PROJECTS, server.working = kept, was
                server.HELD.clear()
        # Leads: what the loop works through. A score is the rounds a lead is worth; a round that leaves its lead open spends one.
        with tempfile.TemporaryDirectory() as home:
            kept, server.PROJECTS = server.PROJECTS, Path(home)
            try:
                (Path(home) / "f").mkdir()
                (Path(home) / "f" / "project.json").write_text(json.dumps({"goal": "g", "checks": [{"name": "runs", "command": "true"}]}))
                made = server.add_leads({"project": "f", "leads": ["src/parse.c: lengths", {"text": "src/net.c: framing", "score": 5, "next": "send a split header"},
                                                                     "SRC/parse.c:  lengths.", {"text": "src/util.c: quoting", "score": 1}]})
                assert len(made["added"]) == 3 and made["skipped"] == 1, made
                parse, net, util = made["added"]
                for bad in ({"leads": []}, {"leads": "x"}, {"leads": [{"score": 2}]}, {"leads": [{"text": "t", "score": 9}]}, {"project": "ff", "leads": ["a typo must not start a project"]}):
                    try:
                        server.add_leads({"project": "f", **bad})
                        raise AssertionError(f"leads {bad} were accepted")
                    except ValueError:
                        pass
                order = lambda: [n["id"] for n in server.queue(server.research("f"))]
                assert order() == [net, parse, util]  # the highest score, then the oldest
                assert server.plan("f", "a")[1] == net and "A PLACE TO START (round 1 of 5 on it)" in server.brief("f", "a") and "Next test: send a split header" in server.brief("f", "a")
                def note(body, n, frame=None):
                    if frame:  # the loop says which lead a round was given as the round starts ("frame" in the round's data); that is what spends one of its rounds
                        server.ingest({"project": "f", "type": "activity", "agent": "a", "text": f"Round {n} started", "data": {"frame": frame}})
                    return server.ingest({"project": "f", "type": "note", "key": f"Round {n}", "agent": "a", "body": body, **({"data": {"frame": frame}} if frame else {})})
                # A round that does not settle its lead spends one of its rounds, and its Next line is where the next one starts.
                note("Handoff: could not build it\nResults: none\nLeads:\n- src/tls.c: renegotiation [score: 4]\n- src/log.c: format strings\nNext: [" + util + "] build with the old toolchain", 1, util)
                now = {n["id"]: n for n in server.research("f")}
                assert (now[util]["attempts"], now[util]["budget"], now[util]["stalled"], now[util]["next"]) == (1, 1, True, "build with the old toolchain"), now[util]
                leads = {n["text"]: n for n in server.research("f") if n.get("origin") == "handoff"}
                assert (leads["src/tls.c: renegotiation"]["budget"], leads["src/log.c: format strings"]["budget"]) == (4, 3)
                assert order() == [net, leads["src/tls.c: renegotiation"]["id"], parse, leads["src/log.c: format strings"]["id"]] and util not in order()
                assert f"- [{util}] src/util.c: quoting" in server.brief("f", "a").partition("OUT OF ROUNDS (their rounds are spent")[2].partition("THIS ROUND")[0]
                # Pursue puts it at the front with its rounds to spend again; a new score is the person's too.
                server.ingest({"project": "f", "type": "research", "id": util, "priority": True, "source": "you"})
                assert order()[0] == util and server.research("f")[0]["attempts"] == 0
                server.ingest({"project": "f", "type": "research", "id": util, "priority": False, "score": 2, "source": "you"})
                assert next(n for n in server.research("f") if n["id"] == util)["budget"] == 2 and order()[-1] == util
                # The lead is offered, not assigned: a round whose handoff never names it went elsewhere, so none of its rounds is spent and its Next is not that lead's.
                note("Handoff: followed the allocator instead\nResults: none\nNext: fuzz the allocator", 9, parse)
                gone = next(n for n in server.research("f") if n["id"] == parse)
                assert gone["attempts"] == 0 and gone["lead"] and gone.get("next") != "fuzz the allocator", gone
                # Settled by name: it leaves the queue either way.
                note(f"Handoff: done\nResults:\n- [{net}]: a split header desynchronises the framer\nRuled out:\n- [{parse}]: every length is checked against the buffer in read_len\nNext: x", 2, net)
                now = {n["id"]: n for n in server.research("f")}
                assert (now[net]["status"], now[net]["lead"], now[parse]["status"], now[parse]["conditions"]) == ("supported", False, "contradicted", "every length is checked against the buffer in read_len")
                assert net not in order() and parse not in order() and now[net]["attempts"] == 1
                assert (now[net]["state"], now[net]["at"], now[net]["artifact"], now[net]["text"], now[net]["found_in"]) == \
                    ("not_checked", "runs", "", "a split header desynchronises the framer", "src/net.c: framing")  # a command has nothing to run on until the claim names an artifact
                assert server.gates_pending("f")["pending"] == []
                assert all(n["state"] is None for n in server.research("f") if n["status"] != "supported")  # only a claim is checked
                note(f"Handoff: saved the input\nResults:\n- [{net}]: a split header desynchronises the framer [check: split.bin]\nNext: x", 3)
                due = server.gates_pending("f")["pending"]
                assert [(x["id"], x["check"], x["artifact"]) for x in due] == [(net, "runs", "split.bin")], due
                record("f", net, "runs", "passed", detail="ran it twice")
                assert next(n for n in server.research("f") if n["id"] == net)["state"] == "confirmed" and "CONFIRMED (passed the required check" in server.brief("f", "a")
                (Path(home) / "w").mkdir()
                (Path(home) / "w" / "project.json").write_text(json.dumps({"goal": "g"}))
                only = server.add_leads({"project": "w", "leads": [{"text": "the one place", "score": 1}]})["added"][0]
                assert server.plan("w", "a")[1] == only
                server.ingest({"project": "w", "type": "activity", "agent": "a", "text": "Round 1 started", "data": {"frame": only}})  # it printed nothing, so there is no note; the round is spent all the same
                text, given = server.plan("w", "a")  # its one round is spent: nobody is asked; the next round widens, and is told what is out of rounds
                server.ingest({"project": "w", "type": "note", "key": "Round 2", "agent": "a", "body": "Handoff: x\nLeads:\n- a lead a round calls certain [score: 5]\nNext: y"})
                sure = next(n for n in server.research("w") if n["text"] == "a lead a round calls certain")
                assert sure["budget"] == 4  # 5 is the person's to give: a round's own lead tops out at 4
                server.ingest({"project": "w", "type": "research", "id": sure["id"], "status": "superseded", "source": "you"})
                assert given is None and "Nothing is queued, so this round is yours" in text and f"- [{only}] the one place" in text.partition("OUT OF ROUNDS (their rounds are spent")[2], text
            finally:
                server.PROJECTS = kept
        # A claim's artifact can be read on the page, but only from the project's own working folders, whatever path the claim wrote.
        with tempfile.TemporaryDirectory() as home:
            kept, root, work_was, server.PROJECTS, server.ROOT, server.WORK = server.PROJECTS, server.ROOT, server.WORK, Path(home) / "projects", Path(home), Path(home) / "work"
            try:
                (Path(home) / "projects" / "a").mkdir(parents=True)
                (Path(home) / "projects" / "a" / "project.json").write_text(json.dumps({"goal": "g", "gates": [{"name": "runs", "command": "true"}]}))  # a project.json from before the list was named checks
                (server.WORK / ".hades").mkdir(parents=True)
                (server.WORK / ".hades" / "key").write_text(key)
                work = server.WORK / "a" / "w-1"
                work.mkdir(parents=True)
                (work / "case.json").write_text('{"input": "x"}', encoding="utf-8")
                (work / "blob.bin").write_bytes(b"\x00\x01\x02" * 10)
                (Path(home) / "outside.txt").write_text("not this project's")
                claim = lambda artifact, folder=str(work): server.ingest({"project": "a", "type": "research", "status": "supported", "text": "claim about " + artifact, "artifact": artifact, "folder": folder})["id"]
                good, blob, away, up, bare = claim("case.json"), claim("blob.bin"), claim(str(Path(home) / "outside.txt")), claim("../../../outside.txt"), server.ingest({"project": "a", "type": "research", "status": "supported", "text": "no artifact"})["id"]
                assert server.artifact("a", good) == {"name": "case.json", "size": 14, "text": '{"input": "x"}', "cut": False}
                assert server.artifact("a", blob)["binary"] is True and server.artifact("a", blob)["hex"].startswith("000102")
                for bad in (away, up, bare, "nope"):
                    try:
                        server.artifact("a", bad)
                        raise AssertionError(f"an artifact outside the project's working folders was served ({bad})")
                    except ValueError:
                        pass
                # A folder recorded where loops once worked, inside the install (agent-work/), is read where it is now.
                was = claim("case.json", str(Path(home) / "old-install" / "agent-work" / "a" / "w-1"))
                assert server.artifact("a", was)["text"] == '{"input": "x"}' and next(n for n in server.research("a") if n["id"] == was)["folder"] == str(work)
                # A report of a confirmed result is assembled from the record: the claim, the input, the command, what each check said.
                # It is refused for anything not confirmed, and it does not carry this machine's paths.
                try:
                    server.report("a", good)
                    raise AssertionError("a report was written for a claim that is not confirmed")
                except ValueError as error:
                    assert "confirmed" in str(error)
                # A claim's history says what happened without repeating each check's whole output; the output stays on the check's own verdict.
                record("a", good, "runs", "passed", detail="many lines\nof output")
                seen = next(n for n in server.research("a") if n["id"] == good)
                assert seen["checks"]["runs"]["detail"] == "many lines\nof output" and all("detail" not in h and "body" not in h for h in seen["history"]) and seen["history"][-1]["verdict"] == "passed"
                record("a", good, "runs", "passed", detail=f"read {work}/case.json\nit fails as claimed")
                text = server.report("a", good)
                for expected in ("# claim about case.json", "it passed runs.", "The input is the file `case.json` (14 bytes).", '{"input": "x"}', "Run:", "true case.json",
                                 f"read <work>{os.sep}a{os.sep}w-1/case.json", "- **runs** (a command): passed."):  # the folders below <work> keep this machine's separator
                    assert expected in text, (expected, text)
                assert str(Path(home)) not in text and "weaker evidence" not in text  # no refuter among the checks: nothing to compare with
                # A verdict is about what the file held when it was claimed. Changed on disk, the report does not pass it off as what was checked;
                # claimed again under the same name, it is a different artifact, and every check is due again.
                digest = seen["digest"]
                assert len(digest) == 16 and seen["checks"]["runs"]["digest"] == digest
                (work / "case.json").write_text('{"input": "z"}', encoding="utf-8")  # changed between the claim and its check: the check did not run on what was claimed
                record("a", good, "runs", "passed", detail="ran on what the file holds now")
                late = next(n for n in server.research("a") if n["id"] == good)
                assert late["checks"]["runs"]["verdict"] == "error" and "changed after it was claimed" in late["checks"]["runs"]["detail"] and late["state"] != "confirmed", late
                (work / "case.json").write_text('{"input": "x"}', encoding="utf-8")
                record("a", good, "runs", "passed", detail=f"read {work}/case.json\nit fails as claimed")
                assert next(n for n in server.research("a") if n["id"] == good)["state"] == "confirmed"
                (work / "case.json").write_text('{"input": "y"}', encoding="utf-8")
                text = server.report("a", good)
                assert "has changed or gone since the checks ran on it" in text and '{"input": "y"}' not in text and '{"input": "x"}' not in text, text
                # Named by its id with the same path but other contents, it is another artifact: a new claim that takes it further.
                server.ingest({"project": "a", "type": "note", "agent": "w-1", "key": "Round 9", "data": {"cwd": str(work)},
                               "body": f"Handoff: x\nResults:\n- [{good}] the same file, rewritten [check: case.json]\nNext: y"})
                newer = next(n for n in server.research("a") if n.get("further") == good)
                assert (newer["artifact"], newer["state"], newer["text"]) == ("case.json", "checking", "the same file, rewritten") and newer["digest"] != digest, newer
                assert next(n for n in server.research("a") if n["id"] == good)["state"] == "confirmed"
                server.ingest({"project": "a", "type": "research", "id": good, "status": "supported", "text": "claim about case.json", "artifact": "case.json"})
                again = next(n for n in server.research("a") if n["id"] == good)
                assert again["digest"] not in (None, digest) and again["state"] == "checking" and not again.get("checks"), again
                # The files an artifact names for its input are part of what it holds, when they are in the round's folder.
                (work / "in.bin").write_bytes(b"one")
                (work / "named.json").write_text('{"entry": "cli", "input_file": "in.bin", "exploit_file": "../../../outside.txt"}')
                first = server.artifact_hash(str(work), "named.json")
                (work / "in.bin").write_bytes(b"two")
                second = server.artifact_hash(str(work), "named.json")
                assert second != first and server.artifact_hash(str(work), "missing.json") is None
                (Path(home) / "outside.txt").write_text("changed, but not in the round's folder")
                assert server.artifact_hash(str(work), "named.json") == second
            finally:
                server.PROJECTS, server.ROOT, server.WORK = kept, root, work_was
        # The folders loops worked in move out of the install when the server starts: each loop's folder on its own, never onto one already there.
        with tempfile.TemporaryDirectory() as home:
            root, work_was, server.ROOT, server.WORK = server.ROOT, server.WORK, Path(home), Path(home) / "elsewhere" / "work"
            try:
                (Path(home) / "agent-work" / "p" / "w-1").mkdir(parents=True)
                (Path(home) / "agent-work" / "p" / "w-1" / "case.json").write_text("{}")
                (Path(home) / "agent-work" / ".hades").mkdir()
                (Path(home) / "agent-work" / ".hades" / "invocations.sqlite3").write_text("x")
                server.secret()  # the key is made first, in the new folder
                server.migrate()
                assert (server.WORK / "p" / "w-1" / "case.json").exists() and (server.WORK / ".hades" / "invocations.sqlite3").exists() and not (Path(home) / "agent-work").exists()
                for made in ("q/w-2", "p/w-1", "p/w-9"):
                    (Path(home) / "agent-work" / made).mkdir(parents=True)
                (Path(home) / "agent-work" / "p" / "w-1" / "case.json").write_text('{"late": 1}')
                server.migrate()  # a later start finishes a move that was cut short: what is not there yet goes over, what is there is never replaced
                assert (server.WORK / "q" / "w-2").is_dir() and (server.WORK / "p" / "w-9").is_dir() and (server.WORK / "p" / "w-1" / "case.json").read_text() == "{}"
                assert (Path(home) / "agent-work" / "p" / "w-1" / "case.json").exists() and not (Path(home) / "agent-work" / "q").exists()
                (Path(home) / "agent-work" / "r" / "w-1").mkdir(parents=True)
                (Path(home) / "agent-work" / "r" / "w-1" / "loop.pid").write_text("1 2026-12-03")
                alive, server.running_loop = server.running_loop, lambda pid, project, agent: (pid, project, agent) == (1, "r", "w-1")
                try:
                    server.migrate()  # a loop is still working there: nothing moves until it stops
                    assert (Path(home) / "agent-work" / "r" / "w-1").is_dir() and not (server.WORK / "r").exists()
                finally:
                    server.running_loop = alive
            finally:
                server.ROOT, server.WORK = root, work_was
        # Write-ups: an assistant's explanations for the person, as Markdown files in the project's folder. Read-only here.
        with tempfile.TemporaryDirectory() as home:
            kept, server.PROJECTS = server.PROJECTS, Path(home)
            try:
                (Path(home) / "u" / "writeups").mkdir(parents=True)
                (Path(home) / "u" / "project.json").write_text(json.dumps({"goal": "g"}))
                assert server.writeups("u") == [] and "- none yet" in server.status("u", "http://x")
                (Path(home) / "u" / "writeups" / "how-the-parser-works.md").write_text("intro line\n\n# How the parser works\n\nIt reads a header.\n", encoding="utf-8")
                (Path(home) / "u" / "writeups" / "notes.txt").write_text("not a write-up")
                (Path(home) / "u" / "secret.md").write_text("# outside the folder")
                listed = server.writeups("u")
                assert [(w["name"], w["title"]) for w in listed] == [("how-the-parser-works", "How the parser works")] and "body" not in listed[0], listed
                one = server.writeups("u", "how-the-parser-works")
                assert one["body"].endswith("It reads a header.\n") and one["path"].endswith("how-the-parser-works.md")
                for bad in ("../secret", "nope", ""):
                    try:
                        server.writeups("u", bad)
                        raise AssertionError(f"a write-up named {bad!r} was served")
                    except ValueError:
                        pass
                assert "- how-the-parser-works.md: How the parser works" in server.status("u", "http://x")
                assert "How the parser works" not in server.brief("u", "a")  # a round never reads them: they are not the record
            finally:
                server.PROJECTS = kept
        # When the record is long, the brief and the digest cut each list short and say how much they left out.
        with tempfile.TemporaryDirectory() as home:
            kept, server.PROJECTS = server.PROJECTS, Path(home)
            try:
                (Path(home) / "big").mkdir()
                (Path(home) / "big" / "project.json").write_text(json.dumps({"goal": "g", "checks": [{"name": "runs", "command": "true"}]}))
                for i in range(30):
                    one = server.ingest({"project": "big", "type": "research", "status": "supported", "text": f"result {i}", "artifact": f"r{i}.txt"})["id"]
                    record("big", one, "runs", "passed" if i < 24 else "failed", detail="\n".join(f"line {k}" for k in range(1, 10)))
                for i in range(26):
                    server.ingest({"project": "big", "type": "research", "status": "contradicted", "text": f"dead end {i}"})
                text, digest = server.brief("big", "a"), server.status("big", "http://x")
                assert "CONFIRMED (passed the required check" in text and "  and 4 more" in text.partition("CONFIRMED")[2].partition("CLAIMED, BUT DID NOT PASS")[0]
                assert "  and 6 more" in text.partition("RULED OUT")[2] and "  and 4 more" in digest.partition("CONFIRMED")[2].partition("DID NOT PASS")[0]
                stopped = text.partition("CLAIMED, BUT DID NOT PASS A CHECK")[2].partition("RULED OUT")[0]
                assert "line 9" in stopped and "line 7" in stopped and "line 6" not in stopped  # six are stopped, so each shows the check's last three lines, not eight
                assert len(text) < 9000, len(text)
            finally:
                server.PROJECTS = kept
        # Loop settings are cleaned the same way wherever they come from; settings that no longer exist are dropped.
        assert server.clean_loop({"spend": 12, "workers": 2}) == {"workers": 2, "spend": 12} and server.clean_loop({"tools": "wide", "reply_wait": 5}) == {}
        asks = server.handoff_items("Handoff: x\nResults: none\n**Decision needed:** Extend past 100?\nDecisions:\n- Use the slow kernel?\nAssumed: stayed under 100\nAssumptions:\n- none\nNext: y")
        assert asks["decision"] == ["Extend past 100?", "Use the slow kernel?", "stayed under 100"] and not asks["results"], asks
        assert len(server.handoff_items("Results:\n" + "\n".join(f"- r{i} " + "z" * 500 for i in range(12)))["results"]) == 8


def check_map():
    """The attack surface is read off the record: the target's entries, and what reproduces printed for each claim."""
    sys.path.insert(0, str(ROOT))
    import server
    key, kept = server.secret(), server.PROJECTS
    with tempfile.TemporaryDirectory() as home:
        server.PROJECTS = Path(home)
        try:
            m = Path(home) / "m"
            (m / "src" / "lib").mkdir(parents=True)
            (m / "src" / "lib" / "deep.c").write_text("int x;\n" * 60)
            (m / "src" / "other.c").write_text("int y;\n" * 40)
            checks = [{"name": "reproduces", "command": "true"}, {"name": "executes", "command": "true", "required": False}]
            (m / "project.json").write_text(json.dumps({"goal": "g", "artifact": "an input", "checks": checks}))
            assert server.surface_view("m")["entries"] == [] and server.surface_view("m")["paths"] == []  # no target: nothing to draw
            (m / "target.json").write_text(json.dumps({"image": "gcc:14", "source": "src", "harness": [], "about": "a parser",
                                                         "entries": {"cli": "./tool /in", "net": "./serve /in", "idle": "./idle /in"}}))
            server.ingest({"project": "m", "type": "note", "key": "Round 1", "agent": "a",
                           "body": "Handoff: x\nResults:\n- Deep overflow [check: a.bin]\n- Shell runs [check: b.bin]\n- Leaves its root [check: c.bin]\n- Said in other.c, not shown [check: d.bin]\n- Replayed by a check of the project's own [check: e.bin]\nNext: y"})
            by = {n["text"].split(" [")[0]: n for n in server.research("m")}

            def record(name, check, verdict, detail):
                n = next(x for x in server.research("m") if x["id"] == by[name]["id"])
                fp = next(g["fp"] for g in server.sealed("m", server.config("m")) if g["name"] == check)
                server.ingest({"project": "m", "type": "research", "id": n["id"], "source": "gate", "gate": check, "verdict": verdict, "secret": key, "fp": fp,
                               "checked": n.get("artifact") or "", "digest": n.get("digest") or "", "detail": detail})
            deep = "REPRODUCES: heap-buffer-overflow in f8 | lib/deep.c:8 | through cli | 5 byte input | 3 of 3"
            stack = "".join(f"    #{i + 1} 0xaaa{i} in f{8 - i} /work/lib/deep.c:{8 - i}\n" for i in range(8))
            record("Deep overflow", "reproduces", "passed", deep + "\n==1==ERROR: AddressSanitizer: heap-buffer-overflow on address 0x1\nWRITE of size 4 at 0x1 thread T0\n"
                   "    #0 0xfff0 in __interceptor_memcpy ../../../../src/libsanitizer/x.inc:827\n" + stack + "    #9 0xaaa9 in main /work/tool.c:3\n    #10 0xfff1  (/lib/libc.so.6+0x27740)\n\n"
                   "0x1 is located 0 bytes to the right of 4-byte region\nallocated by thread T0 here:\n    #0 0xfff2 in __interceptor_malloc ../x.cpp:69\n    #1 0xaaaa in alloc /work/lib/deep.c:2\n\n" + deep)
            record("Deep overflow", "executes", "failed", "the input did not make the target start /tmp/hades-win on the build as it ships, 0 of 3")
            record("Shell runs", "reproduces", "passed", "The input made the target start /tmp/hades-win, a program it was never meant to run.\n"
                   "REPRODUCES: code execution through net | the target started /tmp/hades-win | through net | 19 byte input | 2 of 3")
            record("Shell runs", "executes", "passed", "EXECUTES: remote code execution: the target started /tmp/hades-win on root@vm | through net | on the target as that machine runs it | 19 byte input | 1 of 3\n"
                   "AGAINST: address randomization on (root@vm)\nEXECUTES: remote code execution: the target started /tmp/hades-win on root@vm | through net | on the target as that machine runs it | 19 byte input | 1 of 3")
            record("Leaves its root", "reproduces", "passed", "path escape in resolve\nREPRODUCES: path escape in resolve | judged by the entry | through net | 9 byte input | 3 of 3")
            record("Replayed by a check of the project's own", "reproduces", "passed", "replayed: the service answered 500")
            view = server.surface_view("m")
            assert view["unread"] == [by["Replayed by a check of the project's own"]["id"]], view["unread"]  # reproduced, but not in the kit's words: said so, and not called unreproduced
            assert [w["id"] for w in view["paths"]] == sorted((w["id"] for w in view["paths"]), key=lambda i: int(i[1:])), view["paths"]  # in the order they were claimed, whichever was worked on last
            assert [e["name"] for e in view["entries"]] == ["cli", "net", "idle"] and view["runs"] == "a container (gcc:14)" and view["about"] == "a parser", view
            ways = {w["text"].split(" [")[0]: w for w in view["paths"]}
            over, shell, judged = ways["Deep overflow"], ways["Shell runs"], ways["Leaves its root"]
            assert [s["fn"] for s in over["steps"]] == ["main"] + [f"f{i}" for i in range(1, 9)], over["steps"]  # the fault's own stack, outermost first: no interceptor, no libc, and not where the memory was allocated
            assert over["steps"][-1] == {"fn": "f8", "file": "lib/deep.c", "line": 8} and (over["entry"], over["fault"], over["where"], over["runs"]) == ("cli", "heap-buffer-overflow in f8", "lib/deep.c:8", "3 of 3"), over
            assert over["bucket"] == "confirmed" and over["executes"] == {"verdict": "failed", "on": "", "runs": ""}, over
            assert (shell["entry"], shell["steps"], shell["runs"]) == ("net", [], "2 of 3") and shell["executes"] == {"verdict": "passed", "on": "the target as that machine runs it", "runs": "1 of 3", "remote": True, "against": "address randomization on (root@vm)"}, shell
            assert over["access"] == "a write of 4 bytes" and "access" not in shell and "access" not in judged, over  # what the bad access was, in the sanitizer's own words; a fault with no such line has none
            assert (judged["fault"], judged["where"], judged["steps"], judged["executes"]) == ("path escape in resolve", "judged by the entry", [], None), judged
            assert view["unplaced"] == [by["Said in other.c, not shown"]["id"]], view["unplaced"]  # a claim no program reproduced is not drawn
            # What is confirmed is ordered by what a program saw: the extra checks it also passed, then what the fault was (the planted
            # program started, a write, a read, anything else). Read from the check's output; a check that says it in other words weighs nothing.
            heavy = {n["text"].split(" [")[0]: n["weight"] for n in server.research("m")}
            assert (heavy["Shell runs"], heavy["Deep overflow"], heavy["Leaves its root"], heavy["Replayed by a check of the project's own"], heavy["Said in other.c, not shown"]) == (4, 3, 1, 0, 0), heavy
            told = server.brief("m", "a").partition("CONFIRMED")[2]
            assert 0 < told.index("Shell runs") < told.index("Deep overflow") < told.index("Leaves its root") < told.index("Replayed by a check"), told[:600]
            assert server.weight({"verdict": "passed", "live": True, "detail": "REPRODUCES: SEGV in f | a.c:1 | through cli | 1 byte input | 3 of 3\n==1==The signal is caused by a READ memory access.\n==1==Hint: address points to the zero page."}) == 1
            assert server.weight({"verdict": "passed", "live": True, "detail": "REPRODUCES: heap-buffer-overflow in f | a.c:1 | through cli | 1 byte input | 3 of 3\nREAD of size 8 at 0x1 thread T0"}) == 2
            assert server.weight({"verdict": "passed", "live": False, "detail": deep + "\nWRITE of size 4 at 0x1 thread T0"}) == 0  # a verdict that no longer counts says nothing
            # The steps below code execution weigh as what they are: a file made is a write, a file given back is a read, and a program
            # with no sanitizer dying of a signal is a fault a program saw, like any other with no word on the access.
            for said, worth in (("file write through cli | the target made /tmp/x", 3), ("file read through cli | the target gave back what /tmp/y held", 2),
                                ("SIGSEGV in tool+0x11d0 | tool+0x11d0", 1), ("SIGSEGV through cli | judged by the entry", 1)):
                assert server.weight({"verdict": "passed", "live": True, "detail": f"REPRODUCES: {said} | through cli | 1 byte input | 3 of 3"}) == worth, said
            # A check the kit runs is the kit's program too: change it and that check's verdicts are stale. A check of the project's own is not touched.
            kit, mine = [{"name": "reproduces", "command": ["{python}", "{kit}/vr.py", "reproduces", "{project}"]}], [{"name": "reproduces", "command": ["true"]}]
            was, own, real = server.fingerprint("m", {}, kit, []), server.fingerprint("m", {}, mine, []), server.KIT
            try:
                server.KIT = Path(home) / "kit"
                server.KIT.mkdir()
                (server.KIT / "vr.py").write_text("# another program\n")
                server.KIT_HASHED.clear()
                assert server.fingerprint("m", {}, kit, []) != was and server.fingerprint("m", {}, mine, []) == own
            finally:
                server.KIT = real
                server.KIT_HASHED.clear()
            assert server.fingerprint("m", {}, kit, []) == was
            files = {u["id"]: u["state"] for u in view["files"]}
            assert files == {"lib/deep.c": "confirmed", "other.c": "claimed"}, files  # where a fault reproduced, and where only a round's word puts one
            digest = server.status("m", "http://h")
            for expected in ("ATTACK SURFACE (page: http://h/#/m/surface)", "- way in: cli: ./tool /in\n", "- way in: idle: ./idle /in (no fault reproduced through it)",
                             f'- [{over["id"]}] cli > main > f1 > f2 > f3 > f4 > f5 > f6 > f7 > f8 > heap-buffer-overflow in f8 (lib/deep.c:8; a write of 4 bytes; confirmed) > not taken to code execution',
                             f'- [{shell["id"]}] net > code execution through net (the target started /tmp/hades-win; confirmed) > remote code execution, 1 of 3 on the target as that machine runs it (against: address randomization on (root@vm))',
                             f'- [{judged["id"]}] net > path escape in resolve (judged by the entry; confirmed)\n', "Source files, by lines: 100% worked"):
                assert expected in digest, (expected, digest)
            assert "Declare the attack surface" not in digest
            # What a round can reach on this machine is read from the recipe the loop runs: as Hades's own account it is everything that account
            # has, the verdict key included; started through sudo as another account, what that account has. With no recipe named, nothing is said.
            assert server.reach("m") == "" and "Rounds run as" not in digest
            launch_file, server.LAUNCH_FILE = server.LAUNCH_FILE, Path(home) / "launchers.json"
            try:
                server.LAUNCH_FILE.write_text(json.dumps({"plain": {"command": ["agent", "-p"]}, "walled": {"command": ["sudo", "-n", "-u", "hades-agent", "--", "agent", "-p"]}}))
                server.set_project({"project": "m", "loop": {"recipe": "plain"}})
                assert "(recipe plain), the account Hades runs as, so a round can reach all that account can" in server.reach("m") and "the key a verdict is recorded with" in server.reach("m")
                assert server.reach("m") in server.status("m", "http://h")
                server.set_project({"project": "m", "loop": {"recipe": "walled"}})
                assert server.reach("m").startswith("Rounds run as hades-agent (recipe walled), not as ") and "the key a verdict is recorded with" not in server.reach("m"), server.reach("m")
                server.set_project({"project": "m", "loop": {}})
            finally:
                server.LAUNCH_FILE = launch_file
            # A confirmed fault queues one lead for the same mistake elsewhere, worth two rounds: once, however many verdicts follow, and not for
            # code execution with no report (it names no place) nor for a claim a check of the project's own reproduced (it printed none).
            again = [n for n in server.research("m") if n["bucket"] == "queued"]
            assert sorted((n["text"], n["budget"]) for n in again) == sorted([(f'The mistake behind [{judged["id"]}] (path escape in resolve), made again elsewhere in the target', 2),
                                                                             (f'The mistake behind [{over["id"]}] (heap-buffer-overflow in f8), made again elsewhere in the target', 2)]), again
            assert server.access("==7==The signal is caused by a READ memory access.\n==7==Hint: address points to the zero page.") == "a read at a bad address, which the sanitizer places in the zero page, where a null pointer points"
            assert server.access("lib/x.c:3:5: runtime error: signed integer overflow") == "" and server.access("    #1 0x1 in f WRITE of size 4") == ""
            # The report leads with what a program saw: the fault, its place and the way in are the check's words. The round's words come after, marked as the round's.
            text = server.report("m", over["id"])
            for expected in ("# Heap-buffer-overflow in f8 (lib/deep.c:8), through `./tool /in`\n", "What a program saw: the fault above, a write of 4 bytes, in 3 of 3 runs, through the entry `cli`. It was not taken to code execution: `executes` said no. "
                             "This is a fault reproduced through an entry the project's owner declared. Whether it is a vulnerability under the target's own threat model is for its maintainers to say.",
                             "## What the round said\n\nThe words of the round that claimed it. No check tested them beyond what is above.\n\nDeep overflow\n"):
                assert expected in text, (expected, text)
            text = server.report("m", shell["id"])
            for expected in ("# Code execution through `./serve /in`\n", "What a program saw: the input made the target start a program it was never meant to run (the target started /tmp/hades-win), in 2 of 3 runs, through the entry `net`. "
                             "It was taken to remote code execution, 1 of 3 runs on the target as that machine runs it, against this: address randomization on (root@vm).\n"):
                assert expected in text, (expected, text)
            assert "threat model" not in text and "# Judged" not in server.report("m", judged["id"]) and "# Path escape in resolve, judged by the entry `./serve /in`\n" in server.report("m", judged["id"])
            assert server.report("m", by["Replayed by a check of the project's own"]["id"]).startswith("# Replayed by a check of the project's own\n")  # nothing of the kit's to lead with: the claim's own words, as before
            # What can count is worked out from the target alone, before any round: here the build names no sanitizer, so no fault can.
            wc = view["counts"]
            assert wc["counts"] == [] and [c["what"] for c in wc["not"]][:3] == ["Memory faults", "Undefined behaviour", "Reads of uninitialized memory"] and "weak" in wc["execution"], wc
            assert "- can count: no fault: the build line names no sanitizer" in digest and "- cannot count: Memory faults; " in digest and "- code execution: the target starting /tmp/hades-win, which executes asks for on the sanitizer build" in digest, digest
            target = (m / "target.json").read_text()

            def counts(**spec):
                (m / "target.json").write_text(json.dumps({"image": "gcc:14", "source": "src", "entries": {"cli": "./tool /in"}, **spec}))
                got = server.what_counts("m")
                return [c["what"] for c in got["counts"]], [c["what"] for c in got["not"]], got
            yes, no, got = counts(build="make CFLAGS='-g -fsanitize=address,undefined -fno-sanitize-recover=undefined'", release="make", seconds=90)
            assert yes == ["Memory faults", "Undefined behaviour"] and no[0] == "Reads of uninitialized memory" and "Data races" in no and "90 s" in no[-2] + got["not"][-2]["why"], (yes, no)
            assert got["execution"] == {"program": "/tmp/hades-win", "on": "the build as it ships"} and got["limits"] == {"seconds": 90, "max_bytes": 1 << 20}, got
            yes, no, got = counts(build="cc -fsanitize=address,undefined -fno-sanitize=undefined x.c && cc -fsanitize=shift,bounds y.c")  # one turned off again; then only some of its checks
            assert yes == ["Memory faults", "Undefined behaviour"] and got["counts"][1]["why"] == "only these of its checks: shift, bounds", got["counts"]
            assert counts(build="RUSTFLAGS=-Zsanitizer=memory cargo build")[0] == ["Reads of uninitialized memory"]
            (m / "src" / "judge.sh").write_text('echo "path escape in resolve" > "$HADES_FAULT"\n')  # an entry script that judges the run itself, found by what it writes to
            yes, no, got = counts(build="make", entries={"net": "./judge.sh /in"}, harness=["judge.sh"])
            assert yes == ["What an entry reports itself"] and got["counts"][0]["from"] == "judge.sh" and "A wrong answer or a broken rule" not in no and "A fault in the harness" in no, (yes, no)
            yes, no, got = counts(build="make CFLAGS=-fsanitize=address", image="none", remote="root@vm")  # nothing reads a sanitizer's report from another machine
            assert yes == [] and got["not"][0] == {"what": "Memory faults", "why": "nothing reads a sanitizer's report from another machine"} and got["execution"]["on"] == "root@vm, as that machine runs the target", got
            yes, no, got = counts(build="make CFLAGS=-fsanitize=address", image="none", remote="root@vm", **{"as": "probe"}, program="/opt/h/win")
            assert yes == [] and no[0] == "Any fault short of code execution" and got["only"] == "code execution" and got["execution"] == {"program": "/opt/h/win", "on": "root@vm, as that machine runs the target", "remote": True}, got
            assert [t["name"] for t in got["types"] if t["here"]] == ["Code execution", "Remote code execution"], got["types"]  # with "as", on another machine: nothing else
            here = [t["name"] for t in counts(build="make CFLAGS=-fsanitize=address,undefined")[2]["types"] if t["here"]]
            assert here[0] == "Heap buffer overflow" and here[-2:] == ["Undefined behaviour", "Code execution"] and "Remote code execution" not in here and "Uninitialized read" not in here, here
            (m / "target.json").write_text("{}")
            assert server.what_counts("m") is None  # no target: nothing to say
            (m / "target.json").write_text(target)
            # The calls are read from what the sanitizer printed, whatever the language: a C++ frame names its function with its parameters.
            frame = lambda i, fn, file, line: f"    #{i} 0xaaa in {fn} /work/{file}:{line}\n"
            cpp = "==1==ERROR: AddressSanitizer: x\n" + frame(0, "Parser::read_at(int, char const*)", "cpp.cc", "6:12") \
                + frame(1, "Parser::run(std::__cxx11::basic_string<char, std::char_traits<char>, std::allocator<char> > const&, int)", "cpp.cc", 7) + frame(2, "main", "tool.c", 12) + "    #3 0xfff in _start (/work/cppt+0x156c)\n"
            assert server.calls(cpp, ["tool.c"]) == [{"fn": "main", "file": "tool.c", "line": 12, "harness": True}, {"fn": "Parser::run", "file": "cpp.cc", "line": 7}, {"fn": "Parser::read_at", "file": "cpp.cc", "line": 6}], server.calls(cpp, ["tool.c"])
            # Where calls are missing the path says so: the middle of a stack the check did not keep whole, or the rows the record cut off its start.
            deep = "WRITE of size 4\n" + frame(0, "f0", "a.c", 1) + frame(1, "f1", "a.c", 2) + "    ... (29 more calls here, not kept)\n" + frame(31, "f31", "a.c", 3) + frame(32, "main", "a.c", 4)
            assert [st.get("fn") or st for st in server.calls(deep)] == ["main", "f31", {"gap": 29}, "f1", "f0"], server.calls(deep)
            assert [st.get("fn") or st for st in server.calls(frame(8, "f8", "a.c", 1) + frame(9, "main", "a.c", 2))] == ["main", "f8", {"gap": 8}]
            assert server.calls("no report here") == []
            checks[0]["command"] = "true --strict"  # the check was reworded: its verdicts stop counting, and what they drew goes with them
            (m / "project.json").write_text(json.dumps({"goal": "g", "artifact": "an input", "checks": checks}))
            view = server.surface_view("m")
            assert view["paths"] == [] and len(view["unplaced"]) == 5 and view["unread"] == [] and {u["id"]: u["state"] for u in view["files"]} == {"lib/deep.c": "untouched", "other.c": "claimed"}, view
        finally:
            server.PROJECTS = kept


def check_second_look():
    """One round's "ruled out" closes a lead, unless the project asks for a second look: then the first leaves it queued for one
    more round, which is not shown the first one's reasons, and the second closes it."""
    sys.path.insert(0, str(ROOT))
    import server
    kept = server.PROJECTS
    with tempfile.TemporaryDirectory() as home:
        server.PROJECTS = Path(home)
        busy = server.working
        try:
            (Path(home) / "look2").mkdir()
            (Path(home) / "look2" / "project.json").write_text(json.dumps({"goal": "g"}))
            one, two, three, four = server.add_leads({"project": "look2", "leads": [{"text": "src/a.c: 900 lines", "score": 1}, {"text": "src/b.c: 800 lines", "score": 1},
                                                                                 {"text": "src/c.c: 700 lines", "score": 1}, {"text": "src/d.c: 600 lines", "score": 1}]})["added"]
            state = lambda i: next(n for n in server.research("look2") if n["id"] == i)

            def round_on(agent, lead, handoff, n=1):
                server.ingest({"project": "look2", "type": "activity", "agent": agent, "text": f"Round {n} started", "data": {"frame": lead}})
                server.ingest({"project": "look2", "type": "note", "agent": agent, "key": f"Round {n} {agent} {lead}", "data": {"frame": lead}, "body": handoff})
                server.ingest({"project": "look2", "type": "activity", "agent": agent, "text": f"Round {n} finished (exit 0)"})
            # Off, as a project starts: the first word closes it.
            assert server.second_look("look2") is False and "Second look" not in server.status("look2", "http://h")
            round_on("a", one, f"Handoff: read a.c\nRuled out:\n- [{one}] every index is checked\nNext: on")
            assert (state(one)["bucket"], state(one)["conditions"]) == ("ruled_out", "every index is checked") and not state(one).get("doubt")
            # On: the lead stays queued with a round more than its score, and the reason is kept on it but out of the next round's brief.
            for bad in ("yes", 1):
                try:
                    server.set_project({"project": "look2", "loop": {"second_look": bad}})
                    raise AssertionError("a second_look that is not true or false was kept")
                except ValueError as error:
                    assert "loop.second_look" in str(error)
            assert server.set_project({"project": "look2", "loop": {"second_look": True}})["loop"] == {"second_look": True} and server.second_look("look2") is True
            round_on("a", two, f"Handoff: read b.c and could not see a way in\nRuled out:\n- [{two}] the length is bounded at b.c:40\nNext: on", 2)
            got = state(two)
            assert (got["bucket"], got["status"], got["doubt"], got["attempts"], got["budget"], got["stalled"]) == ("queued", "open", "the length is bounded at b.c:40", 1, 2, False), got
            assert server.doubter(got) == "a" and [n["id"] for n in server.queue(server.research("look2"))] == [two, three, four], (server.doubter(got), [n["id"] for n in server.queue(server.research("look2"))])  # in its old place: the extra round does not move it up
            text, offered = server.plan("look2", "a")
            assert offered == two and "(round 2 of 2 on it)" in text and "the length is bounded" not in text and "could not see a way in" not in text and "YOUR CLOSING NOTE" not in text, text
            digest = server.status("look2", "http://h")
            assert "Second look: on." in digest and f"- [{two}] src/b.c: 800 lines (1 of 2 rounds spent; ruled out once by a, a second round decides)" in digest, digest
            # With another loop running, the second look is left for it: another session, and often another model.
            server.working = lambda project: {"a", "b"}
            assert server.plan("look2", "a")[1] == three and server.plan("look2", "b")[1] == two
            server.working = lambda project: {"a"}
            assert server.plan("look2", "a")[1] == two  # alone, it takes it itself: a fresh round is still a second session
            server.working = busy
            # The second round agrees: closed, with both reasons. Had it found something, the lead would be its claim.
            round_on("b", two, f"Handoff: fuzzed b.c\nRuled out:\n- [{two}] two million inputs under the sanitizers, no report\nNext: on", 3)
            got = state(two)
            assert got["bucket"] == "ruled_out" and got["conditions"] == "two million inputs under the sanitizers, no report | An earlier round (a) had ruled it out too: the length is bounded at b.c:40", got
            round_on("a", three, f"Handoff: read c.c\nRuled out:\n- [{three}] nothing reaches copy()\nNext: on", 4)
            round_on("b", three, f"Handoff: found it\nResults:\n- [{three}] a long name overflows copy() in c.c [check: c.json]\nNext: on", 5)
            got = state(three)
            assert (got["status"], got["text"], got["artifact"]) == ("supported", "a long name overflows copy() in c.c", "c.json"), got
            # The person's own word closes a lead at once, and a lead they reopen after two rounds ruled it out is closed by the next that does.
            server.ingest({"project": "look2", "type": "research", "id": four, "status": "contradicted", "source": "you"})
            assert state(four)["bucket"] == "ruled_out"
            server.ingest({"project": "look2", "type": "research", "id": two, "status": "open", "source": "you"})
            round_on("a", two, f"Handoff: again\nRuled out:\n- [{two}] still nothing\nNext: on", 6)
            assert state(two)["bucket"] == "ruled_out" and state(two)["conditions"].startswith("still nothing")
            # Turned off again, the next first word closes.
            server.set_project({"project": "look2", "loop": {}})
            extra = server.add_leads({"project": "look2", "leads": ["src/e.c: 500 lines"]})["added"][0]
            round_on("a", extra, f"Handoff: read e.c\nRuled out:\n- [{extra}] no input reaches it\nNext: on", 7)
            assert state(extra)["bucket"] == "ruled_out"
        finally:
            server.PROJECTS, server.working = kept, busy


if __name__ == "__main__":
    check_units()
    check_map()
    check_second_look()
    with tempfile.TemporaryDirectory(prefix="Hades research ") as workspace:
        check(workspace)
    print("Direction, priority, the brief and handoff record, decisions, checks, leads, old logs, launchers and model choice, and a restarted loop passed.")
