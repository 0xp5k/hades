#!/usr/bin/env python3
"""The engine's loop, for real, with a stand-in agent that reads its brief and calls hx as a model would, against the
real engine/api.py server: workers at most `workers` at a time, a worker that never calls done and one that exits
non-zero, a planner that dispatches nothing (ending a task, and not ending a continuous one), the goal proven, the
spend limit, a run past its time limit ended with its children, pause, crash recovery, and briefs that state facts.

  python3 tests/check_engine_run.py
"""
import json
import os
import re
import sys
import tempfile
import textwrap
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from engine import api, briefs, run, schedule  # noqa: E402
from engine.graph import Graph  # noqa: E402

run.SETTLE, run.POLL, run.GRACE, run.QUICK = 0.3, 0.1, 1.0, 0.0
run.FAIL_MIN, run.IDLE_MIN = 0.2, 0.5
BANNED = re.compile(r"\b(should|try to|make sure|remember|be careful|consider|always|ideally|important)\b", re.I)

AGENT = textwrap.dedent(r'''
    import json, os, re, shlex, subprocess, sys, time
    brief = sys.stdin.read()
    task = os.path.abspath(os.path.join(os.getcwd(), "..", ".."))
    sc = json.load(open(os.path.join(task, "scenario.json")))
    HX = [a.strip('"') for a in shlex.split(os.environ["HX"], posix=os.name != "nt")]

    def hx(*args):
        r = subprocess.run(HX + list(args), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        print("$ hx " + " ".join(args) + "\n" + r.stdout, flush=True)
        return r

    if brief.splitlines()[0].startswith("You are the planner"):
        marker = os.path.join(task, "planned")
        if sc.get("intents") and not os.path.exists(marker):
            open(marker, "w").close()
            for text in sc["intents"]:
                hx("intent", text, "--asset", "a.c")
        else:
            m = re.search(r"\[(\d+)\] confirmed", hx("overview").stdout)
            if sc.get("prove") and m:
                hx("prove", "--finding", m.group(1), "the stand-in saw it confirmed")
            hx("todo", "nothing new at %f" % time.time())
        sys.exit(0)

    if brief.startswith("You are the refuter"):
        if sc.get("refuter") != "silent":
            print("fact refused:", hx("fact", "a refuter writes no fact").returncode)
            hx("refute", "--verdict", "overstated", "the check names a.c:3 and the sentence names no line")
        sys.exit(0)

    intent = re.search(r"^INTENT\n\[\d+\] priority \d+: (.*)$", brief, re.M).group(1)
    with open(os.path.join(task, "spans.log"), "a") as f:
        f.write("start %f\n" % time.time())
    if "crash" in intent:
        print("boom")
        sys.exit(3)
    if "hang" in intent:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        open(os.path.join(task, "child.pid"), "a").write("%d\n" % child.pid)
        time.sleep(60)
    hx("fact", "the stand-in read " + intent, "--asset", "a.c")
    if "bug" in intent:
        open("artifact.json", "w").write('{"entry": "tool", "input_text": "BUG"}')
        hx("finding", "a fault in a.c", "--artifact", "artifact.json")
    if "sleep" in intent or sc.get("sleep"):
        time.sleep(0.8)
    with open(os.path.join(task, "spans.log"), "a") as f:
        f.write("end %f\n" % time.time())
    if "quiet" in intent:
        print("the quiet worker leaves without done")
        sys.exit(0)
    hx("done", "the stand-in is done with " + intent)
''')
CHECK = "import sys\ns = open(sys.argv[-1]).read()\nprint('REPRODUCES: heap-buffer-overflow in f | a.c:3' if 'BUG' in s else 'no fault')\nsys.exit(0 if 'BUG' in s else 1)\n"


def make(name, settings, scenario, paused=False):
    d = api.TASKS / name
    (d / "src").mkdir(parents=True)
    (d / "src" / "a.c").write_text("int main(void) { return 0; }\n")
    (d / "check.py").write_text(CHECK)
    checks = [{"name": "reproduces", "command": ["{python}", "{task}/check.py"], "timeout_min": 1}]
    task = {"goal": "Find a memory fault in the parser.", "rules": "exclude: tests/*\nNo network.",
            "about": "a stand-in target", "checks": checks,
            "settings": dict({"recipe": "x", "workers": 2, "planner_min": 5, "worker_min": 0, "spend": 0,
                              "hours": 0, "continuous": False}, **settings)}
    (d / "task.json").write_text(json.dumps(task))
    (d / "target.json").write_text(json.dumps({"entries": {"tool": "./tool /in"}, "build": "make", "image": "gcc:14"}))
    (d / "scenario.json").write_text(json.dumps(scenario))
    g = Graph(d / "graph.db")
    g.add_goal(task["goal"])
    g.set_scope(task["rules"])
    g.add_asset("entry", "tool")
    g.add_asset("file", "a.c", lines=60)
    g.add_hint("The person's hint: look at a.c first.")
    if paused:
        g.set_meta("paused", "1")
    return d, g


def engine(d, url, agent):
    e = run.Engine(str(d), url, [sys.executable, str(agent)])
    e.start()
    return e


def ended(e, within=25):
    limit = time.time() + within
    while time.time() < limit and not e.state.startswith("ended"):
        time.sleep(0.05)
    e.join(10)
    assert e.state.startswith("ended") and not e.is_alive(), e.state
    return e.state


def runs(g, role=None):
    return [r for r in g.snapshot()["runs"] if role is None or r["role"] == role]


def overlap(d):
    events = sorted((float(t), 1 if kind == "start" else -1)
                    for kind, t in (line.split() for line in (d / "spans.log").read_text().splitlines()))
    most = now = 0
    for _, step in events:
        now += step
        most = max(most, now)
    return most


def alive(pid):
    try:
        with open("/proc/%d/stat" % pid) as f:
            return f.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


def check(tmp, url, agent):
    # 1. Three intents, two workers: never more than two at a time, all done, then the planner finds nothing new.
    d, g = make("three", {"workers": 2}, {"intents": ["sleep one", "sleep two", "sleep three"]})
    e = engine(d, url, agent)
    assert ended(e) == "ended: the planner found no new direction", e.state
    assert [i["status"] for i in g.nodes("intent")] == ["done"] * 3, g.nodes("intent")
    assert overlap(d) == 2, overlap(d)
    assert [r["id"] for r in runs(g, "worker")] == ["w1", "w2", "w3"] and runs(g, "planner")[0]["id"] == "p1"
    assert all(r["ended"] for r in runs(g)) and len(g.nodes("fact")) == 3
    assert {r["slot"] for r in runs(g, "worker")} == {"w1", "w2"} and (d / "work" / "w1" / "a.c").is_file()
    assert any("p1 started" in a["text"] for a in g.activity()), g.activity()

    # 1b. The workers' schedule. The first rule that holds gives the workers; a rule past midnight belongs to the day it starts on.
    week = [{"days": ["mon", "tue", "wed", "thu", "fri"], "from": "09:00", "to": "18:00", "workers": 1},
            {"days": ["fri"], "from": "22:00", "to": "06:00", "workers": 6}, {"days": ["sat", "sun"], "workers": 0}]
    at = lambda day, hour, minute=0: time.mktime((2026, 12, 14 + day, hour, minute, 0, 0, 0, -1))  # 2026-12-14 is a Monday
    want = lambda *when: schedule.workers({"workers": 4, "schedule": week}, at(*when))[0]
    assert [want(0, 8, 59), want(0, 9), want(4, 17, 59), want(4, 18), want(4, 22), want(5, 5, 59), want(5, 6), want(6, 12), want(7, 0)] == [4, 1, 1, 4, 6, 6, 0, 0, 4]
    assert schedule.clean(week) == week and schedule.workers({"workers": 4})[0] == 4 and schedule.words(week[0]) == "mon to fri 09:00-18:00"
    for bad in ({}, [{"days": [], "workers": 1}], [{"days": ["mon"], "workers": -1}], [{"days": ["mon"], "workers": True}],
                [{"days": ["mon"], "workers": 1, "from": "9:00", "to": "10:00"}], [{"days": ["mon"], "workers": 1, "from": "09:00"}],
                [{"days": ["funday"], "workers": 1}], [{"days": ["mon"], "workers": 1, "more": 1}]):
        try:
            schedule.clean(bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    # A rule that holds now caps the workers under the setting.
    every = [d for d in schedule.DAYS]
    d, g = make("sched", {"workers": 2, "schedule": [{"days": every, "workers": 1}]}, {"intents": ["sleep one", "sleep two", "sleep three"]})
    e = engine(d, url, agent)
    assert ended(e) == "ended: the planner found no new direction", e.state
    assert overlap(d) == 1 and [i["status"] for i in g.nodes("intent")] == ["done"] * 3, overlap(d)
    assert any(a["text"].startswith("engine started: 1 workers") for a in g.activity()), g.activity()
    # At 0 no run starts, the planner's neither; when the rule is taken away the task runs, and the log says so.
    d, g = make("off", {"workers": 2, "schedule": [{"days": every, "workers": 0}]}, {"intents": ["sleep one"]})
    e = engine(d, url, agent)
    time.sleep(1.5)
    assert e.state == "running" and not runs(g), (e.state, runs(g))
    info = json.loads((d / "task.json").read_text())
    info["settings"]["schedule"] = []
    (d / "task.json").write_text(json.dumps(info))
    assert ended(e) == "ended: the planner found no new direction", e.state
    assert any(a["text"].startswith("workers at a time: 2, was 0 (the workers setting)") for a in g.activity()), g.activity()

    # The clock crossing a rule's end, through the engine: Monday is held at 0, and at Tuesday 00:00 the task runs.
    import types
    clock = [at(0, 23, 59)]
    real = schedule.time
    schedule.time = types.SimpleNamespace(localtime=lambda now=None: real.localtime(clock[0] if now is None else now))
    try:
        d, g = make("midnight", {"workers": 2, "schedule": [{"days": ["mon"], "workers": 0}]}, {"intents": ["sleep one"]})
        e = engine(d, url, agent)
        time.sleep(1.5)
        assert e.state == "running" and not runs(g), (e.state, runs(g))
        clock[0] = at(1, 0)
        assert ended(e) == "ended: the planner found no new direction", e.state
        assert any(a["text"].startswith("workers at a time: 2, was 0 (the workers setting)") for a in g.activity()), g.activity()
    finally:
        schedule.time = real
    # Scaled down while two workers run: both are left to finish, and after that one runs at a time.
    d, g = make("down", {"workers": 2}, {"intents": ["sleep %d" % i for i in range(4)]})
    e = engine(d, url, agent)
    limit = time.time() + 10
    while time.time() < limit and sum(1 for r in runs(g, "worker") if not r["ended"]) < 2:
        time.sleep(0.02)
    info = json.loads((d / "task.json").read_text())
    info["settings"]["schedule"] = [{"days": every, "workers": 1}]
    (d / "task.json").write_text(json.dumps(info))
    assert ended(e) == "ended: the planner found no new direction", e.state
    acts = [a["text"] for a in g.activity()]
    assert any(t.startswith("workers at a time: 1, was 2 (the schedule, mon to sun); 1 running over that are left to finish") for t in acts), acts
    assert [i["status"] for i in g.nodes("intent")] == ["done"] * 4 and all(r["code"] == 0 for r in runs(g, "worker")), runs(g)
    spans = sorted((float(t), 1 if kind == "start" else -1) for kind, t in (line.split() for line in (d / "spans.log").read_text().splitlines()))
    now, late = 0, []
    for _, step in spans[4:]:  # after the first two workers started and ended
        now += step
        late.append(now)
    assert max(late) <= 1, spans

    # 2. A worker that never calls done: done by the engine, its output kept. One that exits non-zero: queued once, then failed.
    d, g = make("nodone", {"workers": 2}, {"intents": ["quiet one", "crash one"]})
    e = engine(d, url, agent)
    assert ended(e) == "ended: the planner found no new direction", e.state
    quiet, crash = g.nodes("intent")
    assert quiet["status"] == "done" and "leaves without done" in quiet["result"], quiet
    assert crash["status"] == "failed" and crash["tries"] == 2 and "boom" in crash["result"], crash
    assert sorted(r["code"] for r in runs(g, "worker") if r["intent"] == crash["id"]) == [3, 3]
    assert any("did not call hx done" in a["text"] for a in g.activity())

    # 3. The goal proven ends the task. The briefs these runs had are kept for the last case.
    d, g = make("prove", {"workers": 1, "prove": True}, {"intents": ["bug in a.c"], "prove": True})
    e = engine(d, url, agent)
    assert ended(e) == "ended: the goal is proven", e.state
    f = g.nodes("finding")[0]
    assert f["status"] == "confirmed" and f["fault"] == "heap-buffer-overflow in f" and g.nodes("goal")[0]["status"] == "proven"
    proven = d

    # 3b. With refute on, a confirmed finding gets one refuter run, in a worker's place. Its word is kept beside the
    # checks' verdict, which stays; it writes nothing else; the task does not end before it has spoken.
    d, g = make("refute", {"workers": 2, "refute": True}, {"intents": ["bug in a.c", "sleep one"]})
    e = engine(d, url, agent)
    assert ended(e) == "ended: the planner found no new direction", e.state
    f = g.nodes("finding")[0]
    assert f["status"] == "confirmed" and f["refute"]["verdict"] == "overstated" and f["refute"]["by"] == "r1" and f["refute_tries"] == 1, f
    assert [r["id"] for r in runs(g, "refuter")] == ["r1"] and len(g.nodes("fact")) == 2 and overlap(d) <= 2
    assert "fact refused: 1" in (d / "runs" / "r1.log").read_text(), (d / "runs" / "r1.log").read_text()
    acts = [a["text"] for a in g.activity()]
    assert any(re.match(r"r1 started in w\d to refute finding \[%d\]" % f["id"], t) for t in acts), acts
    assert any(t.startswith("finding [%d]: the refuter says its sentence is overstated" % f["id"]) for t in acts), acts
    word = (d / "runs" / "r1.brief").read_text()
    for fact in ("You are the refuter of this task. Finding [%d]" % f["id"], "a fault in a.c", "REPRODUCES: heap-buffer-overflow in f | a.c:3",
                 "Check reproduces: passed", 'refute --verdict holds|overstated|wrong "WHY"', "The intent it came from", "bug in a.c"):
        assert fact in word, (fact, word)
    assert not BANNED.search(word), BANNED.search(word)
    assert "refuter r1 says the sentence is overstated" in briefs.overview(json.loads((d / "task.json").read_text()), g, "")
    # A refuter that says nothing is tried once more and then left: the finding stands as the checks left it.
    d, g = make("silent", {"workers": 1, "refute": True}, {"intents": ["bug in a.c"], "refuter": "silent"})
    e = engine(d, url, agent)
    assert ended(e) == "ended: the planner found no new direction", e.state
    f = g.nodes("finding")[0]
    assert f["status"] == "confirmed" and "refute" not in f and f["refute_tries"] == 2 and len(runs(g, "refuter")) == 2, f
    assert sum("ended without hx refute" in a["text"] for a in g.activity()) == 2
    # With refute off, no refuter runs.
    assert not runs(Graph(proven / "graph.db"), "refuter")

    # 3c. The loop of workers alone: the run limit goes to workers, no planner is started, and each run takes an open intent
    # whose brief holds what a planner is shown. An intent already queued is taken first, with the brief it always had.
    d, g = make("alone", {"workers": 2, "loop": "workers", "spend": 6, "prove": True}, {"sleep": True})
    left = g.add_intent("left by a planner", "p1", assets=["a.c"])
    e = engine(d, url, agent)
    assert ended(e) == "ended: the spend limit of 6 runs is spent", e.state
    assert len(runs(g, "worker")) == len(runs(g)) == 6 and overlap(d) == 2, (runs(g), overlap(d))
    opened = [i for i in g.nodes("intent") if i["by"] == "engine"]
    assert len(opened) == 5 and {i["text"] for i in opened} == {run.OPEN} and all(i["status"] == "done" for i in g.nodes("intent")), g.nodes("intent")
    assert g.assets(kind="file")[0]["work"] == 6, g.assets()  # an open intent counts as work on what its facts name
    alone, old = (d / "runs" / "w6.brief").read_text(), (d / "runs" / "w1.brief").read_text()
    for fact in ("You are a worker of this task.", "up to 2 workers run at a time", run.OPEN, "The person's hint: look at a.c first.", "STATE (a snapshot", "COVERAGE",
                 "UNTOUCHED IN SCOPE", "the stand-in read", "It has no planner: it runs until its runs or hours are spent.", "DEADLINE", ' finding "TEXT" --artifact PATH'):
        assert fact in alone, (fact, alone)
    assert not BANNED.search(alone) and "TODO" not in alone and "hx prove" not in alone, alone
    assert g.node(left)["text"] in old and "STATE (a snapshot" not in old and "No planner picked" not in old, old
    # With no limit it would never end, so nothing starts unless the task is continuous.
    d, g = make("endless", {"workers": 1, "loop": "workers"}, {})
    e = engine(d, url, agent)
    assert ended(e) == "ended: " + run.UNBOUNDED and not runs(g), (e.state, runs(g))
    d, g = make("asked", {"workers": 1, "loop": "workers", "continuous": True}, {})
    e = engine(d, url, agent)
    time.sleep(1.5)
    assert e.state == "running" and len(runs(g, "worker")) >= 2 and not runs(g, "planner"), (e.state, runs(g))
    e.stop()
    ended(e)

    # 4. A planner that dispatches nothing does not end a continuous task: its idle wake-ups wait, doubling.
    d, g = make("forever", {"continuous": True}, {})
    e = engine(d, url, agent)
    time.sleep(2.5)
    assert e.state == "running" and e.is_alive(), e.state
    n = len(runs(g, "planner"))
    assert 2 <= n <= 3, n  # at 0, then after 0.5 s, then after 1 s more, then 2 s more
    assert any("idle wake-up waits 1s" in a["text"] for a in g.activity()), [a["text"] for a in g.activity()]
    e.stop()
    assert ended(e) == "ended: stopped"

    # 5. The spend limit: three runs in all, then the task ends once the runs under way are over.
    d, g = make("spend", {"workers": 1, "spend": 3}, {"intents": ["sleep %d" % i for i in range(5)]})
    e = engine(d, url, agent)
    assert ended(e) == "ended: the spend limit of 3 runs is spent", e.state
    queued = sum(i["status"] == "queued" for i in g.nodes("intent"))
    assert len(runs(g)) == 3 and queued == 5 - len(runs(g, "worker")) and runs(g)[0]["id"] == "p1", (runs(g), queued)

    # 6. A run past its time limit is ended, and the children of its process group with it.
    d, g = make("hang", {"workers": 1, "worker_min": 0.02}, {"intents": ["hang here"]})
    e = engine(d, url, agent)
    assert ended(e) == "ended: the planner found no new direction", e.state
    pids = [int(p) for p in (d / "child.pid").read_text().split()]
    assert len(pids) == 2 and not any(alive(p) for p in pids), pids
    assert g.nodes("intent")[0]["status"] == "failed" and all(r["code"] != 0 for r in runs(g, "worker"))
    assert any("passed its time limit" in a["text"] for a in g.activity())

    # 7. Pause holds new runs; lifting it lets them start.
    d, g = make("pause", {}, {"intents": ["sleep a"]}, paused=True)
    e = engine(d, url, agent)
    time.sleep(1.0)
    assert e.state == "paused" and not runs(g), (e.state, runs(g))
    g.set_meta("paused", "0")
    assert ended(e) == "ended: the planner found no new direction" and len(runs(g, "worker")) == 1

    # 8. Crash recovery: a run never ended is ended, its intent queued again, a finding left checking rejected.
    d, g = make("crash", {}, {}, paused=True)
    i = g.add_intent("left running", "p1")
    g.start_run("p1", "planner", "planner", "t1")
    g.start_run("w4", "worker", "w1", "t2")
    g.claim_intent("w4")
    fid = g.add_finding("half checked", "w4", i, "/x", "/y", "h")
    e = engine(d, url, agent)
    time.sleep(0.5)
    assert all(r["ended"] for r in runs(g)) and g.node(i)["status"] == "queued" and g.node(i)["tries"] == 0, g.node(i)
    node = g.node(fid)
    assert node["status"] == "rejected" and "before the checks finished" in node["checks"][0]["detail"], node
    g.set_meta("paused", "0")
    time.sleep(1.0)
    assert "p2" in [r["id"] for r in runs(g)] and "w5" in [r["id"] for r in runs(g)], runs(g)  # numbers go on
    e.stop()
    ended(e)

    # 9. The briefs: facts only, and each fact a run needs.
    plan, work = (proven / "runs" / "p1.brief").read_text(), (proven / "runs" / "w1.brief").read_text()
    for brief in (plan, work):
        assert not BANNED.search(brief), BANNED.search(brief)
        for fact in ("Find a memory fault in the parser.", "exclude: tests/*\nNo network.", "TARGET", "./tool /in",
                     "PROOF", "reproduces", "LEFT", "This task has no limit on runs", "It is not continuous",
                     "DEADLINE", run.hx_command() + " overview", "WHERE", "input_text"):
            assert fact in brief, (fact, brief)
    assert plan.startswith("You are the planner") and "You alone create intents" in plan and "dispatches nothing is a normal one" in plan
    assert "The person's hint: look at a.c first." in plan and "COVERAGE" in plan and "files 0/1" in plan
    assert "It also ends when hx prove is accepted" in plan and run.hx_command() + ' intent "TEXT"' in plan
    assert str(proven / "work" / "planner") in plan and re.search(r"DEADLINE OF THIS RUN[^\n]*\n\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC\.", plan)
    assert work.startswith("You are a worker") and "INTENT\n[" in work and "bug in a.c" in work and "file:a.c" in work
    assert str(proven / "work" / "w1") in work and "None: this run has no time limit." in work
    assert run.hx_command() + ' finding "TEXT" --artifact PATH' in work and run.hx_command() + " traces TEXT" in work
    assert "%s %s/check.py ARTIFACT" % (sys.executable, proven) in work and " intent " not in work.split("COMMANDS")[1]
    return plan, work


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(**({"ignore_cleanup_errors": True} if sys.version_info >= (3, 10) else {})) as folder:  # Windows keeps an open graph.db
        tmp = Path(folder).resolve()
        api.TASKS = tmp / "tasks"
        agent = tmp / "agent.py"
        agent.write_text(AGENT)
        httpd = api.make_server(0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        started = time.time()
        plan, work = check(tmp, "http://127.0.0.1:%d" % httpd.server_address[1], agent)
        httpd.shutdown()
        if os.environ.get("SHOW_BRIEFS"):
            print(plan + "\n=====\n" + work)
        print("Engine run: workers capped, done and failed by the engine, idle ends and continuous, workers alone, proof, spend, "
              "time limit with children, pause, recovery, briefs of facts passed in %.0fs." % (time.time() - started))
