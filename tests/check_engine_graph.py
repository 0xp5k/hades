#!/usr/bin/env python3
"""The store and the agents' command: every Graph method and rule (edges named by the program, assets keyed and
resolved by name, intents deduped, a failed intent queued once more, the version bumped only where the plan says,
scope, coverage, no intent claimed twice by racing threads), and hx's requests against a stand-in server.

  python3 tests/check_engine_graph.py
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from engine.graph import Graph  # noqa: E402


def raises(fn, *args, text=""):
    try:
        fn(*args)
    except ValueError as e:
        assert text in str(e), (text, str(e))
        return
    raise AssertionError("no ValueError from %s%r" % (fn.__name__, args))


def check_graph(tmp):
    g = Graph(tmp / "graph.db")
    v = g.version
    assert v() == 0
    goal = g.add_goal("Find a memory fault.")
    assert g.add_goal("Find a heap fault.") == goal and g.node(goal)["text"] == "Find a heap fault." and v() == 0

    # Assets: keys, the existing id for a known key, a function's parent, names that resolve, scope.
    entry = g.add_asset("entry", "md2html")
    big = g.add_asset("file", "./src/md4c.c", lines=6000)
    g.add_asset("file", "md2html/render.c", lines=300)
    g.add_asset("file", "tests/t.c", lines=80)
    assert g.add_asset("file", "src/md4c.c") == big and g.add_asset("entry", "md2html") == entry
    fn = g.add_asset("function", "md_parse", file="md4c.c")
    made = g.add_asset("function", "helper", file="src/small.h")
    rows = {a["key"]: a for a in g.assets()}
    assert rows["function:src/md4c.c:md_parse"]["parent"] == big and rows["file:src/md4c.c"]["lines"] == 6000, rows
    assert "file:src/small.h" in rows and rows["function:src/small.h:helper"]["id"] == made
    raises(g.add_asset, "class", "x", text="kind")
    raises(g.add_asset, "function", "x", text="file")

    # Intents: parents default to the open goal, edges named, dedup by normalized text, unknown assets refused.
    i1 = g.add_intent("Read  the block parser.", "p1", assets=["md4c.c", "md_parse"], priority=2)
    i2 = g.add_intent("Fuzz the entry", "p1", assets=[str(entry)], priority=5)
    i3 = g.add_intent("Read the renderer", "p1", assets=["file:md2html/render.c"])
    raises(g.add_intent, "read the BLOCK parser", "p1", ["md_parse", "src/md4c.c"], text="duplicate of [%d]" % i1)  # the same words at the same assets
    raises(g.add_intent, "somewhere", "p1", ["nowhere.c"], text="unknown asset")
    g.add_asset("function", "dup", file="src/md4c.c")
    g.add_asset("function", "dup", file="small.h")
    raises(g.add_intent, "a name in two files", "p1", ["dup"], text="ambiguous")
    assert g.add_intent("no parents given", "p1", assets=["src/md4c.c:dup"])
    raises(g.add_intent, "from an intent", "p1", (), [i1], text="not a goal, a fact or a finding")
    assert g.node(g.nodes("intent", "queued")[-1]["id"])["parents"][0]["id"] == goal
    assert g.cancel_intent(g.nodes("intent", "queued")[-1]["id"]) and v() == 0
    n1 = g.node(i1)
    assert n1["parents"] == [{"id": goal, "kind": "goal", "edge": "spawns", "text": "Find a heap fault.", "status": "open"}], n1
    assert n1["priority"] == 2 and n1["tries"] == 0 and {a["id"] for a in n1["assets"]} == {big, fn}, n1
    assert g.add_intent("clamped", "p1", priority=9) and g.nodes("intent")[-1]["priority"] == 5
    g.cancel_intent(g.nodes("intent")[-1]["id"])
    assert not g.cancel_intent(i1 + 1000) and g.node(99999) is None

    # Claims: highest priority first, then oldest; the run notes its intent; a running one is never claimed again.
    g.start_run("w1", "worker", "w1", "tok1")
    g.start_run("w2", "worker", "w2", "tok2")
    c = g.claim_intent("w1")
    assert c["id"] == i2 and c["status"] == "running" and c["tries"] == 1 and g.run_by_token("tok1")["intent"] == i2
    raises(g.add_intent, "fuzz the entry.", "p1", [str(entry)], text="duplicate of [%d]" % i2)  # running counts too
    assert g.claim_intent("w2")["id"] == i3  # priority 3 before 2
    raises(g.finish_intent, i3, "maybe")

    # Facts and findings under an intent; a fact's intent edge is "yields", a finding's "proves".
    f1 = g.add_fact("md_parse copies the label unchecked", "w1", i2, assets=["md_parse"])
    assert v() == 0
    i4 = g.add_intent("Follow the label copy", "p2", parents=[f1])
    assert g.node(i4)["parents"][0]["edge"] == "derived_from" and g.node(f1)["children"][0]["id"] == i4
    k = g.add_finding("overflow in md_parse", "w1", i2, "/w/a.json", "/w", "abcd", assets=["md_parse"])
    assert v() == 0 and g.node(k)["status"] == "checking" and g.node(k)["artifact"] == "/w/a.json"
    assert [c["edge"] for c in g.node(i2)["children"]] == ["yields", "proves"]
    g.add_check(k, "reproduces", "passed", "REPRODUCES: heap-buffer-overflow", True)
    g.add_check(k, "executes", "failed", "no flag", False)
    raises(g.add_check, k, "x", "maybe", "", True)
    raises(g.prove_goal, [k], "not yet", "p2", text="no confirmed finding")
    g.settle_finding(k, "confirmed", fault="heap-buffer-overflow")
    assert v() == 0 and g.node(k)["fault"] == "heap-buffer-overflow" and [c["verdict"] for c in g.node(k)["checks"]] == ["passed", "failed"]
    raises(g.settle_finding, k, "maybe")

    # Finishing: a failure with tries < 2 goes back to the queue; the second failure stays failed.
    assert g.finish_intent(i3, "failed", "crashed") and g.node(i3)["status"] == "queued" and v() == 1
    assert g.claim_intent("w2")["id"] == i3 and g.node(i3)["tries"] == 2
    assert g.finish_intent(i3, "failed", "again") and g.node(i3)["status"] == "failed" and g.node(i3)["result"] == "again"
    assert not g.finish_intent(i3, "done") and v() == 2
    assert g.finish_intent(i2, "done", "found k") and g.node(i2)["status"] == "done" and v() == 3

    # Coverage: tested by a done intent, a fact or a finding; scope rules drop excluded files from it.
    cov = g.coverage()
    assert cov["entry"] == [1, 1] and cov["function"] == [1, 4] and cov["file"] == [0, 4], cov
    assert [a["key"] for a in g.assets(untested=True, kind="file")] == ["file:md2html/render.c", "file:src/md4c.c",
                                                                        "file:src/small.h", "file:tests/t.c"]
    assert g.assets(match="MD_PARSE")[0]["findings"] == [k] and g.assets(match="md_parse")[0]["tested"]
    g.set_scope("exclude: tests/*\nsomething else")
    assert g.coverage()["file"] == [0, 3] and g.coverage()["entry"] == [1, 1]
    g.set_scope("include: src/*")
    assert g.coverage()["file"] == [0, 2] and g.coverage()["function"] == [1, 4]
    assert g.add_asset("file", "lib/other.c") and g.coverage()["file"] == [0, 2]  # new assets follow the rules
    g.set_scope("")
    assert g.coverage()["file"] == [0, 5]

    # Hints bump; proving needs a confirmed finding; a proven goal is kept, and intents still hang from it.
    assert g.add_hint("look at tables") and v() == 4 and g.nodes("hint")[0]["by"] == "person"
    assert g.prove_goal([k], "k overflows the heap", "p2") and g.node(goal)["status"] == "proven"
    assert g.node(goal)["findings"] == [k] and not g.prove_goal([k], "again", "p2")
    i5 = g.add_intent("after the proof", "p3")
    assert g.node(i5)["parents"][0]["id"] == goal
    assert g.add_goal("a new goal") != goal

    # Runs, spend, tokens, meta, activity, snapshot.
    g.start_run("p1", "planner", "planner", "ptok")
    g.end_run("p1", 0)
    assert g.run_by_token("ptok") is None and g.run_by_token("tok2")["id"] == "w2"
    s = g.spent()
    assert s["planner"] == 1 and s["worker"] == 2 and s["seconds"] >= 0, s
    g.set_meta("paused", 1)
    assert g.get_meta("paused") == "1" and g.get_meta("nope", "d") == "d"
    ids = [g.log("line %d" % n, run="w1") for n in range(5)]
    assert [a["text"] for a in g.activity(after=ids[1], limit=2)] == ["line 2", "line 3"]
    snap = g.snapshot()
    assert set(snap) == {"nodes", "edges", "assets", "anchors", "checks", "runs", "version"} and snap["version"] == v()
    assert all("token" not in r for r in snap["runs"]) and len(snap["checks"]) == 2
    assert {e["kind"] for e in snap["edges"]} == {"spawns", "derived_from", "yields", "proves"}

    # Concurrency: eight threads claim forty intents; each is claimed once.
    for n in range(40):
        g.add_intent("race %d" % n, "p4")
    queued = len(g.nodes("intent", "queued"))
    got, lock = [], threading.Lock()

    def claimer(name):
        g.start_run(name, "worker", name, "t" + name)
        while True:
            c = g.claim_intent(name)
            if c is None:
                return
            with lock:
                got.append(c["id"])
    threads = [threading.Thread(target=claimer, args=("r%d" % n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(got) == len(set(got)) == queued == 43, len(got)  # the forty, i1, i4 and "after the proof"
    assert not g.nodes("intent", "queued")
    assert Graph(tmp / "graph.db").version() == v()  # reopened, the same store


class Stand(BaseHTTPRequestHandler):
    """Records each request and answers by path: /api/cancel refuses, everything else echoes."""
    seen = []

    def log_message(self, *a):
        pass

    def reply(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        Stand.seen.append(("GET", self.path, None, self.headers.get("X-Run")))
        self.reply(200, {"text": "got " + self.path})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Stand.seen.append(("POST", self.path, body, self.headers.get("X-Run")))
        if self.path == "/api/cancel":
            return self.reply(403, {"error": "planner only"})
        self.reply(200, {"text": "ok"} if self.path != "/api/done" else {"settled": True})


def check_hx(tmp):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Stand)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    env = dict(os.environ, HX_URL="http://127.0.0.1:%d/" % httpd.server_address[1], HX_RUN="tok")
    art = tmp / "a.json"
    art.write_text("{}")

    def hx(*args, stdin="", env=env):
        p = subprocess.run([sys.executable, str(ROOT / "engine" / "hx.py")] + list(args), input=stdin, env=env,
                           cwd=str(tmp), capture_output=True, text=True, timeout=30)
        return p.returncode, p.stdout, p.stderr, (Stand.seen.pop() if Stand.seen else None)

    code, out, _, req = hx("overview")
    assert code == 0 and out == "got /api/overview\n" and req == ("GET", "/api/overview", None, "tok"), (out, req)
    assert hx("assets", "--untested", "--match", "md 4")[3][1] == "/api/assets?untested=1&match=md+4"
    assert hx("assets")[3][1] == "/api/assets"
    assert hx("node", "7")[3][1] == "/api/node?id=7"
    assert hx("traces", "md_parse.*")[3][1] == "/api/traces?q=md_parse.%2A"
    assert hx("trace", "w3")[3][1] == "/api/trace?run=w3"
    posts = [
        (["asset", "function", "md_parse", "--file", "md4c.c"], "/api/asset", {"kind": "function", "name": "md_parse", "file": "md4c.c"}),
        (["intent", "read it", "--asset", "md4c.c", "--asset", "3", "--from", "4", "--priority", "5"], "/api/intent",
         {"text": "read it", "assets": ["md4c.c", "3"], "parents": [4], "priority": 5}),
        (["intent", "plain"], "/api/intent", {"text": "plain", "assets": [], "parents": [], "priority": 3}),
        (["todo", "a\nb"], "/api/todo", {"text": "a\nb"}),
        (["prove", "--finding", "9", "--finding", "10", "it overflows"], "/api/prove", {"findings": [9, 10], "text": "it overflows"}),
        (["fact", "seen", "--asset", "md_parse"], "/api/fact", {"text": "seen", "assets": ["md_parse"]}),
        (["finding", "overflow", "--artifact", "a.json"], "/api/finding",
         {"text": "overflow", "artifact": str(art.resolve()), "cwd": os.path.realpath(str(tmp)), "assets": []}),
        (["done", "nothing there", "--failed"], "/api/done", {"text": "nothing there", "failed": True}),
    ]
    for args, path, body in posts:
        code, out, err, req = hx(*args)
        same = lambda b: {k: os.path.normcase(v) if k in ("artifact", "cwd") else v for k, v in b.items()}  # Windows spells one folder two ways
        assert code == 0 and (req[0], req[1], same(req[2])) == ("POST", path, same(body)) and req[3] == "tok", (args, code, err, req, body)
    assert hx("todo", "-", stdin="from stdin\n")[3][2] == {"text": "from stdin\n"}
    assert hx("done", "ok")[1] == json.dumps({"settled": True}, indent=1) + "\n"

    # Refusals, bad arguments, a missing artifact, no environment, no server.
    code, out, err, req = hx("cancel", "4")
    assert code == 1 and err == "hx: planner only\n" and out == "" and req[2] == {"id": 4}, (code, err)
    assert hx("intent", "x", "--priority", "9")[0] == 2 and hx("node", "seven")[0] == 2 and hx("asset", "file", "x", "--file", "y")[0] == 2
    assert hx("prove", "why")[0] == 2 and hx()[0] == 2
    code, _, err, req = hx("finding", "x", "--artifact", "missing.json")
    assert code == 1 and "no file at" in err and req is None, err
    assert hx("overview", env=dict(env, HX_RUN=""))[:3] == (1, "", "hx: HX_URL and HX_RUN must be set\n")
    httpd.shutdown()
    httpd.server_close()
    code, _, err, _ = hx("overview")
    assert code == 1 and "cannot reach" in err, err


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(**({"ignore_cleanup_errors": True} if sys.version_info >= (3, 10) else {})) as folder:  # Windows keeps an open graph.db
        check_graph(Path(folder))
        check_hx(Path(folder))
    print("Engine graph: every Graph method and rule, 8 threads claiming 43 intents once each, and hx's 14 commands passed.")
