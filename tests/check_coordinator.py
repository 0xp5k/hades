#!/usr/bin/env python3
"""A round as coordinator, end to end: a real server, the real loop, and a stand-in harness that hands work to
subagents through sub.py as a model would. Run: python tests/check_coordinator.py"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = os.name == "nt"

# The stand-in harness. As a coordinator (the brief says so) it does what the project's goal names; as a subagent it
# leaves what it was sent and when it ran in its own folder, and replies. Named "claude" it speaks stream-json.
HARNESS = r'''
import json, os, re, shlex, subprocess, sys, time
brief = sys.stdin.read()
stream = "--output-format" in sys.argv
def reply(text):
    print(json.dumps({"type": "result", "subtype": "success", "result": text}) if stream else text, flush=True)
if brief.startswith("You are a subagent"):
    folder = re.search(r"under (sub/round-\d+/s\d+)/", brief).group(1)
    os.makedirs(folder, exist_ok=True)
    open(folder + "/brief.txt", "w").write(brief)
    open(folder + "/began", "w").write(str(time.time()))
    task = brief.split("YOUR TASK", 1)[1]
    if stream:
        print(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "grep -n memcpy src/a.c"}}]}}), flush=True)
    nap = re.search(r"SLEEP (\d+)", task)
    time.sleep(int(nap.group(1)) if nap else 1.5)
    open(folder + "/ended", "w").write(str(time.time()))
    reply("looked at " + re.search(r"LOOK (\S+)", task).group(1) + ": nothing there")
    sys.exit(0)
if "YOU ARE THE COORDINATOR" not in brief:
    reply("Handoff: worked alone\nResults: none\nLeads: none\nNext: none")
    sys.exit(0)
reach = re.search(r"^  (.+) start TASK_FILE", brief, re.M).group(1)
def sub(*words):
    command = reach + " " + subprocess.list2cmdline(words) if os.name == "nt" else shlex.split(reach) + list(words)
    done = subprocess.run(command, capture_output=True, text=True)
    return (done.stdout + done.stderr).strip()
def all_replies():
    said = []
    for _ in range(200):
        said.append(sub("wait", "--seconds", "5"))
        if "Still running" not in said[-1]:
            return "\n".join(said)
mode = re.search(r"MODE=(\w+)", brief).group(1)
for name in "abc":
    open(f"task-{name}.md", "w").write(f"LOOK src/{name}.c for a copy with no length check" + (" SLEEP 60" if mode == "leftover" else ""))
if mode == "fanout":
    lead = re.search(r"ALSO QUEUED.*?\n- \[(\w+)\]", brief, re.S).group(1)
    told = [sub("start", "--lead", lead, "task-a.md"), sub("start", "task-b.md", "task-c.md"), all_replies(), sub("wait", "s1"), sub("start", "missing.md"), sub("wait", "s9")]
    reply("Handoff: sent three subagents\n" + "\n".join(told) + f"\nResults: none\nRuled out:\n- [{lead}] a subagent read it and I read it again: every copy is bounded\nLeads: none\nNext: none")
elif mode == "spend":
    told = [sub("start", "task-a.md", "task-b.md", "task-c.md"), all_replies()]
    reply("Handoff: sent three subagents\n" + "\n".join(told) + "\nResults: none\nLeads: none\nNext: none")
elif mode == "leftover":
    told = [sub("start", "task-a.md", "task-b.md"), sub("stop", "s2"), sub("wait", "--seconds", "0")]
    time.sleep(2)  # s1 is at work by now, and is left running
    reply("Handoff: left one running\n" + "\n".join(told) + "\nResults: none\nLeads: none\nNext: none")
'''


def check(directory):
    work = Path(directory)
    for name in ("server.py", "index.html", "AGENTS.md"):
        shutil.copy(ROOT / name, work)
    (work / "scripts").mkdir()
    for name in ("loop.py", "sub.py"):
        shutil.copy(ROOT / "scripts" / name, work / "scripts")
    (work / "bin").mkdir()
    (work / "bin" / "harness.py").write_text(HARNESS)
    recipes = {"plain": {"command": [sys.executable, str(work / "bin" / "harness.py")], "rounds": 1}}
    if not WINDOWS:  # a direct `claude -p` is run with stream-json, and its subagents are too
        claude = work / "bin" / "claude"
        claude.write_text(f"#!{sys.executable}\n" + HARNESS)
        claude.chmod(0o755)
        recipes["claude"] = {"command": [str(claude), "-p"], "rounds": 1}
    (work / "launchers.json").write_text(json.dumps(recipes))
    for project in ("fanout", "spend", "leftover", "alone", "stream"):
        (work / "projects" / project).mkdir(parents=True)
        (work / "projects" / project / "project.json").write_text(json.dumps({
            "target": "libparse 1.2, in ./src", "goal": f"Find a memory fault. MODE={'fanout' if project in ('alone', 'stream') else project}", "rules": "Stay local.", "checks": []}))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"

    def call(route, data=None):
        body = json.dumps(data).encode() if data is not None else None
        with urlopen(Request(base + route, body, {"Content-Type": "application/json"}), timeout=20) as response:
            raw = response.read()
            return json.loads(raw) if response.headers.get_content_type() == "application/json" else raw.decode()

    def refused(route, data):
        try:
            call(route, data)
        except HTTPError as error:
            assert error.code == 400, (route, data, error.code)
            return json.loads(error.read())["error"]
        raise AssertionError(f"{route} accepted {data}")

    def ran(project, **settings):
        """Launch one round and return (the project's events, the round's note) once its loop has stopped."""
        out = call("/api/launch", {"project": project, "recipe": "plain", "rounds": 1, **settings})
        for _ in range(600):
            events = call(f"/api/events?project={project}")
            events = events["events"] if isinstance(events, dict) else events
            if any((e.get("text") or "").startswith("Loop stopped") for e in events):
                return out, events, next((e["body"] for e in events if e["type"] == "note"), "")
            time.sleep(0.2)
        raise AssertionError(f"the loop on {project} did not stop: {[e.get('text') for e in events]}")

    server = subprocess.Popen([sys.executable, "server.py"], cwd=work, env={**os.environ, "PROJECT_VIEW_PORT": str(port), "HADES_WORK": str(work / "work")})
    try:
        for _ in range(100):
            try:
                call("/api/projects")
                break
            except OSError:
                time.sleep(0.1)
        texts = lambda events: [e.get("text") or "" for e in events if e["type"] == "activity"]

        # 1. Three tasks, two at a time. Each subagent is a fresh run of the harness in the coordinator's folder; its reply goes
        #    back to the coordinator, and only the coordinator's handoff is recorded.
        call("/api/leads", {"project": "fanout", "leads": ["src/a.c: 400 lines", "src/b.c: 300 lines"]})
        out, events, note = ran("fanout", subagents=2)
        assert out["settings"]["subagents"] == 2 and out["started"] == ["plain-1"], out
        said = texts(events)
        assert [t for t in said if t.startswith("Subagent") and "started" in t] == [f"Subagent s{i} started (round 1)" for i in (1, 2, 3)], said
        assert sum(1 for t in said if re.match(r"Subagent s\d finished \(exit 0\)", t)) == 3, said
        for name in "abc":
            assert f"looked at src/{name}.c: nothing there" in note, note
        assert "s1 started on task-a.md" in note and "s3 started on task-c.md" in note and "None is running" in note, note
        assert note.count("== s1 finished") == 2, note  # handed over once, and again when asked for by name
        assert "missing.md could not be read" in note and "no subagent named s9" in note, note
        folder = work / "work" / "fanout" / "plain-1" / "sub" / "round-1"
        spans = [(float((folder / f"s{i}" / "began").read_text()), float((folder / f"s{i}" / "ended").read_text())) for i in (1, 2, 3)]
        at_once = lambda t: sum(1 for began, ended in spans if began <= t < ended)
        assert max(at_once(began) for began, _ in spans) == 2, spans  # side by side, and never more than the setting
        sent = (folder / "s1" / "brief.txt").read_text()
        assert sent.startswith("You are a subagent") and "TARGET: libparse 1.2, in ./src" in sent and "GOAL: Find a memory fault." in sent and "RULES: Stay local." in sent, sent
        assert "LOOK src/a.c" in sent and "COORDINATOR." not in sent and "hades-sub-" not in sent and "127.0.0.1" not in sent, sent  # a subagent cannot start its own
        assert "Handoff:" not in sent
        # The lead the coordinator named when it started s1 has a round counted against it, and its Ruled out line closed it.
        named = next(e for e in events if e.get("text") == "Subagent s1 started (round 1)")["data"]
        other = next(e for e in events if e.get("text") == "Subagent s2 started (round 1)")["data"]
        assert named.get("frame") and "frame" not in other and named["task"].startswith("LOOK src/a.c"), (named, other)
        assert f"YOUR TASK (lead [{named['frame']}])" in sent, sent
        threads = {n["id"]: n for n in call("/api/research?project=fanout")}
        assert threads[named["frame"]]["bucket"] == "ruled_out" and threads[named["frame"]]["attempts"] == 1, threads[named["frame"]]
        project = next(p for p in call("/api/projects") if p["id"] == "fanout")
        assert project["spent"]["research"] == 1 and project["spent"]["subagents"] == 3, project["spent"]
        assert "Spent: 1 research round, 3 by subagents" in call("/api/status?project=fanout")
        done = next(e for e in events if (e.get("text") or "").startswith("Round 1 finished"))["data"]["stats"]
        assert done["subagents"] == 3, done

        # 2. A subagent is a model round: the launch's spend limit counts it, and none starts past the limit.
        out, events, note = ran("spend", subagents=1, spend=2)
        said = texts(events)
        assert [t for t in said if t.startswith("Subagent") and "started" in t] == ["Subagent s1 started (round 1)"], said
        assert "looked at src/a.c" in note and "not started: the launch's spend limit leaves no model round for it" in note, note  # refused when asked, not after it was told "started"

        # 3. A subagent the coordinator stops ends. One still running when the coordinator's reply ends is given a little time
        #    (in the first real runs a quarter of a coordinator's model rounds went to subagents ended unheard): its reply is
        #    kept in its folder for the next round, and is in no record.
        out, events, note = ran("leftover", subagents=2)
        said = texts(events)
        assert "Subagent s1 finished (exit 0)" in said and "Stopped: s2" in note and "Still running: s1" in note, (said, note)
        assert "Subagent s1 stopped: the round ended" not in said, said
        kept = list((work / "work" / "leftover").glob("*/sub/round-1/s1/REPLY.md"))
        assert len(kept) == 1 and kept[0].read_text().strip(), kept
        assert not list((work / "work" / "leftover").glob("*/sub/round-1/s2/REPLY.md"))  # stopped by the coordinator: it said nothing

        # 4. The way Hades ran before: loops side by side, each round working alone. Nothing about subagents reaches them.
        out, events, note = ran("alone", subagents=0, workers=2)
        assert out["started"] == ["plain-1", "plain-2"] and out["settings"]["subagents"] == 0, out
        assert "worked alone" in note and not any(t.startswith("Subagent") for t in texts(events))
        call("/api/stop", {"project": "alone"})
        assert "one coordinator" in refused("/api/launch", {"project": "alone", "recipe": "plain", "workers": 2, "subagents": 2})
        assert "loop.subagents" in refused("/api/project", {"project": "alone", "loop": {"subagents": 9}})
        call("/api/project", {"project": "alone", "loop": {"recipe": "plain", "workers": 2}})  # saved before there were coordinators: it runs as it did
        out = call("/api/launch", {"project": "alone"})
        assert out["started"] == ["plain-1", "plain-2"] and out["settings"]["subagents"] == 0, out
        call("/api/stop", {"project": "alone"})

        # 5. A direct `claude -p`: its subagents run with stream-json too, and each tool call is one line under the subagent's name.
        if not WINDOWS:
            call("/api/leads", {"project": "stream", "leads": ["src/a.c: 400 lines", "src/b.c: 300 lines"]})
            out, events, note = ran("stream", recipe="claude", subagents=3)
            assert "looked at src/c.c: nothing there" in note and note.lstrip().startswith("Handoff: sent three subagents"), note
            log = (work / "work" / ".hades" / "loops" / "stream" / "claude-1" / "loop.log").read_text()
            assert "[s2] > Bash  grep -n memcpy src/a.c" in log and "each round is a coordinator with up to 3 subagents at a time" in log, log
            assert '"type": "result"' not in log
    finally:
        for project in ("fanout", "spend", "leftover", "alone", "stream"):
            try:
                call("/api/stop", {"project": project})
            except OSError:
                pass
        server.terminate()
        server.wait(timeout=10)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="Hades coordinator ") as workspace:
        check(workspace)
    print("A coordinator's subagents, their spend, their end with the round, and loops side by side without them passed.")
