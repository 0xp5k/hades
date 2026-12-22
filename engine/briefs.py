"""What a planner and a worker are told, and the task's state as plain text. Facts only: no advice on how to hunt.

The person's goal, rules and hints pass through untouched. Every list is capped and says how many more there are.
"""
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

CAP = 20      # items a list shows
WIDE = 300    # characters an item of the record shows
KIT = Path(__file__).resolve().parents[1] / "kit"

COMMON = [("overview", "the task as it stands (the state below, as of now)"),
          ("assets [--untouched] [--match S]", "the asset graph: entries, files and functions, touched or not"),
          ("node N", "one node with its lineage, its assets, and for a finding each check's output"),
          ("traces TEXT", "search the output of every run"),
          ("trace RUN", "the output of one run (p1, w3, ...)"),
          ("asset function NAME --file F", "record a function of the target; with no symbol, give an address in it (0x401236)")]
PLANNER = [('intent "TEXT" [--asset A]... [--from N]... [--priority 1-5]',
            "queue an intent for a worker; --from names the facts or findings it derives from, which its worker is then shown; priority 3 unless given; "
            "the same text as a queued or running intent is refused"),
           ("cancel N", "cancel a queued intent"),
           ('fact "TEXT" [--asset A]...', "record what you saw, under the goal: every later planner run is shown it, and a worker whose intent names it with --from"),
           ('todo "TEXT"   (or: todo -  to read it from standard input)',
            "replace the todo list; every planner run is shown it"),
           ]
PROVE = [('prove --finding N "WHY"', "close the goal, which ends the task; accepted only when finding N is confirmed")]
WORKER = [('fact "TEXT" [--asset A]...', "record what you saw, under your intent"),
          ('finding "TEXT" --artifact PATH [--asset A]... [--further N]',
           "claim a finding: the checks run in the same call, on a copy of the artifact taken then, and it prints each verdict; "
           "one finding per fault; --further N names a confirmed finding whose fault this artifact shows going further (to code execution)"),
          ('done "SUMMARY" [--failed]', "settle your intent: the last command of this run; --failed says the run could not do its work (not that it found nothing) and queues it for one more run")]


REFUTER = [('refute --verdict holds|overstated|wrong "WHY"',
            "your word on the finding's sentence, the last command of this run: holds (the check output and the target bear out what it says), "
            "overstated (the fault is there and the sentence claims more than is shown), wrong (the artifact does not show what the sentence says); "
            "the checks' verdicts stay as they are, and the person and the planner are shown your word beside them")]


def _cut(text, n=WIDE):
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n - 3] + "..."


def _capped(lines, more, cap=CAP):
    out = list(lines[:cap])
    if len(lines) > cap:
        out.append("... and %d more (%s)" % (len(lines) - cap, more))
    return out


def _block(title, lines, empty="(none)"):
    return title + "\n" + ("\n".join(lines) if lines else empty)


def _goal(task, graph):
    goals = graph.nodes("goal")
    g = ([x for x in goals if x["status"] == "open"] or goals or [None])[-1]
    if g is None:
        return "GOAL\n" + str(task.get("goal") or "(none)")
    head = "GOAL [%d] (%s" % (g["id"], g["status"])
    if g["status"] == "proven":
        head += " with finding %s: %s" % (", ".join("[%s]" % f for f in g.get("findings", [])), _cut(g.get("proof")))
    return head + ")\n" + g["text"]


def _head(task, graph, hints=True):
    """GOAL, RULES and HINTS in the person's words."""
    parts = [_goal(task, graph), "RULES\n" + (str(task.get("rules") or "").strip() or "(none)")]
    if hints:
        rows = ["[%d] from %s: %s" % (h["id"], h["by"], h["text"]) for h in reversed(graph.nodes("hint"))]
        parts.append(_block("HINTS (newest first)", _capped(rows, "older hints")))
    return "\n\n".join(parts)


def _intent_line(i):
    line = "[%d] priority %s, by %s: %s" % (i["id"], i.get("priority", 3), i["by"], _cut(i["text"]))
    if i.get("result"):
        line += "\n    result: " + _cut(i["result"])
    return line


def _state(graph, left, planner=True):
    """Everything but goal, rules and hints. With no planner, its list is shown only when an earlier one left it."""
    todo = graph.get_meta("todo")
    out = [_block("TODO (the planner's own list, written by its last run)", [todo] if todo else [], "(empty)")] if planner or todo else []
    cov = graph.coverage()
    out.append("COVERAGE (in-scope assets touched / total; an asset is touched once a finished intent, a fact or a finding names it: that says where work went, not that the code is sound)\n" +
               ", ".join("%s %d/%d" % (name, cov[k][0], cov[k][1])
                         for k, name in (("entry", "entries"), ("file", "files"), ("function", "functions"))))
    size = lambda a: a["key"] + (" (%d lines)" % a["lines"] if a["lines"] else "")
    untested = sorted(graph.assets(untested=True), key=lambda a: (a["kind"] != "entry", -(a["lines"] or 0), a["key"]))
    out.append(_block("UNTOUCHED IN SCOPE (%d, largest first)" % len(untested), _capped([size(a) for a in untested], "hx assets --untouched")))
    if not untested:  # every asset has been named once: what has had the least work is then what the record can say
        least = sorted((a for a in graph.assets() if a["in_scope"] and a["kind"] != "function"), key=lambda a: (a["work"], -(a["lines"] or 0), a["key"]))
        out.append(_block("LEAST WORKED (finished intents that name it)", _capped(["%d: %s" % (a["work"], size(a)) for a in least], "hx assets")))
    intents = graph.nodes("intent")
    if not intents:
        out.append("INTENTS\n(none)")
    for status in ("running", "queued", "failed", "done", "cancelled"):
        group = [i for i in intents if i["status"] == status]
        if status == "queued":
            group.sort(key=lambda i: (-int(i.get("priority", 3)), i["id"]))
        elif status != "running":
            group.reverse()
        if group:
            out.append(_block("INTENTS %s (%d)" % (status.upper(), len(group)),
                              _capped([_intent_line(i) for i in group], "hx node N")))
    facts = list(reversed(graph.nodes("fact")))
    out.append(_block("FACTS (%d, newest first)" % len(facts),
                      _capped(["[%d] by %s: %s" % (f["id"], f["by"], _cut(f["text"])) for f in facts], "hx traces, hx node N")))
    findings = list(reversed(graph.nodes("finding")))
    rows = []
    for f in findings[:CAP]:
        n = graph.node(f["id"]) or {}
        row = "[%d] %s, by %s: %s\n    artifact: %s" % (f["id"], f["status"], f["by"], _cut(f["text"]), f.get("artifact"))
        for c in n.get("checks", []):
            row += "\n    %s%s: %s: %s" % (c["name"], "" if c["required"] else " (extra)", c["verdict"], _cut(c["detail"], 200))
        if f.get("refute"):  # one more model's argument, not a check
            row += "\n    refuter %s says the sentence %s: %s" % (f["refute"]["by"], _REFUTE[f["refute"]["verdict"]], _cut(f["refute"]["text"], 200))
        rows.append(row)
    if len(findings) > CAP:
        rows.append("... and %d more (hx node N)" % (len(findings) - CAP))
    out.append(_block("FINDINGS (%d, newest first)" % len(findings), rows))
    s = graph.spent()
    out.append("SPENT\n%d planner runs, %d worker runs, %s%d minutes of run time in all"
               % (s.get("planner", 0), s.get("worker", 0), "%d refuter runs, " % s["refuter"] if s.get("refuter") else "", s.get("seconds", 0) // 60))
    out.append("LEFT\n" + left)
    return "\n\n".join(out)


def _tools(task):
    """The TOOLS block: what Hades found where it runs, and what the person declared. Found is not proof of use: a
    recipe run as another account, over ssh or in a container may see another set."""
    from .target import DISASSEMBLY
    tools = task.get("tools") or {}
    found = [t for t in tools.get("found") or [] if isinstance(t, dict) and t.get("name")]
    when = (" (%s)" % time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(tools["checked"]))) if isinstance(tools.get("checked"), (int, float)) else ""
    line = ("Found by the account Hades runs as, on its PATH and in the usual install folders, when the task was made or last started%s: %s."
            % (when, ", ".join("%s (%s)" % (t["name"], t.get("path") or "?") for t in found[:CAP]) or "none"))
    declared = [_cut(d, 200) for d in tools.get("declared") or [] if str(d).strip()]
    if declared:
        line += " Declared by the person: %s." % "; ".join(declared)
    line += " Hades installs none."
    if task.get("nosource") and not any(t.get("kind") in DISASSEMBLY for t in found):
        line += " No disassembler or decompiler was found."
    return "TOOLS\n" + line


def _shared(path, task):
    """The SHARED block: the one folder every run of the task may write in."""
    return ("SHARED\n%s is one folder for every planner and worker run of this task, kept for the whole task; $HADES_SHARED holds its path. "
            % path + ("notes/ has one notes file per program (notes/bin/tool.md, ...), which any run may read and write. " if task.get("nosource") else "")
            + "db/ is for one disassembler project or database. Several runs may write at the same time: lines appended in one write "
            "with >> keep other runs' lines; a file rewritten whole can drop them. A Ghidra project or an IDA database is opened by one "
            "process at a time. No check and no part of the record reads this folder: facts and findings are the record.")


_REFUTE = {"holds": "holds", "overstated": "is overstated", "wrong": "is wrong"}


def _copy(task):
    return "the target's folder of programs (no source)" if task.get("nosource") else "the target's source tree"


def overview(task, graph, left):
    """The task as it stands, as `hx overview` prints it."""
    return _head(task, graph) + "\n\n" + _tools(task) + "\n\n" + _state(graph, left, _planned(task)) + "\n"


def _typed(task, check):
    """A check's command as the agent would type it."""
    subs = {"{python}": sys.executable, "{kit}": str(KIT), "{task}": str(task.get("dir", "{task}"))}
    args = []
    for a in check.get("command", []):
        for k, v in subs.items():
            a = a.replace(k, v)
        args.append(a)
    return (subprocess.list2cmdline(args) if os.name == "nt" else " ".join(shlex.quote(a) for a in args)) + " ARTIFACT"


def _planned(task):
    """Does a planner pick this task's work (the `loop` setting)?"""
    return (task.get("settings") or {}).get("loop") != "workers"


def _proves(task):
    """Does one confirmed finding answer this task's goal, so that the planner may close it (the `prove` setting)?"""
    return bool((task.get("settings") or {}).get("prove")) and _planned(task)


def _proof(task, typed):
    checks = task.get("checks") or []
    need = [c for c in checks if c.get("required", True)]
    extra = [c for c in checks if not c.get("required", True)]
    lines = ["A finding is confirmed only when every required check passes on its artifact: %s."
             % (", ".join(c["name"] for c in need) or "none (this task has no checks, so nothing can be confirmed)")]
    if extra:
        lines.append("Extra checks, run only after the required ones pass, never stop a finding: %s."
                     % ", ".join(c["name"] for c in extra))
    if _proves(task):
        lines.append("hx prove is accepted only when it cites a confirmed finding.")
    if typed and checks:
        lines.append("hx finding runs each check in the claiming run's folder with the artifact's path last; exit 0 "
                     "passes, 2 means the check could not run (run up to 3 times), any other code says no. It prints "
                     "every check's verdict and output and the finding's status. The commands, as typed:")
        lines += ["  %s%s: %s" % (c["name"], "" if c.get("required", True) else " (extra)", _typed(task, c)) for c in checks]
    if task.get("artifact"):
        lines.append("THE ARTIFACT\n" + str(task["artifact"]).strip())
    return "PROOF\n" + "\n".join(lines)


def _commands(hx, own):
    rows = ["%s %s\n    %s" % (hx, cmd, what) for cmd, what in COMMON + own]
    return ("COMMANDS (assets are named by id or by name: a file's path or its last part, a function, an entry)\n"
            + "\n".join(rows))


def _deadline(deadline):
    return "DEADLINE OF THIS RUN (the task goes on after it; each later run has its own)\n" + deadline


def _when(left, deadline):
    return "LEFT\n%s\n\n%s" % (left, _deadline(deadline))


def planner(task, target_text, graph, left, deadline, hx, folder, since=(), now="", shared=""):
    st = task.get("settings") or {}
    ends = ("The task is continuous: it does not end by itself." if st.get("continuous") else
            "The task ends when its runs or hours are spent, or when a planner run dispatches nothing while nothing is "
            "queued or running.")
    if _proves(task) and not st.get("continuous"):
        ends += " It also ends when hx prove is accepted: no run starts after that, and running workers are stopped."
    role = ("You are the planner of this task. You alone create intents; workers execute them, one intent per worker "
            "run of at most %s minutes, up to %s at a time, and write back facts and findings. A queued intent starts "
            "by itself when a worker is free, highest priority first. %s, and the record. A worker's brief holds its intent with the facts and findings it derives from, and the same goal, rules, target and proof as this one. You are woken at the start, and after that when an intent ends or the "
            "person sends a hint. A planner run counts as a run, as a worker run does. "
            "A wake-up that dispatches nothing is a normal one. " % (st.get("worker_min", 30), st.get("workers", 3),
                                                                    "Workers run the target; you have its programs, with no source, to read" if task.get("nosource") else
                                                                    "Workers build and run the target; you have its source tree to read") + ends)
    news = _block("SINCE YOUR LAST RUN (the engine's log, oldest first)", _capped([_cut(x) for x in since][-CAP:], ""),
                  "(this is the first planner run)")
    return "\n\n".join([role, _head(task, graph), "TARGET\n" + str(target_text).strip(), _tools(task)] + ([_shared(shared, task)] if shared else [])
                       + [_proof(task, False),
                        "STATE%s (a snapshot; hx overview prints it as it is now, after the goal, rules and hints)\n\n" % (" at " + now if now else "")
                        + _state(graph, left), news,
                        _deadline(deadline), _commands(hx, PLANNER + (PROVE if _proves(task) else [])),
                        "WHERE\nYou work in %s, a copy of %s kept between planner runs." % (folder, _copy(task))]) + "\n"


def worker(task, target_text, graph, intent, left, deadline, hx, folder, shared=""):
    role = ("You are a worker of this task. You have one intent, below. You write what you saw with hx fact, claim a "
            "finding with hx finding (it runs the checks and returns their verdicts in the same call), and end with "
            "hx done.")
    opened = intent.get("by") == "engine"  # no planner wrote this intent: the run is shown what a planner would be
    if opened:
        role += (" No planner picked the work: up to %s workers run at a time, and each picks its own from the record. Later "
                 "runs are shown the facts, the findings and the hx done summary this run leaves." % (task.get("settings") or {}).get("workers", 3))
    n = graph.node(intent["id"]) or intent
    lines = ["[%d] priority %s: %s" % (n["id"], n.get("priority", 3), n["text"])]
    facts = [p for p in n.get("parents", []) if p["kind"] == "fact"]
    if facts:
        lines.append("It derives from these facts:")
        lines += _capped(["  [%d] %s" % (f["id"], _cut(f["text"], 1000)) for f in facts], "hx node %d" % n["id"])
    found = [p for p in n.get("parents", []) if p["kind"] == "finding"]
    for f in found[:CAP]:
        full = graph.node(f["id"]) or f
        said = next((c["detail"].strip().split("\n")[0] for c in full.get("checks", []) if c["name"] == "reproduces" and c["detail"]), "")
        lines.append("It derives from finding [%d] (%s, claimed by run %s; hx trace %s prints that run's output):\n  artifact: %s%s"
                     % (f["id"], full.get("status"), full.get("by"), full.get("by"), full.get("artifact"), "\n  " + _cut(said, 400) if said else ""))
    if n.get("assets"):
        lines.append("Its assets: " + ", ".join(_capped(["%s [%d]" % (a["key"], a["id"]) for a in n["assets"]],
                                                         "hx node %d" % n["id"])))
    if int(n.get("tries", 1)) > 1:
        lines.append("This is try %s of this intent; hx traces and hx node show the earlier one." % n.get("tries"))
    return "\n\n".join([role, "INTENT\n" + "\n".join(lines), _head(task, graph, hints=opened),
                        "TARGET\n" + str(target_text).strip(), _tools(task)] + ([_shared(shared, task)] if shared else []) + [_proof(task, True)]
                       + (["STATE (a snapshot; hx overview prints it as it is now, after the goal, rules and hints)\n\n" + _state(graph, left, _planned(task)),
                           _deadline(deadline)] if opened else [_when(left, deadline)]) + [
                        _commands(hx, WORKER),
                        "WHERE\nYou work in %s, a copy of %s kept between the runs of this slot (a slot's folder is not named after the run: run w4 may work in w2). "
                        "Every run's output, other workers' too, is searchable with %s traces TEXT." % (folder, _copy(task), hx)]) + "\n"


def refuter(task, target_text, graph, finding, left, deadline, hx, folder, shared=""):
    role = ("You are the refuter of this task. Finding [%d] below passed its checks. The checks tested its artifact: nothing "
            "tested the sentence its worker wrote about it. You argue against that sentence: what in it the check output and "
            "the target do not bear out. You write nothing else to the record, and you end with hx refute." % finding["id"])
    n = graph.node(finding["id"]) or finding
    lines = ["[%d] %s, claimed by run %s (hx trace %s prints that run's output)" % (n["id"], n.get("status"), n.get("by"), n.get("by")),
             "Its sentence, in the worker's words: " + _cut(n["text"], 4000),
             "Its artifact: %s" % n.get("artifact")]
    for p in [p for p in n.get("parents", []) if p["kind"] == "intent"][:1]:
        lines.append("The intent it came from: [%d] %s" % (p["id"], _cut(p["text"], 1000)))
    if n.get("assets"):
        lines.append("Its assets: " + ", ".join(_capped(["%s [%d]" % (a["key"], a["id"]) for a in n["assets"]], "hx node %d" % n["id"])))
    for c in n.get("checks", []):
        lines.append("Check %s%s: %s\n%s" % (c["name"], "" if c["required"] else " (extra)", c["verdict"],
                                             "\n".join("  " + x for x in str(c["detail"] or "(no output)").strip()[:4000].split("\n"))))
    return "\n\n".join([role, "FINDING\n" + "\n".join(lines), _head(task, graph, hints=False),
                        "TARGET\n" + str(target_text).strip(), _tools(task)] + ([_shared(shared, task)] if shared else []) + [_proof(task, True), _when(left, deadline),
                        _commands(hx, REFUTER),
                        "WHERE\nYou work in %s, a copy of %s kept between the runs of this slot. "
                        "Every run's output is searchable with %s traces TEXT." % (folder, _copy(task), hx)]) + "\n"
