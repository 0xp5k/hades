"""python3 -m engine serve [--port N] | new ... | start TASK | stop TASK | status [TASK]

serve runs the server; the others are calls to a running one, at HADES_URL or http://127.0.0.1:$HADES_PORT (8765)."""
import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


def call(path, body=None):
    """The server's JSON reply; exits 1 with its reason on an error."""
    url = os.environ.get("HADES_URL") or "http://127.0.0.1:%s" % os.environ.get("HADES_PORT", "8765")
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url.rstrip("/") + path, data, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            reason = json.loads(e.read().decode())["error"]
        except (ValueError, KeyError, TypeError):
            reason = "%s %s" % (e.code, e.reason)
        sys.exit("engine: %s" % reason)
    except (urllib.error.URLError, OSError) as e:
        sys.exit("engine: cannot reach %s: %s" % (url, getattr(e, "reason", e)))


def parser():
    p = argparse.ArgumentParser(prog="python3 -m engine")
    sub = p.add_subparsers(dest="cmd", metavar="command")
    sub.required = True
    sub.add_parser("serve", help="run the server and the page").add_argument("--port", type=int)
    n = sub.add_parser("new", help="make a task from a source tree or a folder of programs")
    n.add_argument("--json", metavar="FILE", help="the whole /api/new body as JSON; the flags below override its keys")
    for key in ("task", "goal", "rules", "source", "build", "release", "image", "about", "upstream", "remote", "system",
                "reset", "as", "lab", "lab-reset", "program", "written", "secret", "privilege"):
        n.add_argument("--" + key)
    n.add_argument("--entry", action="append", default=[], metavar="NAME=COMMAND", help="an entry, the input at /in")
    n.add_argument("--harness", action="append", default=[], metavar="PATH")
    n.add_argument("--tool", action="append", default=[], metavar="TEXT", help="a tool the agents have that Hades cannot see")
    n.add_argument("--seconds", type=int)
    n.add_argument("--max-bytes", type=int)
    n.add_argument("--crashes", action="store_true", help="a tree with no source: the target dying of a fault signal is a fault")
    t = sub.add_parser("try", help="run an agent once on a one-line brief, to see that it answers (spends a little usage)")
    t.add_argument("agent")
    t.add_argument("--model", default="")
    sub.add_parser("start", help="start a task's engine").add_argument("task")
    sub.add_parser("stop", help="stop it, ending the runs under way").add_argument("task")
    sub.add_parser("status", help="the tasks and their state, or one task as its runs see it").add_argument("task", nargs="?")
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    if args.cmd == "serve":
        from .api import serve
        return serve(args.port)
    if args.cmd == "new":
        body = {}
        if args.json:
            with open(args.json, encoding="utf-8") as f:
                body = json.load(f)
        for key, value in vars(args).items():
            if key not in ("cmd", "json", "entry", "harness", "crashes", "tool") and value is not None:
                body[key] = int(value) if key == "privilege" and value.isdigit() else value
        body.update({"entries": dict(e.split("=", 1) for e in args.entry)} if args.entry else {})
        body.update({"harness": args.harness} if args.harness else {})
        body.update({"crashes": True} if args.crashes else {})
        body.update({"tools": args.tool} if args.tool else {})
        reply = call("/api/new", body)
        print("task %s made in %s: %d entries, %d files or programs, %d functions and imports.\nThe target is checked with:\n  %s"
              % (reply["task"], reply["folder"], reply["entries"], reply["files"], reply.get("functions", 0), reply["command"]))
    elif args.cmd == "try":
        from .api import Refused, try_agent
        try:
            r = try_agent(args.agent, args.model)
        except Refused as e:
            sys.exit(str(e.args[-1]))
        print("%s%s: %s in %s s (exit %s)\n%s" % (args.agent, " with " + args.model if args.model else "", "answered" if r["ok"] else "DID NOT ANSWER", r["seconds"], r["exit"], r["output"]))
        return 0 if r["ok"] else 1
    elif args.cmd in ("start", "stop"):
        print("%s: %s" % (args.task, call("/api/" + args.cmd, {"task": args.task})["state"]))
    elif args.task:
        print(call("/api/overview?task=" + urllib.parse.quote(args.task))["text"], end="")
    else:
        for t in call("/api/tasks"):
            cov = ", ".join("%s %d/%d" % ({"entry": "entries"}.get(k, k + "s"), v[0], v[1]) for k, v in t["coverage"].items())
            print("%-20s %-24s %s | %s | %d intents, %d findings, %d confirmed" % (t["id"], t["state"], t["goal"][:60], cov,
                  t["counts"]["intents"], t["counts"]["findings"], t["counts"]["confirmed"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
