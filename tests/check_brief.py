#!/usr/bin/env python3
"""What a round is told, held to what it cannot find out for itself, and a loop that keeps going.

The brief states facts: the target, the ways in, what a result has to pass, what is left to spend, when the round ends,
where it works and what it has to leave. It gives no advice on how to work. This test keeps both true: the words Hades
itself adds stay under a fixed count, and none of them is advice. It then runs the real loop with a stand-in agent:
a continuous loop goes on after a round that found nothing, one that is not continuous stops there, and a round that
ends at once with no handoff is counted as failed.

  python3 tests/check_brief.py
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import server  # noqa: E402

MOST = 650  # words of Hades's own in a coordinator's brief, the longest there is: 574 when this was written
# Advice on how to work. A brief that needs one of these is telling the model how to do its job.
ADVICE = re.compile(r"\b(should|try to|make sure|remember|be careful|be sure|it is important|importantly|ideally|consider|"
                    r"think (?:hard|step|carefully)|you must|always|prefer|focus on|don't forget|do not forget|best practice|tip:)\b", re.I)

# The stand-in agent: by the goal's MODE it finds nothing and leaves a handoff, or prints one line and ends, as a harness out of usage does.
HARNESS = r'''
import sys
brief = sys.stdin.read()
open("brief-%d.txt" % (len(__import__("glob").glob("brief-*.txt")) + 1), "w", encoding="utf-8").write(brief)
print("You have reached your usage limit." if "MODE=limit" in brief else "Handoff: read the parser\nResults: none\nLeads: none\nNext: none")
'''


def check(tmp):
    server.PROJECTS, server.WORK = tmp / "projects", tmp / "work"
    server.LAUNCH_FILE = tmp / "launchers.json"
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    server.PORT = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.PORT}"
    os.environ["PROJECT_VIEW_URL"], os.environ["HADES_WORK"] = url, str(server.WORK)
    import loop  # noqa: E402  (it reads the server's address when it is imported)

    def call(path, body=None):
        request = urllib.request.Request(url + path, json.dumps(body).encode() if body is not None else None, {"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=15) as r:
            raw = r.read().decode()
        try:
            return json.loads(raw)
        except ValueError:
            return raw

    # 1. The words Hades adds. The person's are marked and taken out; what is left is the framework's.
    goal, rules, direction, about = "GOALWORDS " * 5, "RULESWORDS " * 5, "DIRECTIONWORDS " * 5, "ABOUTWORDS"
    call("/api/new", {"project": "p", "goal": goal})
    cfg = server.config("p")
    cfg.update({"rules": rules, "direction": direction, "target": about, "artifact": "ARTIFACTWORDS",
                "checks": [{"name": "reproduces", "command": ["CHECKWORDS"]}, {"name": "distinct", "command": ["CHECKWORDS"]},
                           {"name": "executes", "command": ["CHECKWORDS"], "required": False},
                           {"name": "not reported", "refute": "REFUTEWORDS " * 40, "required": False}]})
    server.save_config("p", cfg)
    given = call("/api/brief?project=p&agent=w-1&as=json")
    assert "REFUTEWORDS" not in given["brief"] and "REFUTEWORDS" not in given["context"], "an extra check's own brief is quoted to the round"
    assert "not reported: (an extra check: a result counts without it) a separate round" in given["brief"], given["brief"]
    whole = loop.framed(given["brief"], "/w", 30, False, loop.coordinating("python3 sub.py http://127.0.0.1:1", 4, 9, 30), loop.budget(1, 10, 2.0, 9))
    own = [w for w in whole.split() if not re.search(r"[A-Z]{5,}WORDS", w)]
    assert len(own) <= MOST, f"the brief's own words grew to {len(own)} (the most is {MOST}): state the fact a round cannot find out, and cut what it can"
    said = ADVICE.findall(whole)
    assert not said, f"the brief gives advice ({said}): it states facts, and how to work is the round's"
    for fact in ("TARGET:", "GOAL:", "RULES:", "A RESULT COUNTS ONLY WHEN IT PASSES", "You are working in /w", "The round is stopped at 30 minutes",
                 "This is round 1 of 10.", "After this round the launch may start 9 more model rounds.", "Handoff:", "Results:"):
        assert fact in whole, fact
    sub = loop.sub_brief("s1", 1, "LOOK", given["context"], "/w", 10)
    assert not ADVICE.findall(sub), ADVICE.findall(sub)

    # 2. What is left to spend, as every round is told it.
    assert loop.budget(3, 10) == "This is round 3 of 10.\n"
    assert loop.budget(10, 10, room=0) == "This is the loop's last round, 10 of 10. This round uses the last model round the launch may start.\n"
    assert loop.budget(7, 0) == loop.budget(7, 4, continuous=True) == "This is round 7 of a loop that goes on until it is stopped.\n"
    assert re.fullmatch(r"This is round 1 of 4\. The loop starts no round after \d{4}-\d\d-\d\d \d\d:\d\d UTC\. After this round the launch may start 1 more model round\.\n", loop.budget(1, 4, 1.5, 1))
    alone = loop.framed("B\n", "/w", 0, left=loop.budget(2, 5, room=3))
    assert "This is round 2 of 5. After this round the launch may start 3 more model rounds.\n\n\nEnd your final reply" in alone, alone

    # 3. The setting, and what a launch makes of it.
    assert call("/api/project", {"project": "p", "loop": {"continuous": True, "rounds": 3}})["loop"] == {"continuous": True, "rounds": 3}
    try:
        call("/api/project", {"project": "p", "loop": {"continuous": "yes"}})
        raise AssertionError("continuous took a word")
    except urllib.error.HTTPError as error:
        assert error.code == 400 and "loop.continuous must be true or false" in json.loads(error.read())["error"]

    # 4. The real loop. A round that found nothing and left no leads ends a loop, unless it is continuous.
    harness = tmp / "agent.py"
    harness.write_text(HARNESS, encoding="utf-8")

    def run(project, mode, *options):
        call("/api/new", {"project": project, "goal": f"MODE={mode}"})
        folder = tmp / "run" / project
        folder.mkdir(parents=True)
        done = subprocess.run([sys.executable, str(ROOT / "scripts" / "loop.py"), project, "--agent", "w-1", "--pause", "0.05", *options, "--", sys.executable, str(harness)],
                              cwd=folder, capture_output=True, text=True, timeout=120, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        texts = [e.get("text") or "" for e in server.load(project) if e.get("type") == "activity"]
        return done, texts, folder

    done, texts, folder = run("once", "nothing", "--max-iterations", "5")
    assert done.returncode == 0 and sum(t.endswith("started") for t in texts) == 1 and "found nothing new and left no leads" in texts[-1], (texts, done.stdout, done.stderr)
    assert "This is round 1 of 5." in (folder / "brief-1.txt").read_text(encoding="utf-8")

    done, texts, folder = run("forever", "nothing", "--continuous", "--max-hours", "0.0006")  # about two seconds, then the loop's own deadline ends it
    rounds = sum(t.endswith("started") for t in texts)
    assert done.returncode == 0 and rounds >= 3 and "found nothing new" not in " ".join(texts) and "reached 0.0006 hours" in texts[-1], (texts, done.stdout, done.stderr)
    told = (folder / "brief-2.txt").read_text(encoding="utf-8")
    assert "This is round 2 of a loop that goes on until it is stopped. The loop starts no round after " in told, told
    assert "YOUR CLOSING NOTE FROM YOUR LAST ROUND" in told and "read the parser" in told  # each round starts from what the last one left

    # 5. A harness that prints one line and ends with exit 0 (out of usage, logged out) did not run a round: the loop waits before the next.
    done, texts, folder = run("limit", "limit", "--max-iterations", "2")
    bad = [t for t in texts if "ended badly (no handoff, and over in" in t]
    assert len(bad) == 2 and "waiting 0.1 s" in bad[0] and "waiting 0.2 s" in bad[1] and not any("finished (exit 0)" in t for t in texts), texts
    assert loop.BACKOFF == 3600

    httpd.shutdown()
    print("The brief's own words and no advice, the budget every round is told, and a continuous loop passed.")


if __name__ == "__main__":
    import urllib.error
    with tempfile.TemporaryDirectory(prefix="hades-brief-") as directory:
        check(Path(directory))
