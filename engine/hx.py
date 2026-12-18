#!/usr/bin/env python3
"""hx: the agents' command. Standalone, standard library only.

Reads HX_URL (the server, e.g. http://127.0.0.1:8765) and HX_RUN (this run's token) from the environment and sends
every request with the header `X-Run: <token>`. GET requests carry their arguments in the query string; POST
requests carry a JSON object (Content-Type: application/json).

  hx overview                          GET  /api/overview
  hx assets [--untouched] [--match S]   GET  /api/assets?untested=1&match=S   (each only when given)
  hx node N                            GET  /api/node?id=N
  hx traces TEXT                       GET  /api/traces?q=TEXT    (a plain search, any case)
  hx trace RUN                         GET  /api/trace?run=RUN
  hx asset function NAME --file F      POST /api/asset    {"kind": "function", "name": NAME, "file": F}
  hx intent TEXT [--asset A]... [--from N]... [--priority P]
                                       POST /api/intent   {"text": TEXT, "assets": [A, ...], "parents": [N, ...], "priority": P}
                                                          (assets and parents default to [], priority to 3)
  hx cancel N                          POST /api/cancel   {"id": N}
  hx todo TEXT | hx todo -             POST /api/todo     {"text": TEXT}   ("-" reads TEXT from standard input)
  hx prove --finding N [--finding N]... WHY
                                       POST /api/prove    {"findings": [N, ...], "text": WHY}
  hx fact TEXT [--asset A]...          POST /api/fact     {"text": TEXT, "assets": [A, ...]}
  hx finding TEXT --artifact PATH [--asset A]... [--further N]      (N: a confirmed finding this one takes further)
                                       POST /api/finding  {"text": TEXT, "artifact": "<absolute path>", "cwd": "<cwd>",
                                                           "assets": [A, ...]}   (no time limit: the checks run in it)
  hx done SUMMARY [--failed]           POST /api/done     {"text": SUMMARY, "failed": true|false}

N is sent as a JSON integer; A is sent as typed (an asset id or name, resolved by the server).

Replies are JSON. A 2xx reply {"text": "..."} prints the text to standard output and exits 0 (a reply without
"text" is printed as JSON). A 4xx or 5xx reply {"error": "..."} prints the reason to standard error and exits 1.
A server that cannot be reached, or a missing HX_URL or HX_RUN, also exits 1.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


def parser():
    """The command line."""
    p = argparse.ArgumentParser(prog="hx", description="The task's graph, from a run.")
    sub = p.add_subparsers(dest="cmd", metavar="command")
    sub.required = True
    sub.add_parser("overview")
    a = sub.add_parser("assets")
    a.add_argument("--untouched", "--untested", dest="untested", action="store_true")
    a.add_argument("--match")
    sub.add_parser("node").add_argument("id", type=node_id)
    sub.add_parser("traces").add_argument("text")
    sub.add_parser("trace").add_argument("run")
    a = sub.add_parser("asset")
    a.add_argument("kind", choices=["function"])
    a.add_argument("name")
    a.add_argument("--file", required=True)
    a = sub.add_parser("intent")
    a.add_argument("text")
    a.add_argument("--asset", action="append", default=[])
    a.add_argument("--from", dest="parents", type=int, action="append", default=[])
    a.add_argument("--priority", type=int, choices=range(1, 6), default=3)
    sub.add_parser("cancel").add_argument("id", type=node_id)
    sub.add_parser("todo").add_argument("text", help='the todo list, or "-" to read it from standard input')
    a = sub.add_parser("prove")
    a.add_argument("--finding", dest="findings", type=node_id, action="append", required=True)
    a.add_argument("text")
    a = sub.add_parser("fact")
    a.add_argument("text")
    a.add_argument("--asset", action="append", default=[])
    a = sub.add_parser("finding")
    a.add_argument("text")
    a.add_argument("--artifact", required=True)
    a.add_argument("--asset", action="append", default=[])
    a.add_argument("--further", type=node_id)
    a = sub.add_parser("refute")
    a.add_argument("--verdict", required=True, choices=["holds", "overstated", "wrong"])
    a.add_argument("text")
    a = sub.add_parser("done")
    a.add_argument("text")
    a.add_argument("--failed", action="store_true")
    return p


def node_id(text):
    """A node's number as an agent may write it: 12, [12], #12 or k12."""
    return int(text.strip().lstrip("[#k").rstrip("]"))


def request(args):
    """(method, path, query or body, timeout) for parsed arguments."""
    c = args.cmd
    if c == "overview":
        return "GET", "/api/overview", {}, 120
    if c == "assets":
        q = {"untested": "1"} if args.untested else {}
        return "GET", "/api/assets", dict(q, **({"match": args.match} if args.match else {})), 120
    if c == "node":
        return "GET", "/api/node", {"id": args.id}, 120
    if c == "traces":
        return "GET", "/api/traces", {"q": args.text}, 120
    if c == "trace":
        return "GET", "/api/trace", {"run": args.run}, 120
    if c == "asset":
        return "POST", "/api/asset", {"kind": args.kind, "name": args.name, "file": args.file}, 120
    if c == "intent":
        return "POST", "/api/intent", {"text": args.text, "assets": args.asset, "parents": args.parents,
                                       "priority": args.priority}, 120
    if c == "cancel":
        return "POST", "/api/cancel", {"id": args.id}, 120
    if c == "todo":
        return "POST", "/api/todo", {"text": sys.stdin.read() if args.text == "-" else args.text}, 120
    if c == "prove":
        return "POST", "/api/prove", {"findings": args.findings, "text": args.text}, 120
    if c == "fact":
        return "POST", "/api/fact", {"text": args.text, "assets": args.asset}, 120
    if c == "finding":
        path = os.path.abspath(args.artifact)
        if not os.path.isfile(path):
            raise ValueError("no file at %s" % path)
        return "POST", "/api/finding", {"text": args.text, "artifact": path, "cwd": os.getcwd(),
                                        "assets": args.asset, **({"further": args.further} if args.further is not None else {})}, None
    if c == "refute":
        return "POST", "/api/refute", {"text": args.text, "verdict": args.verdict}, 120
    return "POST", "/api/done", {"text": args.text, "failed": args.failed}, 120


def fail(reason):
    """Print a reason to standard error; the exit code."""
    print("hx: %s" % reason, file=sys.stderr)
    return 1


def main(argv=None):
    """Run one hx command; the exit code."""
    args = parser().parse_args(argv)
    url, token = os.environ.get("HX_URL", "").rstrip("/"), os.environ.get("HX_RUN", "")
    if not url or not token:
        return fail("HX_URL and HX_RUN must be set")
    try:
        method, path, payload, timeout = request(args)
    except ValueError as e:
        return fail(e)
    headers = {"X-Run": token}
    if method == "GET":
        req = urllib.request.Request(url + path + ("?" + urllib.parse.urlencode(payload) if payload else ""), headers=headers)
    else:
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url + path, json.dumps(payload).encode(), headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return fail(json.loads(raw)["error"])
        except (ValueError, KeyError, TypeError):
            return fail("%s %s" % (e.code, raw.strip() or e.reason))
    except (urllib.error.URLError, OSError) as e:
        return fail("cannot reach %s: %s" % (url, getattr(e, "reason", e)))
    try:
        reply = json.loads(raw)
    except ValueError:
        reply = {"text": raw}
    text = reply["text"] if isinstance(reply, dict) and "text" in reply else json.dumps(reply, indent=1)
    sys.stdout.write(text if text.endswith("\n") else text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
