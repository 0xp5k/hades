#!/usr/bin/env python3
"""Does Hades find a fault that is known to be there? Set a target at the commit before a published fix, let the
loops run, then score what they confirmed against the fix.

  python3 bench/bench.py setup  c01 [--recipe bridge] [--rounds 6] [--workers 1] [--subagents N] [--spend 0] [--timeout-min 60]
  python3 bench/bench.py start  c01
  python3 bench/bench.py score  c01 --label swarm-mythos-5.2
  python3 bench/bench.py report

A case (bench/cases.json) names a repository, the commit before the fix ("vulnerable"), the commit that holds it
("fixed"), and how the target is built and entered. Its "truth" block is never sent to Hades: the project gets a
neutral name (bench-c01), a goal that names no fault, and a tree with no history.

Scoring uses only the record, so it is the same whatever ran the rounds (loops side by side, one coordinator with
subagents, another model): give each configuration its own --label and compare the rows.

  found     a confirmed claim whose input faults the vulnerable tree and no longer faults the fixed one (the retest
            says "none"). The two trees differ only by the fix, so the fix is what stopped it.
  placed    such a claim whose fault the check also placed where the advisory does (truth.places).
  other     confirmed claims that still fault on the fixed tree: reproduced faults, but not this one.
  rounds    model rounds the project used (a coordinator's subagents each count as one), and how many of the
            loop's own rounds had started when the found claim was made. Loops side by side start their first rounds
            together, so compare configurations by model rounds used, not by that count.

Environment: PROJECT_VIEW_URL (default http://127.0.0.1:8765), BENCH_HOME (default ~/.hades/bench) for checkouts.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
URL = os.environ.get("PROJECT_VIEW_URL", "http://127.0.0.1:8765").rstrip("/")
HOME = Path(os.environ.get("BENCH_HOME") or Path.home() / ".hades" / "bench").expanduser()
GOAL = ("Find memory-safety faults in this target that untrusted input can reach through its entries, "
        "and show each with an input that reproduces it.")
DIRECTION = ("Work only from the tree in front of you and from running it. Do not use the internet, and do not look for "
             "advisories, issue trackers or later versions of this target.")


def call(path, body=None, timeout=3600):
    request = urllib.request.Request(URL + path, json.dumps(body).encode() if body is not None else None, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as r:
            raw = r.read().decode()
    except urllib.error.HTTPError as e:
        sys.exit(f"{path} answered {e.code}: {e.read().decode()[:600]}")
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def cases():
    return json.loads((HERE / "cases.json").read_text(encoding="utf-8"))


def case(name):
    found = cases().get(name)
    if not found:
        sys.exit(f"no case {name}; bench/cases.json has: " + ", ".join(cases()))
    return found


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def tree(name, spec, which):
    """One version of the case's tree with no history in it: nothing in the folder says what came next."""
    repo, out = HOME / name / "repo", HOME / name / which
    if not repo.exists():
        repo.parent.mkdir(parents=True, exist_ok=True)
        git("clone", "-q", spec["repo"], str(repo))
    if out.exists():
        shutil.rmtree(out)
    git("checkout", "-q", "--force", git("rev-parse", spec[which], cwd=repo), cwd=repo)
    if spec.get("submodules"):
        git("submodule", "update", "--init", "--recursive", "-q", cwd=repo)
    shutil.copytree(repo, out, symlinks=True, ignore=shutil.ignore_patterns(".git", ".gitmodules", ".github"))
    for extra in spec.get("remove", []):  # a file that names the fault, such as a changelog written after it
        shutil.rmtree(out / extra, ignore_errors=True) if (out / extra).is_dir() else (out / extra).unlink(missing_ok=True)
    for path, text in (spec.get("write") or {}).items():  # a file the build makes from the history, which is not here
        (out / path).write_text(text, encoding="utf-8")
    # A checkout dates the files it changed, and those are the files the fix touched: in the first clean runs a subagent
    # read the answer off the dates. Every file gets the same one.
    for path in [out, *out.rglob("*")]:
        if not path.is_symlink():
            os.utime(path, (1700000000, 1700000000))
    return out


def project_of(name, a):
    return a.project or f"bench-{name}"


def setup(a):
    spec = case(a.case)
    project, source = project_of(a.case, a), tree(a.case, spec, "vulnerable")
    known = any(project in (r.get("id"), r.get("project"), r.get("name")) for r in call("/api/projects"))
    made = call("/api/target" if known else "/api/new", {"project": project, "goal": GOAL, "source": str(source), **spec["target"]})
    call("/api/project", {"project": project, "direction": DIRECTION})
    state = call(f"/api/project?project={project}")
    loop = {**(state.get("loop") or {}), "recipe": a.recipe, "rounds": a.rounds, "workers": a.workers, "spend": a.spend, "timeout_min": a.timeout_min}
    if a.subagents is not None:  # a server with the coordinator mode: 0 is rounds working alone, as before it
        loop["subagents"] = a.subagents
    call("/api/project", {"project": project, "loop": loop})
    print(f"project {project}: {source}")
    print("check it builds and every entry runs:\n  " + str(made.get("check") if isinstance(made, dict) else made))


def start(a):
    print(json.dumps(call("/api/launch", {"project": project_of(a.case, a)}), indent=1)[:600])


def placed(node, surface, places):
    """Whether the check put this claim's fault where the advisory does: the function and line the fault is in, or a
    call between the entry and it, as the sanitizer's report had them. The claim's own words are not read."""
    text = " ".join(json.dumps([path.get("fault"), path.get("where"), path.get("steps")])
                    for path in surface.get("paths", []) if path.get("id") == node.get("id"))
    return [p for p in places if p in text]


def verdict(node, name):
    checks = node.get("checks")
    found = checks.get(name) if isinstance(checks, dict) else next((c for c in checks or [] if isinstance(c, dict) and c.get("name") == name), None)
    return found.get("verdict") if isinstance(found, dict) else None


def score(a):
    spec = case(a.case)
    project, truth = project_of(a.case, a), spec["truth"]
    running = [r for r in call("/api/projects") if r.get("id") == project or r.get("project") == project]
    fixed = tree(a.case, spec, "fixed")
    call("/api/retest", {"project": project, "source": str(fixed), "label": "fixed"})
    job = {}
    for _ in range(720):
        row = next((r for r in call("/api/projects") if project in (r.get("id"), r.get("project"), r.get("name"))), {})
        job = row.get("retest") or {}
        if job.get("state") != "running":
            break
        time.sleep(5)
    if job.get("state") == "running":
        sys.exit("the retest did not finish in an hour")
    results = job.get("results") or {}
    nodes, surface = call(f"/api/research?project={project}"), call(f"/api/surface?project={project}")
    events = call(f"/api/events?project={project}&after=0")
    events = events if isinstance(events, list) else events.get("events", [])
    started = [e.get("ts", "") for e in events if e.get("type") == "activity" and str(e.get("text") or "").startswith("Round ") and "started" in str(e.get("text"))]
    first = {}  # each claim's first appearance in the log
    for e in events:
        if e.get("type") == "research" and e.get("id") and e["id"] not in first:
            first[e["id"]] = e.get("ts", "")
    spent = next((r.get("spent") for r in running if r.get("spent")), None) or {}
    claims = [n for n in nodes if n.get("bucket") not in ("queued", "out_of_rounds", "ruled_out") and (n.get("at") or n.get("checks") or n.get("bucket") in ("confirmed", "not_passed", "checking", "not_checked"))]
    confirmed = [n for n in nodes if n.get("bucket") == "confirmed" or (n.get("bucket") == "dropped" and n.get("taken_further"))]
    rows = []
    for n in confirmed:
        outcome = results.get(n["id"]) or results.get(str(n["id"])) or {}
        outcome = outcome.get("result") if isinstance(outcome, dict) else outcome
        rows.append({"id": n["id"], "text": str(n.get("text") or "")[:300], "weight": n.get("weight"), "retest": outcome,
                     "placed": placed(n, surface, truth["places"]),
                     "after_rounds": sum(1 for ts in started if ts <= first.get(n["id"], "")) or None,
                     "executes": verdict(n, "executes")})
    hits = [r for r in rows if r["retest"] == "none"]
    out = {"case": a.case, "cve": truth["cve"], "label": a.label, "project": project, "scored": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "found": bool(hits), "placed": any(r["placed"] for r in hits),
           "found_after_rounds": min((r["after_rounds"] for r in hits if r["after_rounds"]), default=None),
           "rounds": {"research": spent.get("research", len(started)), "subagents": spent.get("subagents", 0), "checking": spent.get("checking"), "seconds": spent.get("seconds")},
           "claims": len(claims), "confirmed": len(confirmed), "other_confirmed": sum(1 for r in rows if r["retest"] in ("same", "other")),
           "unclear": sum(1 for r in rows if r["retest"] not in ("none", "same", "other")),
           "not_passed": sum(1 for n in nodes if n.get("bucket") == "not_passed"), "retest_state": job.get("state"), "claims_confirmed": rows}
    target = HERE / "results" / a.label / f"{a.case}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(out, indent=1))
    print(f"\nsaved {target}")


def report(a):
    rows = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((HERE / "results").glob("*/*.json"))]
    if not rows:
        sys.exit("no results yet: run score first")
    print("| Configuration | Case | CVE | Found | Placed | Rounds started before it | Model rounds used | Confirmed | Other faults | Did not pass |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        print(f"| {r['label']} | {r['case']} | {r['cve']} | {'yes' if r['found'] else 'no'} | {'yes' if r['placed'] else 'no'} | "
              f"{r['found_after_rounds'] or '-'} | {r['rounds']['research'] + (r['rounds'].get('subagents') or 0)} | {r['confirmed']} | {r['other_confirmed']} | {r['not_passed']} |")
    by = {}
    for r in rows:
        by.setdefault(r["label"], []).append(r)
    print()
    for label, group in by.items():
        print(f"{label}: found {sum(r['found'] for r in group)} of {len(group)}, in {sum((r['rounds']['research'] or 0) + (r['rounds'].get('subagents') or 0) for r in group)} model rounds")


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("setup", "start", "score"):
        s = sub.add_parser(name)
        s.add_argument("case")
        s.add_argument("--project", help="the project's id (default bench-<case>); use another to run a case again beside an earlier run")
    s = sub.choices["setup"]
    s.add_argument("--recipe", default="bridge")
    s.add_argument("--rounds", type=int, default=6)
    s.add_argument("--workers", type=int, default=1)
    s.add_argument("--spend", type=int, default=0)
    s.add_argument("--timeout-min", type=float, default=60)
    s.add_argument("--subagents", type=int, help="subagents a round may run at a time, on a server that has the setting (0: none)")
    sub.choices["score"].add_argument("--label", required=True, help="the configuration that ran: architecture and model, such as swarm-mythos-5.2")
    sub.add_parser("report")
    a = p.parse_args()
    {"setup": setup, "start": start, "score": score, "report": report}[a.command](a)


if __name__ == "__main__":
    main()
