#!/usr/bin/env python3
"""Hades server: the live page, and the one port a vulnerability-research loop reports to. It listens on this machine only.

  python3 server.py                  serve the page at http://127.0.0.1:8765 (PROJECT_VIEW_PORT changes the port)
  python3 server.py --dashboard      the same, creating one empty project first if there are none

Each project is a folder under projects/ holding:
  project.json   goal, target, rules, direction, loop settings and checks
  events.jsonl   append-only log of everything reported
  target.json    what is attacked and how it is built and reached (written by /api/target), beside src/, the tree itself

What the loop, the page and a chat agent call:
  GET  /api/status?project=X                  plain text: where the project stands. Read this first.
  GET  /api/brief?project=X&agent=NAME        plain text: what one round needs to know, generated fresh
  GET  /api/project?project=X                 the project's config, "hold" when it is paused, "over" and "done" when a loop should stop
  GET  /api/projects                          every project, its launched loop and the launch recipes
  GET  /api/events?project=X&after=N          the log
  GET  /api/research?project=X&q=TEXT         every lead and claim, with where it stands
  GET  /api/checks?project=X                  the checks now due on claims, and what to run for each
  GET  /api/surface?project=X                 the attack surface as the record holds it: the entries, each reproduced fault's path, the source files
  GET  /api/writeup?project=X&name=N          one write-up: an assistant's explanation for the person, a Markdown file
  GET  /api/artifact?project=X&id=K           the file a claim names as its artifact, for reading
  GET  /api/report?project=X&id=K             one confirmed result written up in Markdown for someone outside the project
  POST /api/leads    {"project", "leads"}     queue leads, many at once
  POST /api/events   {"project", "type", ...} report: activity, note (a round's closing handoff), question, or research
  POST /api/project  {"project", ...}         set goal, rules, direction, paused or loop
  POST /api/new      {"project", "goal"}      create a project; with "source", "build" and "entries" it has its target too
  POST /api/target   {"project", "source", "build", "entries"}   give a project its target, and the checks that test what is found
  POST /api/launch   {"project", ...}         start the project's loop from a recipe in launchers.json: one coordinator that starts its own subagents, or
                                             ("subagents": 0) loops that work alone, where "add": true starts one more beside them
  POST /api/stop     {"project"}              stop them, or with "agent" just that one

Trust: every caller is on this machine and is trusted, with one exception: a check's verdict is taken only with the key
in the work folder's .hades/key, which the loop reads and sends. That stops a stray request, not a deliberate one: an
agent running as the same user can read the file. Run it somewhere you would run the agents themselves.

The folders rounds work in are outside this install, in HADES_WORK (default ~/.hades/work), so an agent working there
does not find this install's AGENTS.md or CLAUDE.md on its way up.
"""
import datetime as dt
import hashlib
import hmac
import importlib.util
import json
import os
import posixpath
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import uuid
from itertools import islice
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).parent
PROJECTS = ROOT / "projects"
WORK = Path(os.environ.get("HADES_WORK") or Path.home() / ".hades" / "work").expanduser()  # <project>/<agent>/: where each loop works; .hades/: the server's own
PORT = int(os.environ.get("PROJECT_VIEW_PORT", 8765))
LOCK = threading.RLock()
NAME = re.compile(r"^\w[\w.-]{0,79}$")
TYPES = ["activity", "note", "question", "research", "message"]  # note: what a round printed at its end, from its Handoff marker on
STRINGS = {"id": 80, "key": 200, "status": 40, "agent": 80,
           "harness": 80, "model": 60, "source": 20, "body": 30000, "answer": 6000, "origin": 20, "further": 80}
EVENTS = {}  # project id -> list of events, loaded from disk on first use
IDS = {}  # project id -> {(type, id)} already in its log, so accepting a report never has to scan the log
KEYED = ("question", "research")
RESEARCH_STATES = ("open", "supported", "contradicted", "superseded")  # a lead; a claim; ruled out; dropped (the words kept on disk)
GATE_VERDICTS = ("passed", "failed", "known", "error")  # known: a refuter cited where it was already reported; error: the check could not run, or ran out of time
GATE_TRIES = 3  # how many times a check that could not run is run again before the claim is left there
BOOT = time.time_ns()


def check_name(project):
    if not isinstance(project, str) or not NAME.match(project):
        raise ValueError("project must be 1-80 letters, digits, dots, dashes or underscores")
    return project


def load(project):
    with LOCK:
        if project not in EVENTS:
            out, f = [], PROJECTS / project / "events.jsonl"
            if f.exists():
                for line in f.read_text(encoding="utf-8").splitlines():
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict) and event.get("type") == "item" and event.get("section") == "round-notes":
                        event["type"] = "note"  # how a round's note was kept before it had a type of its own
                    if isinstance(event, dict) and event.get("type") in TYPES:  # older logs hold kinds of report that no longer exist
                        out.append(event)
            EVENTS[project] = out
            IDS[project] = {(e.get("type"), e.get("id")) for e in out if e.get("type") in KEYED}
        return EVENTS[project]


def config(project):
    """Read from disk every time, so hand edits to project.json show up on the page at once."""
    try:
        cfg = json.loads((PROJECTS / project / "project.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        cfg = {}
    return cfg if isinstance(cfg, dict) else {}


def config_problem(project):
    """Why this project's project.json cannot be used, or None. While it cannot, the loop holds: running on an empty
    config would drop the goal and the project's checks."""
    path = PROJECTS / project / "project.json"
    if not path.exists():
        return None
    try:
        whole = isinstance(json.loads(path.read_text(encoding="utf-8-sig")), dict)
    except (OSError, ValueError) as e:
        return f"project.json cannot be read ({e}); fix it by hand"
    return None if whole else "project.json must hold one JSON object; fix it by hand"


def save_config(project, cfg):
    path = PROJECTS / project / "project.json"
    draft = path.with_name("project.json.new")
    draft.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    os.replace(draft, path)  # whole or not at all: a reader never sees half a file


KIT = ROOT / "kit"  # the checks Hades ships: replay in a container, distinct, executes. A check's command names it as {kit}


def fill(part, project):
    """One word of a check's command, with the places it may name filled in: this machine's Python is {python}, so a
    project.json names no path that only one machine has."""
    return part.replace("{project}", str((PROJECTS / project).resolve())).replace("{kit}", str(KIT.resolve())).replace("{python}", sys.executable)


def secret():
    """The key a check's verdict must carry, made on first need in a file only this user can read, and kept across
    restarts so the loops already running still have it. It keeps a stray request from recording a verdict; an agent
    running as the same user could still read it."""
    path = WORK / ".hades" / "key"
    with LOCK:
        try:
            key = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            key = ""
        if not key:  # written whole and then moved into place, so nothing ever reads it half made; an empty file is no key
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            key, half = secrets.token_hex(32), path.with_name(f"key.{os.getpid()}.tmp")
            with os.fdopen(os.open(half, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                f.write(key + "\n")
            os.replace(half, path)
        return key


def moved(folder):
    """Where a round's folder is now. Folders were once kept in an install's agent-work/; a recorded path there whose
    project/agent part is in the work folder is read there, where the server moved it."""
    if not isinstance(folder, str) or not folder:
        return folder
    parts = Path(folder).parts
    if "agent-work" not in parts:
        return folder
    there = WORK.joinpath(*parts[len(parts) - parts[::-1].index("agent-work"):])
    return str(there) if there.is_dir() else folder


HASH_LIMIT = 4 << 20  # bytes of each file read for the hash; a larger file is hashed by its size and its first 4 MB


def artifact_hash(folder, name):
    """A short hash of what an artifact holds, and of the files its input_file and exploit_file name when they are
    regular files inside the round's folder: what a verdict is about, so that a file changed under the same name is a
    different artifact. None when there is no such file."""
    if not folder or not name:
        return None
    base = Path(folder).resolve()
    path = (base / name).resolve()
    if not path.is_file():
        return None
    seal = hashlib.sha256()

    def take(f):
        with open(f, "rb") as stream:
            seal.update(str(f.stat().st_size).encode() + b"\0" + stream.read(HASH_LIMIT) + b"\0")
    try:
        take(path)
    except OSError:
        return None
    try:
        given = json.loads(path.read_bytes().decode("utf-8")) if path.stat().st_size <= HASH_LIMIT else None
    except (OSError, ValueError):
        given = None
    for key in ("input_file", "exploit_file"):  # where the kit reads the input from: beside the artifact
        other = given.get(key) if isinstance(given, dict) else None
        if isinstance(other, str) and other:
            try:
                f = (path.parent / other).resolve()
                if base in f.parents and f.is_file():
                    seal.update(key.encode())
                    take(f)
            except OSError:
                pass
    return seal.hexdigest()[:16]


def gates_of(cfg):
    """The project's checks, in the order a claim must pass them. A check is a command (exit code 0 passes) or a refuter
    (a separate fresh round that sees only the claim and tries to kill it). Either written with "required": false is an
    extra check: it runs only on what the required checks have confirmed, and its verdict is shown beside theirs
    without deciding whether the claim counts. A refuter may name another launch recipe to run on, so the check need
    not come from the model that made the claim. Nothing is confirmed on a model's word alone: unless one of the
    required checks is a command, the project has no checks, and every result stays a claim. Setting a target gives a
    project the kit's checks; others are set by editing project.json. A command is a list of arguments, or one string
    split the way a POSIX shell would. The list is "checks" in project.json; projects made before it was renamed have "gates"."""
    out, given = [], cfg.get("checks", cfg.get("gates"))
    for g in given[:8] if isinstance(given, list) else []:
        name = str(g.get("name") or "").strip() if isinstance(g, dict) else ""
        if not re.fullmatch(r"\w[\w -]{0,39}", name) or any(x["name"] == name for x in out):
            continue
        command = g.get("command")
        try:
            command = shlex.split(command) if isinstance(command, str) else command
        except ValueError:
            command = None
        runs = isinstance(command, list) and bool(command) and all(isinstance(x, str) and x for x in command)
        refute = g["refute"].strip()[:2000] if isinstance(g.get("refute"), str) else ""
        if not runs and not refute:
            continue
        limit = g.get("timeout_min")
        other = g.get("recipe") if not runs and isinstance(g.get("recipe"), str) and NAME.match(g["recipe"]) else None
        out.append({"name": name, **({"command": command} if runs else {"refute": refute}), **({"recipe": other} if other else {}),
                    **({"required": False} if g.get("required") is False else {}),
                    "timeout_min": limit if isinstance(limit, (int, float)) and not isinstance(limit, bool) and 0 < limit <= 1440 else 10})
    if not any("command" in g and required(g) for g in out):  # a refuter's failure to kill a claim is not evidence that it happens
        return []
    # Required checks first, then the extra checks, wherever each was written: the later ones run on what the first let through.
    return sorted(out, key=lambda g: not required(g))


required = lambda g: g.get("required") is not False  # the checks that decide whether a claim is confirmed


HASHED = {}  # locked file -> (its modification time and size, its hash), so a poll does not re-read a large locked corpus


def locked(project, cfg):
    """What the files in the project's folder that the person locked hold, every one of them, as the pieces a
    fingerprint is made from. A file's hash is kept while its modification time and size stay the same."""
    parts, root = [], str((PROJECTS / project).resolve())
    inside = lambda f: f.startswith(root + os.sep)
    for rel in sorted({str(x) for x in cfg.get("lock", []) if isinstance(x, str)} if isinstance(cfg.get("lock"), list) else [])[:50]:
        path = str((Path(root) / rel).resolve())
        files = [(path, False)] if os.path.isfile(path) else walk(path) if os.path.isdir(path) else []
        parts.append(rel.encode())
        for f, link in files:
            real = os.path.realpath(f) if link else f  # the folder is resolved and links to folders are not followed, so only a link to a file can lead elsewhere
            if not inside(real):  # nothing outside the project's own folder, directly or through a link
                continue
            try:
                info = os.stat(real)
                stamp = (info.st_mtime_ns, info.st_size)
                if HASHED.get(real, (None, None))[0] != stamp:
                    with open(real, "rb") as stream:
                        HASHED[real] = (stamp, hashlib.sha256(stream.read()).digest())
                if not inside(f):
                    raise ValueError
                parts.append(f[len(root) + 1:].replace(os.sep, "/").encode() + HASHED[real][1])
            except (OSError, ValueError):
                parts.append(b"unreadable")
    return parts


def walk(folder):
    """(path, is a link) for every file under a folder, links to files included and links to folders not followed, in the
    order pathlib sorts paths (part by part), so a fingerprint made before stays the same."""
    found, todo = [], [folder]
    while todo:
        try:
            with os.scandir(todo.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        todo.append(entry.path)
                    elif entry.is_file():
                        found.append((entry.path, entry.is_symlink()))
        except OSError:
            continue
    case = (lambda x: x.lower()) if WINDOWS else (lambda x: x)
    return sorted(found, key=lambda f: [case(x) for x in f[0][len(folder):].split(os.sep)])


def fingerprint(project, cfg, gates=None, lock=None):
    """What the question is bound to: the checks as configured, the kit's own programs when a check runs one, and the
    files in the project's folder that the person locked (the exact question, the check's own script). A verdict is bound to its own check and the locked files (see
    sealed): change either and it is stale, and counts for nothing until that check has run again."""
    gates = gates_of(cfg) if gates is None else gates
    if not gates:
        return ""
    seal = hashlib.sha256(json.dumps(gates, sort_keys=True).encode())
    if any("{kit}" in part for g in gates for part in g.get("command", [])):  # a check the kit runs is the kit's program too: change that and its verdicts are stale
        seal.update(kit_seal())
    for part in locked(project, cfg) if lock is None else lock:
        seal.update(part)
    return seal.hexdigest()[:16]


KIT_HASHED = {}  # the kit's files -> (their modification times and sizes, their hash)


def kit_seal():
    """What the kit's programs hold, as one piece of a fingerprint. Read again only when a file's time or size changes."""
    files = sorted(f for f in KIT.glob("*.py") if f.is_file())
    stamp = tuple((f.name, f.stat().st_mtime_ns, f.stat().st_size) for f in files)
    if KIT_HASHED.get("kit", (None, None))[0] != stamp:
        seal = hashlib.sha256()
        for f in files:
            seal.update(f.name.encode() + b"\0" + hashlib.sha256(f.read_bytes()).digest())
        KIT_HASHED["kit"] = (stamp, b"kit" + seal.digest())
    return KIT_HASHED["kit"][1]


def sealed(project, cfg):
    """The checks, each with the fingerprint its verdicts carry: that check alone and the locked files. So adding a check,
    or rewording one, leaves the other checks' verdicts standing."""
    gates = gates_of(cfg)
    lock = locked(project, cfg) if gates else []  # read once for all the checks
    return [{**g, "fp": fingerprint(project, cfg, [{k: v for k, v in g.items() if k != "timeout_min"}], lock)} for g in gates]  # a longer time limit asks the same question


def public_config(project):
    cfg = config(project)
    cfg["direction"] = cfg["direction"] if isinstance(cfg.get("direction"), str) else ""
    cfg["loop"] = clean_loop(cfg.get("loop"), strict=False)
    cfg["problem"] = config_problem(project)
    cfg["checks"], cfg["fingerprint"] = sealed(project, cfg), fingerprint(project, cfg)
    cfg.pop("gates", None)  # the name an older project.json gives the list
    cfg["artifact"] = str(cfg.get("artifact") or "").strip()[:600]
    cfg["lock"] = [str(x)[:200] for x in cfg["lock"][:50] if isinstance(x, str)] if isinstance(cfg.get("lock"), list) else []
    return cfg


def project_ids():
    on_disk = {p.name for p in PROJECTS.iterdir() if p.is_dir()} if PROJECTS.exists() else set()
    with LOCK:  # deleting a project's folder removes the project; forget what was cached for it
        for gone in set(EVENTS) - on_disk:
            del EVENTS[gone]
            IDS.pop(gone, None)
    return sorted(on_disk)


def ingest(data):
    project, type = check_name(data.get("project")), data.get("type")
    if not (PROJECTS / project).is_dir():  # a mistyped name must not quietly start a second project
        raise ValueError("no such project")
    if type not in TYPES:
        raise ValueError("type must be one of: " + ", ".join(TYPES))
    event = {"type": type, "text": str(data.get("text") or "").strip()[:2000]}
    for k, limit in STRINGS.items():
        if data.get(k) is not None:
            event[k] = str(data[k])[:limit]
    if data.get("data") is not None:  # the loop's own details about a round
        try:
            if not isinstance(data["data"], dict) or len(json.dumps(data["data"], allow_nan=False)) > 4000:
                raise ValueError
        except ValueError:
            raise ValueError("data must be a JSON object under 4 kB")
        if not isinstance(data["data"].get("frame", ""), str) or not isinstance(data["data"].get("cwd", ""), str):
            raise ValueError("data.frame and data.cwd must be text")
        event["data"] = data["data"]

    if type == "message":
        message = data.get("text")
        author = data.get("agent")
        if not isinstance(message, str) or not 1 <= len(message.strip()) <= 2000:
            raise ValueError("a board message needs 1 to 2000 characters")
        if not isinstance(author, str) or not 1 <= len(author.strip()) <= 80:
            raise ValueError("a board message needs an author of 1 to 80 characters")
        event = {"type": type, "agent": author.strip(), "text": message.strip()}
    elif type == "note":
        if not event.get("key") or not event.get("body"):
            raise ValueError("a note needs a key (which round) and a body (what the round printed at its end)")
    elif type == "research" and data.get("source") == "gate":  # one check's verdict on what a thread claims ("gate" is the word kept on disk); nothing else about it changes
        cfg = config(project)
        if not data.get("secret") or not hmac.compare_digest(str(data["secret"]).encode(), secret().encode()):
            raise ValueError("a check's verdict is recorded by the loop that ran the check, with the key in the work folder's .hades/key")
        if not event.get("id") or data.get("verdict") not in GATE_VERDICTS or not any(g["name"] == data.get("gate") for g in gates_of(cfg)) or not data.get("fp"):
            raise ValueError("a check's verdict needs the claim's id, one of the project's checks by name in \"gate\", the fp it ran under, and verdict one of: " + ", ".join(GATE_VERDICTS))
        # Stamped with what it ran under, so it stops counting when the checks or the locked files change. One that ran
        # under an earlier version (they changed while it ran) is refused: the check is still due, and runs again.
        seal = next(g["fp"] for g in sealed(project, cfg) if g["name"] == data["gate"])
        if data["fp"] != seal:
            raise ValueError("the checks or the locked files changed while this check ran; it is still due and will run again")
        # "checked" and "digest" say what it ran on: the artifact's path and what that file held when it was claimed.
        # If the file holds something else by now, the check did not run on what was claimed, whatever it said.
        claim = next((n for n in research(project) if n["id"] == event["id"]), None)
        if claim and claim.get("digest") and data["verdict"] != "error" and artifact_hash(moved(claim.get("folder")), claim.get("artifact")) != claim["digest"]:
            data = {**data, "verdict": "error", "detail": "the artifact changed after it was claimed, so the check did not run on what was claimed: claim it again"}
        event = {"type": type, "id": event["id"], "gate": data["gate"], "verdict": data["verdict"], "detail": str(data.get("detail") or "")[-4000:],
                 "checked": str(data.get("checked") or "")[:300], **({"digest": str(data["digest"])[:40]} if data.get("digest") else {}), "fp": seal, "source": "gate"}
    elif type == "research" and data.get("source") == "you" and any(k in data for k in ("priority", "status", "score")) and "text" not in data:
        # the person's mark alone (first in the queue, dropped, reopened, a score): the claim and its history stay as they were
        if not event.get("id") or ("priority" in data and not isinstance(data["priority"], bool)) \
                or ("status" in data and data["status"] not in ("open", "superseded", "contradicted")) \
                or ("score" in data and (isinstance(data["score"], bool) or data["score"] not in (1, 2, 3, 4, 5))):
            raise ValueError("a change to a lead or claim needs its id, and priority true or false, score 1 to 5, or status open (reopen), superseded (drop) or contradicted (rule out)")
        event = {"type": type, "id": event["id"], **{k: data[k] for k in ("priority", "status", "score") if k in data}, "source": "you"}
    elif type == "research":
        if "verdict" in data or "gate" in data:
            raise ValueError("a check's verdict is recorded by the loop when it runs the check; it is not something to report")
        if data.get("source") == "you" and data.get("priority") is not None:  # an agent copying the mark back changes nothing
            if not isinstance(data["priority"], bool):
                raise ValueError("priority must be true or false")
            event["priority"] = data["priority"]
        if data.get("status") not in RESEARCH_STATES:
            raise ValueError("research status must be one of: " + ", ".join(RESEARCH_STATES))
        if not event["text"]:
            raise ValueError("research needs a short claim in text")
        if data.get("score") is not None:  # how many rounds a lead is worth
            if data["score"] not in (1, 2, 3, 4, 5) or isinstance(data["score"], bool):
                raise ValueError("score must be a whole number from 1 to 5")
            event["score"] = data["score"]
        if data.get("artifact") is not None:  # what the checks are run on; naming one asks for them again
            event["artifact"] = " ".join(str(data["artifact"]).split())[:300]
        for field, limit in (("found_in", 300), ("folder", 500)):  # the lead a claim came from; the folder its artifact is in
            if data.get(field) is not None:
                event[field] = str(data[field])[:limit]
        for field in ("next", "conditions", "doubt"):  # doubt: why a round ruled a lead out, while a second round is still to look
            if field in data:
                event[field] = str(data[field] or "")[:2000]
        if event.get("artifact"):  # what the file holds now: a verdict counts only for these contents (the server's to say, not the caller's)
            folder = event.get("folder") or (next((e["folder"] for e in reversed(load(project)) if e.get("type") == "research" and e.get("id") == event.get("id")
                                                   and e.get("folder")), None) if event.get("id") else None)
            digest = artifact_hash(moved(folder), event["artifact"])
            if digest:
                event["digest"] = digest
    elif type == "activity" and not event["text"]:
        raise ValueError("text is required")

    with LOCK:
        events = load(project)
        if type in KEYED:
            if "id" not in event:
                n = len(events) + 1
                while (type, f"{'k' if type == 'research' else 'q'}{n}") in IDS[project]:
                    n += 1
                event["id"] = f"{'k' if type == 'research' else 'q'}{n}"
            known = (type, event["id"]) in IDS[project]
            if not known and ("text" not in event or (not event["text"] and data.get("id") is not None)):
                raise ValueError(f'no {"lead or claim" if type == "research" else "assumption"} has the id {str(data.get("id"))[:80]}')
            if not known and not event["text"]:
                raise ValueError("text is required")
        event = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), **event}
        with open(PROJECTS / project / "events.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")
        events.append(event)
        if type in KEYED:
            IDS[project].add((type, event["id"]))
    if type == "note":
        from_handoff(project, event)  # the agent only writes its handoff; the record is kept from it here
    if type == "research" and event.get("source") == "gate" and event["verdict"] == "passed":
        variants(project, event["id"])  # if that confirmed it: where one fault is, the same mistake may be again
    return event


HANDOFF = re.compile(r"^[ \t]*(?:[-*][ \t]+)?(?:#+[ \t]*)?(?:\*\*|__)?[ \t]*handoff[ \t]*(?:\*\*|__)?[ \t]*(?::|$)", re.I | re.M)
LABEL = re.compile(r"^\s*(?:[-*]\s+)?(?:#+\s*)?(?:\*\*|__)?\s*(handoff|results?|ruled[ -]out|decisions?(?:\s+needed)?|assum(?:ed|ptions?)|leads?|next)"
                   r"\s*(?:\*\*|__)?\s*(?::\s*(?:\*\*|__)?\s*(.*))?$", re.I)
BULLET = re.compile(r"^\s*(?:[-*+\u2022]|\d+[.)])\s+")
CHECK_TAG = re.compile(r"\s*\[check:\s*([^\]]+)\]", re.I)
TAG_THEN = re.compile(r"(\[(?:check|score):[^\]]*\])\s*;\s*(?=\S)", re.I)  # a tag, a semicolon, and more: the next item on the same line
SCORE_TAG = re.compile(r"\s*\[score:\s*([1-5])\s*\]", re.I)


# "none", and "none new this round - re-read parse.c ...": a round saying it has nothing for that label. "None of the checks hold" is an item.
NONE = re.compile(r"^\s*(?:none|nothing)(?:\s+(?:new|more|further|found|left|this round|to report)\b.*|\s*(?:[-\u2013\u2014:;.,(].*)?)$", re.I)


def plain(text):
    """Text as compared for duplicates: lower case, one space, no trailing punctuation."""
    return re.sub(r"\s+", " ", text).strip().lower().rstrip(".!?,;: ")


def handoff_items(block):
    """{"results": [...], "ruled out": [...], "decision": [...], "leads": [...], "next": [...]} from a handoff, forgiving
    about bold, bullets, headings, plurals and "none". Lines come back whole, tags and all; the caller reads the tags."""
    found, label = {"results": [], "ruled out": [], "decision": [], "leads": [], "next": []}, None
    for line in block.splitlines():
        m = LABEL.match(line)
        if m:
            name = m.group(1).lower().replace("-", " ")
            label = "results" if name.startswith("result") else "decision" if name.startswith(("decision", "assum")) else "leads" if name.startswith("lead") \
                else name if name in ("ruled out", "next") else None
            line = m.group(2) or ""
        if label is None or not line.strip():
            continue
        items, bullet = found[label], BULLET.match(line)
        text = BULLET.sub("", line).replace("**", "").strip()
        if items and not bullet and not m and line[:1].isspace():  # an indented line carries on the item above it
            items[-1] += " " + text
        else:
            items.append(text)
    for label in ("results", "leads"):  # two on one line, each closed by its own tag: "... [score: 2]; ... [score: 1]"
        found[label] = [part for x in found[label] for part in TAG_THEN.sub(lambda m: m.group(1) + "\n", x).split("\n")]
    return {k: [x[:2000] for x in v if plain(x) not in ("", "n/a", "-") and not NONE.match(x)][:8] for k, v in found.items()}


def from_handoff(project, note):
    """Keep what a round reported in its handoff: a thread per result, ruled-out approach and lead, and each thing it assumed in the person's place. A round note without a Handoff marker records
    nothing, and says so in the log."""
    body = note.get("body") or note.get("text") or ""
    # A harness that echoes its prompt prints the template too ("Handoff: <what you did ...>"); that is not a handoff.
    marks = [m for m in HANDOFF.finditer(body) if not body[m.end():m.end() + 3].lstrip().startswith("<")]
    agent, data = note.get("agent"), note.get("data") if isinstance(note.get("data"), dict) else {}
    if not marks:
        ingest({"project": project, "type": "activity", "agent": agent, "text": "A round ended without a Handoff block: nothing was recorded from it"})
        return
    block = body[marks[-1].start():].strip()
    seen = {plain(n.get("text") or ""): n["id"] for n in research(project)}
    parts = handoff_items(block)
    asked = {plain(q.get("text") or "") for q in merged(load(project), "question").values() if not q.get("answer")}
    for line in parts["decision"]:  # what the round assumed in the person's place: in force until they say otherwise
        if plain(line) not in asked:
            asked.add(plain(line))
            ingest({"project": project, "type": "question", "text": line[:2000], "agent": agent, "origin": "handoff"})
    # Whatever is still work can be settled by name: an open lead, a claim that did not pass a check (the round may claim it
    # again with a repaired artifact, or rule it out), and a claim the person marked. A round cannot rule out what the
    # checks confirmed. It can take a confirmed claim further (one fault chained with another, an input that now reaches
    # code execution): that is a new claim, which names the one it takes further and has to pass every check itself.
    waiting = {n["id"]: n for n in research(project) if n["lead"] or n["state"] in ("error", "checking", "not_checked") or (n["state"] == "failed" and n["checks"][n["at"]].get("verdict") != "known")}
    further = {n["id"]: n for n in research(project) if n["state"] == "confirmed" and n["bucket"] == "confirmed"}
    where = {"folder": data["cwd"]} if isinstance(data.get("cwd"), str) and data["cwd"] else {}  # where the round's artifacts are
    for section, status in (("results", "supported"), ("ruled out", "contradicted"), ("leads", "open")):
        for line in parts[section]:
            label = section
            # Tags first, in any order, and only then the length limit, so a long line never loses what it named.
            named_artifact, worth = CHECK_TAG.search(line), SCORE_TAG.search(line)
            line = SCORE_TAG.sub("", CHECK_TAG.sub("", line)).strip()
            artifact = {"artifact": named_artifact.group(1).strip()} if label == "results" and named_artifact and named_artifact.group(1).strip() else {}
            if artifact and where:  # "omp-3/x.json", written from inside omp-3: the file is x.json there. Four real claims in one run were refused for this
                folder, given = Path(moved(where["folder"])), artifact["artifact"].replace("\\", "/")
                if not os.path.isabs(given) and given.startswith(folder.name + "/") and not (folder / given).exists() and (folder / given[len(folder.name) + 1:]).is_file():
                    artifact = {"artifact": given[len(folder.name) + 1:]}
            text = line[:400]
            if not text:
                continue
            extra = {"score": min(4, int(worth.group(1)))} if worth and label == "leads" else {}  # 5 is the person's to give
            # A line that starts with a waiting thread's id, as [id], settles that thread in place, so it leaves the work
            # list: a result makes it a claim, a ruled-out line closes it with the reason. An id elsewhere in the line is prose.
            first = re.match(r"\s*\[([\w.-]+)\]\s*:?\s*", text)
            if label == "leads":
                # A Leads line that starts with a queued lead's id says how much that lead is worth, and where to begin on it. It is the
                # same lead, not a new one: in the first real runs 17 of 55 leads that rounds wrote restated one already queued.
                again = waiting.get(first.group(1)) if first else None
                if again and again.get("status") == "open" and again["lead"]:
                    said = text[first.end():].strip()
                    if extra or said:
                        ingest({"project": project, "type": "research", "id": again["id"], "text": again.get("text", ""), "agent": agent, "status": "open", **extra,
                                **({"next": said[:2000]} if said and plain(said) != plain(again.get("next") or "") else {})})
                    continue
                first = None
            base = further.get(first.group(1)) if first and label == "results" and first.group(1) not in waiting else None
            if base:
                said = text[first.end():].strip() or text
                same = (artifact.get("artifact") or base.get("artifact") or "") == (base.get("artifact") or "") and (not base.get("digest") or  # a claim from before hashes were kept: by its path
                    artifact_hash(moved(where.get("folder") or base.get("folder")), base.get("artifact")) == base["digest"])
                if not same:  # the confirmed claim stays as it is; the new one is checked from the start
                    ingest({"project": project, "type": "research", "status": "supported", "text": said, "agent": agent, "origin": "handoff", "further": base["id"],
                            "artifact": artifact.get("artifact") or base.get("artifact") or "", **(where or ({"folder": base["folder"]} if base.get("folder") else {}))})
                continue
            named = waiting.pop(first.group(1), None) if first else None
            if named:
                said = text[first.end():].strip() or text
                if label == "ruled out":
                    # One round's word that nothing is there. With the project's second look on, a lead is not closed by the first: the
                    # reason is kept on it, out of the next round's brief, and it is queued for one more round. The second closes it.
                    if named.get("status") == "open" and not named.get("doubt") and second_look(project):
                        ingest({"project": project, "type": "research", "id": named["id"], "text": named.get("text", ""), "agent": agent, "status": "open", "doubt": said[:2000]})
                        continue
                    first = f' | An earlier round{" (" + doubter(named) + ")" if doubter(named) else ""} had ruled it out too: {named["doubt"]}' if named.get("status") == "open" and named.get("doubt") else ""
                    ingest({"project": project, "type": "research", "id": named["id"], "text": named.get("text", ""), "agent": agent, "status": "contradicted", "conditions": (said + first)[:2000]})
                    continue
                # Claimed, or claimed again: every check is still to come, on the artifact it names now (or the one it had).
                # A lead was a place to look, so the claim's own words replace it; a claim keeps its words and gains a note.
                was_lead = named.get("status") == "open"
                ingest({"project": project, "type": "research", "id": named["id"], "agent": agent, "status": "supported", **extra, **where,
                        "artifact": artifact.get("artifact") or named.get("artifact") or "",
                        **({"text": said, "found_in": named.get("text", "")[:300]} if was_lead else {"text": named.get("text", ""), "body": said})})
                continue
            if plain(text) in seen:
                same = next((n for n in research(project) if n["id"] == seen[plain(text)]), None) if artifact else None
                if same and same.get("status") not in ("contradicted", "superseded") and same["state"] != "confirmed":  # the same claim, now with something to check
                    ingest({"project": project, "type": "research", "id": same["id"], "text": same.get("text", ""), "agent": agent,
                            "status": same.get("status") or status, **artifact, **where})
                continue
            made = ingest({"project": project, "type": "research", "status": status, "text": text, "agent": agent, "origin": "handoff",
                           **extra, **artifact, **(where if label == "results" else {})})
            seen[plain(text)] = made["id"]
    # The round was offered one lead (its id kept as "frame" in the round's data on disk). If it worked that lead and left
    # it open, it says so by starting Next with the lead's id, and that line is where the next round on the lead starts.
    given = data.get("frame") if isinstance(data.get("frame"), str) else None
    step = parts["next"][0] if parts["next"] else ""
    still = next((n for n in research(project) if n["id"] == given and n["lead"]), None) if given and f"[{given}]" in step else None
    step = step.replace(f"[{given}]", "", 1).lstrip(" :").strip()[:2000] if still else ""
    if step and plain(step) != plain(still.get("next") or ""):
        ingest({"project": project, "type": "research", "id": still["id"], "text": still.get("text", ""), "agent": agent, "status": still.get("status") or "open", "next": step})


def add_leads(data):
    """Queue leads, many at once: {"project", "leads": ["text", {"text", "score", "next"}, ...]}.
    Each becomes an open thread the loop will take in turn. One that repeats an existing thread is skipped."""
    project, given = check_name(data.get("project")), data.get("leads")
    if not isinstance(given, list) or not 0 < len(given) <= 500:
        raise ValueError("leads must be a list of 1 to 500 entries")
    seen, added = {plain(n.get("text") or "") for n in research(project)}, []
    for one in given:
        one = {"text": one} if isinstance(one, str) else one
        if not isinstance(one, dict) or not str(one.get("text") or "").strip():
            raise ValueError("each lead needs text: where to look, in a line")
        if plain(str(one["text"])) in seen:
            continue
        seen.add(plain(str(one["text"])))
        added.append(ingest({"project": project, "type": "research", "status": "open", "origin": "queue", "agent": data.get("agent"),
                             **{k: one[k] for k in ("text", "score", "next") if one.get(k) is not None}})["id"])
    return {"added": added, "skipped": len(given) - len(added)}


def working(project):
    """The agents with a loop running on this project now."""
    with LOCK:
        mine = {a for (p, a), r in RUNNING.items() if p == project and r["proc"].poll() is None}
    return mine | {a for a in worked(project) if a not in mine and orphan(project, a)}


def gates_pending(project, agent=""):
    """What the loop should run next: for each live claim, the first check it has no current verdict from, the person's
    marks first, then the claim with the most checks behind it, then the oldest. A claim that did not pass a check waits there until it is claimed again.
    With several loops side by side, each runs the checks on its own agent's claims, so no check is run twice."""
    live = working(project)
    others, first = live - {agent}, min(live | {agent})  # a claim whose own loop is gone falls to one loop, not to all of them
    cfg = config(check_name(project))
    gates = {g["name"]: g for g in sealed(project, cfg)}
    threads = research(project)
    secret()  # the loop asks this before it runs a check, so the key it will send the verdict with is there by then
    due = [n for n in threads if (n["state"] == "checking" or n.get("extra")) and n.get("status") not in ("contradicted", "superseded") and n.get("agent") not in others
           and (n.get("agent") == agent or n.get("agent") in live or agent == first)]
    out = []
    # Nearest to confirmed first: finishing one claim is worth more than starting on three. Extra checks come after all of it.
    for n in sorted(due, key=lambda n: (bool(n.get("extra")), -n["priority"], -n["standing"], n["born"])):
        gate = gates[n["at"] or n["extra"]]
        out.append({"id": n["id"], "artifact": n.get("artifact") or "", "text": n.get("text", ""), "check": gate["name"], "timeout_min": gate["timeout_min"],
                    "fp": gate["fp"], "cwd": n.get("folder") or "", "digest": n.get("digest") or "",  # the question it runs under, where its artifact is, and what it held
                    **({"command": [fill(part, project) for part in gate["command"]]} if "command" in gate else
                       {"brief": refuter_brief(n, gate), "kind": "refute", **other_harness(gate)})})
    return {"pending": out}


def refuter_brief(n, gate):
    """What a refuter round is given: the claim, its artifact, the check's own words, and the verdict to end with."""
    return "\n".join([
        f'THE CLAIM [{n["id"]}]: {n.get("text", "")}',
        *([n["body"][:1500]] if n.get("body") else []),
        f'Its artifact, in your working folder: {n["artifact"]}' if n.get("artifact") else "It named no artifact.",
        "",
        f'YOUR JOB ({gate["name"]}): {gate["refute"]}',
        "End with exactly one of these lines:",
        "Verdict: refuted - <the concrete evidence>",
        "Verdict: known - <the earlier source you opened, and what in it matches>",
        "Verdict: stands - <what you tried and where you looked>"]) + "\n"


def other_harness(gate):
    """The command of the recipe a check asks to run on, or why it cannot: {"harness": [...]}, {"problem": "..."} or {}."""
    if "recipe" not in gate:
        return {}
    recipe = recipes().get(gate["recipe"])
    return {"harness": resolve_program(recipe["command"])} if recipe else {"problem": f'the check names the recipe "{gate["recipe"]}", which is not in launchers.json'}


def assess(n, gates):
    """Where a claim stands against the checks: how many it is through in order ("standing"), and what is stopping it.
    Only the required checks can stop it. Once it is through those it is confirmed, and "extra" names the extra check
    still due on it; whatever that says, it stays confirmed."""
    if not any(required(g) for g in gates) or n.get("status") != "supported":  # a lead or a dead end is not a claim; with no required check nothing is confirmed
        return {"standing": 0, "state": None, "at": None, "extra": None}
    for count, gate in enumerate(gates):
        got = (n.get("checks") or {}).get(gate["name"])
        again = not got or not got.get("live")  # never run, or run on a different question or artifact
        again = again or got.get("verdict") == "error" and (got.get("tries") or 1) < GATE_TRIES  # a timeout or a harness hiccup is not the claim's fault: it runs again
        if not required(gate):
            if again and not ("command" in gate and not n.get("artifact")):  # an extra command has nothing to run on without an artifact
                return {"standing": count, "state": "confirmed", "at": None, "extra": gate["name"]}
            continue
        if "command" in gate and not n.get("artifact"):  # a command has to be run on something; a refuter can work from the claim
            return {"standing": count, "state": "not_checked", "at": gate["name"], "extra": None}
        if again:
            return {"standing": count, "state": "checking", "at": gate["name"], "extra": None}
        if got.get("verdict") != "passed":
            return {"standing": count, "state": "failed" if got.get("verdict") in ("failed", "known") else "error", "at": gate["name"], "extra": None}
    return {"standing": len(gates), "state": "confirmed", "at": None, "extra": None}


def extras(n, gates):
    """What the extra checks have said about a confirmed claim, in a few words. They add to it; none of them decides it."""
    said = [f'{g["name"]} {"passed" if got["verdict"] == "passed" else "could not run" if got["verdict"] == "error" else "said no"}'
            for g in gates if g.get("required") is False for got in [(n.get("checks") or {}).get(g["name"])] if got and got.get("live")]
    return f' (extra checks: {", ".join(said)})' if said else ""


def queue(claims):
    """The leads the loop will take, in order: the person's marks first, then the highest score, then the oldest.
    A lead that is out of rounds is not in it. One that a round ruled out once and that is due a second look is."""
    return sorted((n for n in claims if n["lead"] and not n["stalled"]), key=lambda n: (-n["priority"], -(n["budget"] - bool(n.get("doubt"))), n["born"]))  # by score: a second look's extra round does not move it up


def weight(got):
    """How much a reproduced fault is, 0 to 4, from the line reproduces printed and the sanitizer's own word on the access:
    4 the target started the planted program, 3 a write to memory it should not reach or a file it should not be able to
    make, 2 a read of such memory or such a file, 1 anything else a program saw (a crash on a null pointer, a stack that
    ran out, undefined behaviour, a program with no sanitizer dying of a fault signal, what an entry judged), 0 when no
    verdict that still counts says. It orders what is confirmed; it does not decide what is."""
    detail = (got.get("detail") or "") if got.get("verdict") == "passed" and got.get("live") else ""
    seen = SHOWN.search(detail)
    if not seen:
        return 0
    for step, worth in (("code execution", 4), ("file write", 3), ("file read", 2)):  # each shown by what only the target could have done
        if seen.group(1).startswith(step + " through "):
            return worth
    said = access(detail)
    if "zero page" in said or not said:
        return 1
    return 3 if said.startswith("a write") else 2


def merged(events, type):
    """Latest state of each thing of this type, keyed by id (or by key). "_i" is where it last changed."""
    out = {}
    for i, e in enumerate(events):
        if e["type"] == type:
            k = e.get("id") or e.get("key") or f"_{i}"
            # "asker" is whoever opened it: a later answer from the other side must not change whose question it is
            out[k] = {**out.get(k, {}), **e, "_i": i, "asker": out.get(k, {}).get("asker") or ("you" if e.get("source") == "you" else "agent")}
    return out


THREAD_KEYS = ("ts", "agent", "source", "text", "status", "body", "conditions", "next", "priority",
               "origin", "artifact", "score", "gate", "verdict", "detail", "checked", "found_in", "further", "doubt")
VERDICT_KEYS = ("verdict", "detail", "checked", "digest", "fp", "ts")
MARK_KEYS = ("priority", "status", "score")
STARTED = re.compile(r"(?:Round|Iteration) \d+ started")
SWEEP = re.compile(r"^\S+: [\d,]+ lines$")  # a lead the sweep queued: one of the target's own files
SUB_STARTED = re.compile(r"Subagent \S+ started")  # a coordinator's subagent: a model round like any other, started inside a round


def research(project, query=""):
    """Current research threads with their attributed update history. A thread is a lead (a place to look) until a round
    settles it; then it is a claim, or ruled out. Each comes back with where it stands: against the checks ("standing",
    "state", "at", and each check's verdict in "checks") and as work ("lead", "attempts", "budget", "stalled")."""
    cfg = config(check_name(project))
    gates = sealed(project, cfg)
    nodes, attempts, refunded = {}, {}, set()
    for i, e in enumerate(load(project)):
        if e["type"] == "activity" and isinstance(e.get("data"), dict) and isinstance(e["data"].get("frame"), str) and (STARTED.match(e.get("text") or "") or SUB_STARTED.match(e.get("text") or "")):
            # A round is spent on its lead ("frame" in the round's data on disk) when it starts, so one that crashes, times out or prints nothing still counts.
            # So is a subagent its coordinator started on a lead, which the coordinator named when it started it.
            attempts[e["data"]["frame"]] = attempts.get(e["data"]["frame"], 0) + 1
        if e["type"] == "note" and isinstance(e.get("data"), dict) and isinstance(e["data"].get("frame"), str):
            # The lead was offered, not assigned. A round whose handoff never names it went somewhere else, so it is not spent.
            # That is given back once. A lead declined a second time is counted, or it sits at the head of the queue for good: in the
            # first real runs three such leads took seven offers between them. A round that left no handoff at all (it printed
            # nothing a note could be read from) did not work the lead either, and one such round had used up a whole file's only round.
            offered, said = e["data"]["frame"], e.get("body") or ""
            if (not HANDOFF.search(said) or f"[{offered}]" not in said) and attempts.get(offered) and offered not in refunded:
                attempts[offered] -= 1
                refunded.add(offered)
        if e["type"] == "research" and e.get("id"):
            old = nodes.get(e["id"], {})
            update = {k: e[k] for k in THREAD_KEYS if k in e and k not in ("detail", "body")}  # what happened; the check's output and the reasoning stay where they are kept once
            if e.get("source") == "gate":  # a check's verdict changes only that
                if old:
                    before = old.get("checks", {}).get(e.get("gate")) or {}
                    again = before.get("verdict") == "error" and all(before.get(k) == e.get(k) for k in ("fp", "checked", "digest"))
                    nodes[e["id"]] = {**old, "history": [*old["history"], update], "checks": {**old.get("checks", {}), e.get("gate"): {
                        **{k: e.get(k) for k in VERDICT_KEYS}, "tries": (before.get("tries", 1) if again else 0) + 1 if e.get("verdict") == "error" else 0}}}
                continue
            if e.get("source") == "you" and "text" not in e:  # the person's mark or status change alone: it changes only that, and does not make the thread look recently worked on
                if old:
                    nodes[e["id"]] = {**old, **{k: e[k] for k in MARK_KEYS if k in e}, "history": [*old["history"], update]}
                    if e.get("priority") is True:
                        attempts[e["id"]] = 0  # the person's mark puts it at the front with its rounds to spend again
                continue
            # Claimed again with another artifact (another path, or the same path holding something else), reworded, or claimed again
            # after a check said no: a different claim, so every check is still to come. Saying the same thing about the same artifact changes nothing.
            fresh = ("artifact" in e and ((e["artifact"] or "") != (old.get("artifact") or "") or e.get("digest") != old.get("digest")
                                          or any(g.get("verdict") != "passed" for g in old.get("checks", {}).values()))
                     or bool(e.get("text") and old.get("text") and plain(e["text"]) != plain(old["text"])))
            kept = {k: v for k, v in old.items() if not (k == "checks" and fresh) and not (k == "digest" and "artifact" in e)}  # the digest is the latest artifact's
            nodes[e["id"]] = {**kept, **e, "_i": i, "born": old.get("born", i), "history": [*old.get("history", []), update]}
    out = list(nodes.values())
    for n in out:
        n["priority"] = bool(n.get("priority"))
        if n.get("folder"):
            n["folder"] = moved(n["folder"])
        for g in gates:  # whether each verdict still counts: run under these checks and locked files, on this artifact as it was claimed
            got = (n.get("checks") or {}).get(g["name"])
            if got:
                got["live"] = got.get("fp") == g["fp"] and (got.get("checked") or "") == (n.get("artifact") or "") and (got.get("digest") or "") == (n.get("digest") or "")
        n.update(assess(n, gates))
        # A lead ruled out once, with a second look due, has one round more than its score: a file from the sweep has a score of 1.
        n["attempts"], n["budget"] = attempts.get(n["id"], 0), (n["score"] if isinstance(n.get("score"), int) else 3) + bool(n.get("doubt"))
        settled = n.get("status") in ("contradicted", "superseded")
        known = n["state"] == "failed" and ((n.get("checks") or {}).get(n["at"]) or {}).get("verdict") == "known"  # nothing a round can repair
        # A claim that did not pass a check is not queued: in the real runs every round sent back to one only agreed with the check.
        # It stays in the brief, where any round may repair it; the person's mark is what gives it a round of its own.
        n["lead"] = not settled and (n.get("status") == "open" or (n["priority"] and (n["state"] == "not_checked" or (n["state"] == "failed" and not known))))
        n["stalled"] = n["lead"] and n["attempts"] >= n["budget"]
        # How much stands behind a confirmed claim: the extra checks it also passed. A model's opinion of how much it matters is not counted.
        n["beyond"] = sum(1 for g in gates if g.get("required") is False and ((n.get("checks") or {}).get(g["name"]) or {}).get("live")
                          and n["checks"][g["name"]]["verdict"] == "passed") if n["state"] == "confirmed" else 0
        # What the fault was, as the check that replayed it printed: a confirmed write comes before a read, and a read before a crash
        # on a null pointer. Read from the check's output, never from what a round said of it.
        n["weight"] = weight(((n.get("checks") or {}).get("reproduces") or {})) if n["state"] == "confirmed" else 0
        # The one group each thread is in, said once, here.
        n["bucket"] = ({"confirmed": "confirmed", "failed": "not_passed", "error": "not_passed", "checking": "checking"}.get(n["state"], "not_checked") if n.get("status") == "supported"
                       else "ruled_out" if n.get("status") == "contradicted" else "dropped" if settled else "out_of_rounds" if n["stalled"] else "queued")
    # A confirmed claim that another confirmed claim takes further is shown as dropped, taken further as that one. It is read
    # from the verdicts, not written down, so it is undone if the newer claim's verdicts stop counting.
    standing = {n["id"]: n for n in out if n["bucket"] == "confirmed"}
    for n in list(standing.values()):
        old = standing.get(n.get("further"))
        if old and not n["extra"] and n["beyond"] >= old["beyond"]:  # not by one that passed fewer extra checks, or whose extra checks are still due
            old.update(status="superseded", bucket="dropped", taken_further=n["id"])
    order = {n["id"]: i + 1 for i, n in enumerate(queue(out))}
    on = rounds_on(project)
    for n in out:
        n["place"], n["working"] = order.get(n["id"]), on.get(n["id"])
        if n["working"] and n["bucket"] == "out_of_rounds":  # its last round is running: it is being worked, not out of rounds yet
            n["bucket"] = "queued"
    if query:
        q = query.lower()
        out = [n for n in out if q in " ".join(str(n.get(k) or "") for k in ("id", "text", "body", "conditions", "next")).lower()]
    out.sort(key=lambda n: (n["priority"], n["_i"]), reverse=True)  # what the person marked first, then the most recently worked on
    for n in out:
        n.pop("_i", None)
    return out


def prose(body):
    """A handoff without the lines the record already holds as threads and assumptions: what the round did and saw, and its Next line."""
    told, keep = [], True  # a handoff in no known shape: its opening lines are shown
    for row in body.splitlines():
        m = LABEL.match(row)
        if m:
            keep = m.group(1).lower() in ("handoff", "next")
        if keep and row.strip():
            told.append(row)
    return "\n".join(told)


def thread_lines(n):
    """One lead as a fresh round should see it: what it is, and its next test."""
    return [f'- [{n["id"]}] {n.get("text", "")}', *([f'  Next test: {n["next"][:300]}'] if n.get("next") else [])]


def steering(cfg, events):
    """What the person has said that every round must follow: their standing direction."""
    out, direction = [], cfg.get("direction")
    if isinstance(direction, str) and direction.strip():
        out += ["THE PERSON'S CURRENT DIRECTION (it outranks your own choice of next step; follow it until they change it)", direction.strip(), ""]
    return out


def hold(project):
    """Why the loop should not work on this project right now, or None if it should. loop.py asks before every round."""
    return config_problem(project) or ("paused by the person" if config(project).get("paused") else None)


# ---------- launching agents from the server ----------
# Off unless launchers.json exists. That file lists named recipes, each an exact harness command, and is only ever
# written by hand. The page can start and stop those recipes; it can never supply a command.

LAUNCH_FILE = ROOT / "launchers.json"


def kept(project, agent, name):
    """Where Hades keeps a file of its own about a loop (its terminal log, its process id): beside the work folders,
    not in the one the agent works in, where a round finds it and takes it for part of the task."""
    return WORK / ".hades" / "loops" / project / agent / name
RUNNING = {}  # (project, agent) -> {"proc", "recipe", "started", "ended"}: the loops this server started
MAX_RUNNING = 8  # across every project


def launcher_file():
    """(usable recipes, a plain sentence on what in launchers.json could not be used or ""). Read on every call, so an edit to
    the harness takes effect at the next launch without a restart."""
    try:
        data = json.loads(LAUNCH_FILE.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}, ""
    except (OSError, ValueError) as e:
        return {}, f"launchers.json could not be read: {e}"
    if not isinstance(data, dict):
        return {}, "launchers.json must be a JSON object that maps recipe names to recipes."
    ok = lambda v: isinstance(v, dict) and isinstance(v.get("command"), list) and v["command"] and all(isinstance(x, str) for x in v["command"])
    good = {k: v for k, v in data.items() if NAME.match(str(k)) and ok(v)}
    dropped = [str(k)[:40] for k in data if k not in good]
    return good, ("Skipped in launchers.json (each recipe needs a simple name and a non-empty \"command\" list of strings): " + ", ".join(dropped) + ".") if dropped else ""


def recipes():
    return launcher_file()[0]


MODEL = re.compile(r"^[\w.:\-\[\]/@]{1,80}$")
is_claude = lambda command: Path(command[0]).name.lower() in ("claude", "claude.exe", "claude.cmd")


def model_flag(command):
    """Where the model is named in a command: (index of the value, "--model=" if it is joined, else ""), or None."""
    for i, x in enumerate(command):
        if x.startswith("--model="):
            return i, "--model="
        # "python3 -m module" names a module, not a model
        if (x == "--model" or (x == "-m" and not (i == 1 and Path(command[0]).name.lower().startswith("python")))) and i + 1 < len(command):
            return i + 1, ""
    return None


LOOP_DEFAULTS = {"rounds": 4, "timeout_min": 0, "keep_background": False, "workers": 1, "subagents": 4, "spend": 0, "second_look": False}  # research: no time limit
LOOP_RULES = {  # what each loop setting may be, and how to say so when it is not
    "recipe": (lambda v: isinstance(v, str) and bool(NAME.match(v)), "a recipe name from launchers.json"),
    "model": (lambda v: isinstance(v, str) and bool(MODEL.match(v)), "1 to 80 letters, digits or . : - [ ] / @"),
    "rounds": (lambda v: isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 500, "a whole number from 0 (until stopped) to 500"),
    "timeout_min": (lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1440, "minutes from 0 (no limit) to 1440"),
    "keep_background": (lambda v: isinstance(v, bool), "true or false"),
    "second_look": (lambda v: isinstance(v, bool), "true or false: whether a lead a round rules out gets one more round, by a round not shown the first one's reasons, before it is closed"),
    "workers": (lambda v: isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 4, "a whole number from 1 to 4: how many rounds run side by side, each on its own lead and in its own folder"),
    "subagents": (lambda v: isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 8, "a whole number from 0 to 8: how many subagents a round, as coordinator, may have running at a time; 0 for rounds that work alone"),
    "spend": (lambda v: isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 10000, "a whole number from 0 (no limit) to 10000: the most model rounds one launch may use: research rounds, subagents and checking together"),
}


def clean_loop(given, strict=True, keys=LOOP_RULES):
    """The loop settings that are valid. Unknown keys and nulls are dropped; an invalid value is an error when strict
    (what the person just sent) and skipped otherwise (a hand-edited file or a recipe's own fields)."""
    if given is None:
        return {}
    if not isinstance(given, dict):
        if strict:
            raise ValueError("loop must be an object")
        return {}
    out = {}
    for k in keys:
        if given.get(k) is None:
            continue
        ok, need = LOOP_RULES[k]
        if ok(given[k]):
            out[k] = given[k]
        elif strict:
            raise ValueError(f"loop.{k} must be {need}")
    return out


def recipe_defaults(recipe):
    """A recipe's own rounds, time limit and background setting, with Hades's defaults where it sets none."""
    return {**LOOP_DEFAULTS, **clean_loop(recipe, strict=False, keys=tuple(LOOP_DEFAULTS))}


def second_look(project):
    """Whether one round's "ruled out" closes a lead (off, the default) or a second round has to agree first: the
    project's saved setting, else its recipe's own. The server reads it when a handoff comes in, so it holds from the
    next handoff on, with no new launch. The same question put to a model twice has come back "impossible" once and
    with a working input once, so one round's negative is weak evidence; the price is a round more on every lead that
    is ruled out, which for a sweep of the files is close to twice the rounds."""
    loop = clean_loop(config(project).get("loop"), strict=False)
    return bool(loop.get("second_look", recipe_defaults(recipes().get(loop.get("recipe") or "") or {})["second_look"]))


def doubter(n):
    """The agent whose round ruled this lead out the first time, or ""."""
    return next((h.get("agent") or "" for h in reversed(n.get("history") or []) if h.get("doubt")), "") if n.get("doubt") else ""


def team(settings, said):
    """How many subagents a launch's rounds may run at a time, from its settings: the loop is one coordinator that starts
    its own subagents, unless it is several loops side by side, the way Hades ran before, which then work alone.
    "said" is whether anyone chose "subagents": a project saved with several workers and no word on subagents keeps running as it did."""
    if settings["workers"] > 1 and settings["subagents"] > 0:
        if said:
            raise ValueError('there is one coordinator, and it starts its own subagents: set "workers": 1, or "subagents": 0 to run loops side by side, each working alone')
        return 0
    return settings["subagents"]


def recipe_model(command):
    at = model_flag(command)
    return command[at[0]][len(at[1]):] if at else ""


def with_model(command, model):
    """The recipe's command with the person's choice of model for this launch only."""
    if not isinstance(model, str) or not MODEL.match(model):
        raise ValueError("model must be 1 to 80 letters, digits or . : - [ ] / @")
    out, at = list(command), model_flag(command)
    if at:
        out[at[0]] = at[1] + model
        return out
    if is_claude(out):
        return out[:1] + ["--model", model] + out[1:]
    raise ValueError("This recipe does not name a model. Add a model flag (for example --model) to its command in launchers.json, then choose the model again.")


def launchers():
    """Each recipe as the page offers it: label, its own model, the models to choose from, and the command."""
    out = {}
    for k, v in recipes().items():
        models = v.get("models") if isinstance(v.get("models"), list) else None
        out[k] = {"label": str(v.get("label") or k), "model": recipe_model(v["command"]),
                  "models": [str(x) for x in models if isinstance(x, str)] if models is not None else ["fable", "opus", "sonnet", "haiku"] if is_claude(v["command"]) else [],
                  "command": v["command"], **recipe_defaults(v)}
    return out


def launched(project=None):
    """Agents this server started: still running, or finished in the last ten minutes."""
    out, now = [], time.time()
    with LOCK:
        for key, r in list(RUNNING.items()):
            alive = r["proc"].poll() is None
            if not alive:
                if "ended" not in r:
                    forget_pid(*key, r["proc"].pid)
                r.setdefault("ended", now)
                if now - r["ended"] > 600:
                    r["console"].close()
                    del RUNNING[key]
                    continue
            if project in (None, key[0]):
                out.append({"project": key[0], "agent": key[1], "recipe": r["recipe"], "alive": alive, "started": r["started"], "session": r["session"],
                            "model": r.get("model", ""), "settings": r.get("settings", {})})
    return out


def console_tail(project, agent, session):
    """Read only a launcher-held descriptor and only bytes from this launch."""
    with LOCK:
        record = RUNNING.get((project, agent))
        if not record or record["session"] != session:
            return None
        stream = record["console"]
        end = stream.seek(0, os.SEEK_END)
        start = max(record["start_offset"], end - 65536)
        stream.seek(start)
        data = stream.read(max(0, end - start))
        return {"text": data.decode("utf-8", errors="replace"), "clipped": start > record["start_offset"]}


def run_details(project, agent, session, number):
    path = WORK / ".hades" / "invocations.sqlite3"
    if not path.exists():
        return []
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='invocation'").fetchone():
            return []
        rows = conn.execute("""SELECT stage, argv, command, stdin, source FROM invocation
            WHERE project=? AND agent=? AND session=? AND round=? ORDER BY rowid""",
            (project, agent, session, number))
        return [{"stage": stage, "argv": json.loads(argv), "command": command,
                 "stdin": payload.decode("utf-8", errors="backslashreplace"), "source": source}
                for stage, argv, command, payload, source in rows]
    finally:
        conn.close()


LAUNCHES = {}  # project -> {"since", "spend"}: when the loops now running were first started, and the limit they share


def one_machine(project):
    """Whether the project's target runs outside containers ("image": "none"): on this machine, or on the one "remote"
    names. Then there is one target and one place for the program whose starting is code execution, shared by every
    check and every round, so a round trying its exploit while a check runs would earn that check's claim the flag."""
    return target_spec(project).get("image") == "none"


def target_spec(project):
    """The project's target.json, or {} when it has none."""
    try:
        spec = json.loads((PROJECTS / project / "target.json").read_text(encoding="utf-8"))
        return spec if isinstance(spec, dict) else {}
    except (OSError, ValueError):
        return {}


def launch(data):
    """Start the project's loop from a recipe. Its rounds are a coordinator that may hand work to "subagents" at a time;
    with "subagents": 0 the rounds work alone, and "workers" says how many loops run side by side. With "add": true, start
    one more loop beside those already running and leave them as they are; it takes the next free lead and shares their
    spend limit. A coordinator is the only loop on its project: nothing is added beside it."""
    project, wanted = check_name(data.get("project")), recipes()
    if not (PROJECTS / project).is_dir():
        raise ValueError("no such project")
    if not wanted:
        raise ValueError("launching is off: create launchers.json next to server.py (see launchers.example.json)")
    add = data.get("add") is True
    with LOCK:
        mine = [r for (p, a), r in RUNNING.items() if p == project and r["proc"].poll() is None]
    # Each setting comes from this request, else the loops already running (when adding), else the project's saved loop
    # settings, else the recipe, else the default
    asked, saved = clean_loop(data), clean_loop(config(project).get("loop"), strict=False)
    if add and mine:
        first = min(mine, key=lambda r: r["started"])
        same = asked.get("recipe") in (None, first["recipe"])  # another recipe names its own model
        saved = {**{k: v for k, v in saved.items() if k != "model"}, "recipe": first["recipe"],
                 **clean_loop({k: v for k, v in first["settings"].items() if k != "model" or (same and v)}, strict=False)}
    name = asked.get("recipe") or saved.get("recipe") or (next(iter(wanted)) if len(wanted) == 1 else None)
    if name not in wanted:
        raise ValueError("recipe must be one of: " + ", ".join(wanted))
    recipe = wanted[name]
    settings = {k: asked.get(k, saved.get(k, v)) for k, v in recipe_defaults(recipe).items()}
    if add and mine and "subagents" not in asked:
        settings["subagents"] = 0  # a loop beside others works alone, as they do
    settings["subagents"] = team(settings, any("subagents" in x for x in (asked, saved, clean_loop(recipe, strict=False))))
    model = asked.get("model") or saved.get("model")
    base = with_model(recipe["command"], model) if model else recipe["command"]
    settings["model"], rounds = recipe_model(base), settings["rounds"]
    program = resolve_program(base)  # "claude" may be claude.cmd on Windows; the loop gets the path that will start
    count = 1 if add else settings["workers"]
    with LOCK:
        alive = [k for k, r in RUNNING.items() if r["proc"].poll() is None]
        here = {a for (p, a) in alive if p == project} | {a for a in worked(project) if orphan(project, a)}
        if here and not add:
            raise ValueError(f'a loop is already running on this project ({sorted(here)[0]}); stop it first, or send "add": true to start another beside it')
        if here and (settings["subagents"] or any(r["settings"].get("subagents") for r in mine)):
            raise ValueError("a coordinator is the only loop on its project, and starts its own subagents: nothing is added beside it. "
                             'To run loops side by side, stop it and launch with "subagents": 0')
        if len(here) + count > 1 and one_machine(project):
            raise ValueError("this project's target is not in containers, so every loop would share one target and one flag: a round's own exploit attempt "
                             "could pass another claim's check. Run one loop at a time on it (workers 1, and no added loop)")
        if len(here) + count > 4:
            raise ValueError(f"at most 4 loops may run side by side on one project; {len(here)} are running")
        if len(alive) + count > MAX_RUNNING:
            raise ValueError(f"at most {MAX_RUNNING} loops may run at once; {len(alive)} are running")
        if not here:  # a new launch: its spend is counted from now, against this limit, however many loops join it later
            LAUNCHES[project] = {"since": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "spend": settings["spend"]}
        # Each loop is named for the notes and the folder it keeps, so a later launch of the same recipe remembers them. Side by side
        # they share the record and nothing else: each takes a different lead and runs the checks on its own claims.
        agents, i = [], 0
        while len(agents) < count:
            i += 1
            if f"{name}-{i}" not in here:
                agents.append(f"{name}-{i}")
        for agent in agents:
            work = WORK / project / agent
            fresh = not work.exists()
            work.mkdir(parents=True, exist_ok=True)
            seed = config(project).get("agent_files")
            seed = PROJECTS / project / seed if isinstance(seed, str) and seed else None  # relative to the project's folder; an older project.json holds a full path
            if fresh and seed and seed.is_dir():  # what the agent starts with: a copy of the target, a spec
                shutil.copytree(seed, work, dirs_exist_ok=True)
            env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}
            env["PROJECT_VIEW_URL"], env["HADES_WORK"] = f"http://127.0.0.1:{PORT}", str(WORK)
            command = [sys.executable, str(ROOT / "scripts" / "loop.py"), project, "--agent", agent, "--harness", str(recipe.get("label") or name),
                       "--max-iterations", str(rounds), "--timeout-min", f'{settings["timeout_min"]:g}',
                       *(["--keep-background"] if settings["keep_background"] else []),
                       # one target outside containers is one flag: its subagents take turns, so that no two try an exploit on it at once
                       *(["--subagents", str(1 if one_machine(project) else settings["subagents"])] if settings["subagents"] else []), "--"] + program
            session = uuid.uuid4().hex
            env["HADES_LAUNCH_SESSION"] = session
            env["HADES_DETAILS_DB"] = str((WORK / ".hades" / "invocations.sqlite3").resolve())
            logfile = kept(project, agent, "loop.log")
            logfile.parent.mkdir(parents=True, exist_ok=True)
            for own in ("loop.log", "loop.pid"):  # where these were kept before: in the agent's own folder
                if (work / own).is_file() and not kept(project, agent, own).exists():
                    os.replace(work / own, kept(project, agent, own))
            with open(logfile, "ab") as log:
                console = open(logfile, "rb")
                try:
                    if not os.path.samestat(os.fstat(log.fileno()), os.fstat(console.fileno())):
                        raise OSError("terminal log changed while opening it")
                    start_offset = console.seek(0, os.SEEK_END)
                    proc = subprocess.Popen(command, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                            stdout=log, stderr=subprocess.STDOUT, **own_group())
                except BaseException:
                    console.close()
                    raise
            kept(project, agent, "loop.pid").write_text(f"{proc.pid}\n")  # survives a restart of this server, so the loop can still be found
            previous = RUNNING.get((project, agent))
            if previous:
                previous["console"].close()
            RUNNING[(project, agent)] = {"proc": proc, "recipe": name, "session": session, "console": console,
                                         "model": settings["model"], "settings": settings,
                                         "start_offset": start_offset, "started": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
    return {"started": agents, "running": sorted(here | set(agents)), "rounds": rounds, "recipe": name, "model": settings["model"], "settings": settings}


# ---------- the few things processes do differently on Windows, kept small so each can be checked on its own ----------

WINDOWS = os.name == "nt"


def own_group(windows=WINDOWS):
    """Start a loop in a process group of its own, so stopping it reaches what it started and nothing else."""
    return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)} if windows else {"start_new_session": True}


def quiet(windows=WINDOWS):
    """Run a helper command (tasklist, taskkill) without flashing a console window on Windows."""
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)} if windows else {}


def resolve_program(command):
    """A bare program name resolved on PATH, so a claude.cmd or codex.exe shim starts without a shell."""
    found = shutil.which(command[0]) if command and not os.path.dirname(command[0]) else None
    return [found, *command[1:]] if found else list(command)


def end_command(pid, windows=WINDOWS):
    """The command that ends a loop and everything under it on Windows, or None where a signal to its group does it."""
    return ["taskkill", "/PID", str(pid), "/T", "/F"] if windows else None


def end_tree(pid, windows=WINDOWS):
    """End a loop's whole process tree. True when the request was made."""
    try:
        if windows:
            subprocess.run(end_command(pid, True), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, **quiet(True))
        else:
            os.killpg(pid, signal.SIGTERM)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def process_query(pid, windows=WINDOWS):
    """The command that describes a running process: its command line from ps, or only its image name from tasklist."""
    return ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"] if windows else ["ps", "-p", str(pid), "-o", "command="]


def is_loop(shown, project, agent, windows=WINDOWS):
    """Whether process_query's output is this agent's loop. tasklist gives no command line, so on Windows a running Python
    process with the recorded id is taken to be it."""
    if windows:
        image = shown.strip().split(",")[0].strip('"').lower()
        return image.startswith(("python", "py.exe", "pythonw"))
    return "loop.py" in shown and f" {project} --agent {agent} " in shown


def worked(project):
    """The names of every agent that has a working folder on this project."""
    folder = WORK / project
    return sorted(d.name for d in folder.iterdir() if d.is_dir()) if folder.is_dir() else []


def orphan(project, agent):
    """The process id of a loop for this agent that an earlier run of this server started and that is still running, or None."""
    if not NAME.match(agent):
        return None
    for path in (kept(project, agent, "loop.pid"), WORK / project / agent / "loop.pid"):  # the second is where it was kept before
        try:
            pid = int(path.read_text().split()[0])
        except (OSError, ValueError, IndexError):
            continue
        if pid != os.getpid() and running_loop(pid, project, agent):
            return pid
    return None


def running_loop(pid, project, agent):
    """Whether the process with this id is, right now, this agent's loop."""
    try:
        shown = subprocess.run(process_query(pid), capture_output=True, text=True, timeout=5, **quiet()).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return is_loop(shown, project, agent)


def forget_pid(project, agent, pid):
    """Remove a finished loop's pid file, so a later process that happens to get the same id is never taken for it."""
    for path in (kept(project, agent, "loop.pid"), WORK / project / agent / "loop.pid"):
        try:
            if path.read_text().split()[0] == str(pid):
                path.unlink()
        except (OSError, IndexError):
            pass


def stop(data):
    """Stop the project's launched loop (or the one named). Ends the loop and whatever harness it is running, and waits a
    few seconds for it to go, so a Start that follows does not find it still winding down."""
    project, agent, stopped, ending = check_name(data.get("project")), data.get("agent"), [], []
    with LOCK:
        for (p, a), r in list(RUNNING.items()):
            if p == project and agent in (None, "", a) and r["proc"].poll() is None:
                end_tree(r["proc"].pid)
                stopped.append(a)
                ending.append(r["proc"])
    # loops started before this server last restarted are not in RUNNING, but their folders still name them
    for a in [agent] if isinstance(agent, str) and agent else worked(project):
        pid = orphan(project, a) if a not in stopped else None
        if pid and end_tree(pid):
            forget_pid(project, a, pid)
            stopped.append(a)
            ending.append((a, pid))
    deadline = time.time() + 8
    for one in ending:  # outside the lock: the page keeps updating while a round's processes end
        try:
            if isinstance(one, tuple):
                while time.time() < deadline and running_loop(one[1], project, one[0]):
                    time.sleep(0.25)
            else:
                one.wait(max(0.1, deadline - time.time()))
        except subprocess.SubprocessError:
            pass
    for a in stopped:
        ingest({"project": project, "type": "activity", "text": "Loop stopped: stopped by the person", "agent": a})
    return {"stopped": stopped}


def new_project(data):
    """Create a project. With "source" (and "build" and "entries", as /api/target takes them) it is ready to run and to
    check what it finds; without, it has a goal and no checks until a target is set."""
    project = check_name(data.get("project"))
    if "target" in data or "agent_files" in data:  # words about a target are not a target: the checks would still build nothing, or something else
        raise ValueError('a target is given with "source", "build" and "entries" (see POST /api/target), not as "target" or "agent_files"')
    with LOCK:
        if (PROJECTS / project).exists():
            raise ValueError("a project with that name already exists")
        (PROJECTS / project).mkdir(parents=True)
        (PROJECTS / project / "project.json").write_text(json.dumps({"goal": str(data.get("goal") or "").strip()[:2000]}, indent=2) + "\n")
        load(project)
        if data.get("source"):
            try:
                return set_target(data)
            except ValueError:
                shutil.rmtree(PROJECTS / project)  # a project with half a target is worse than none
                raise
    return public_config(project)


CODE = (".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".inc", ".m", ".mm", ".rs", ".go", ".zig", ".java", ".kt", ".cs", ".swift", ".py", ".rb", ".php", ".js", ".ts")
ASIDE = {"test", "tests", "testing", "doc", "docs", "example", "examples", "fuzz", "fuzzing", "bench", "benchmark", "benchmarks", "third_party", "thirdparty",
         "vendor", "node_modules", "build", "cmake", "contrib", "tools", "scripts"}


def surface(tree, harness=(), least=50):
    """The target's own source files, largest first, as (path in the tree, lines): the places a round can be sent.
    Tests, documentation, bundled code and the harness are not the target's attack surface."""
    out = []
    for f in tree.rglob("*"):
        rel = f.relative_to(tree)
        if f.suffix.lower() not in CODE or not f.is_file() or f.is_symlink() or any(part.lower() in ASIDE or part.startswith(".") for part in rel.parts[:-1]):
            continue
        if any(rel.as_posix() == h or rel.as_posix().startswith(h + "/") for h in harness) or f.stat().st_size > 5 << 20:
            continue
        lines = f.read_bytes().count(b"\n")
        if lines >= least:
            out.append((rel.as_posix(), lines))
    return sorted(out, key=lambda x: (-x[1], x[0]))


def programs(tree, harness=()):
    """The programs and libraries in a tree that has no source, largest first, as (path in the tree, bytes): ELF, PE
    and Mach-O files, known by how they begin. Where there is no source file to send a round to, these are the places."""
    out = []
    for f in tree.rglob("*"):
        rel = f.relative_to(tree)
        if not f.is_file() or f.is_symlink() or any(part.startswith(".") for part in rel.parts[:-1]) or any(rel.as_posix() == h or rel.as_posix().startswith(h + "/") for h in harness):
            continue
        try:
            with open(f, "rb") as held:
                head = held.read(4)
        except OSError:
            continue
        if head == b"\x7fELF" or head[:2] == b"MZ" or head in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe"):
            out.append((rel.as_posix(), f.stat().st_size))
    return sorted(out, key=lambda x: (-x[1], x[0]))


def set_target(data):
    """Give a project its target, and with it the checks that decide what counts: {"project", "source", "build",
    "entries"}, and optionally "release", "image", "harness", "seconds", "max_bytes", "remote", "system", "reset", "as", "lab", "lab_reset",
    "program", "upstream" and "about".

    source    the full path of the source tree. It is copied into the project, and that copy is what is built and locked.
    build     the command that builds it with sanitizers, run in a copy of the tree, in the container, with no network.
    entries   how untrusted input reaches it: {"name": "command with the input at /in"}. A result has to come in through
              one of these, so they are the project's threat model: the documented, default ways the target is used.
    remote    with image "none": the machine the target runs on, as ssh reaches it. Code execution is then shown there.
    system    with remote: "windows" when that machine runs Windows.
    reset     with image "none": a command run here before every run a check makes, to put the target back as it should be.
    as        with remote: an account on this machine that holds no key to the remote one. Every entry is run as it, so an
              entry may run its input as a program (an exploit that talks to the target) and the flag still has to be earned.
    lab       with remote: a second machine set up like it, as ssh reaches it, which the rounds may log in to and change.
              The rounds are told about this one and not the other. lab_reset: the command that puts it back.
    program   with remote: where the program is put there, when the target cannot see /tmp/hades-win.
    image     the container image to build in (default gcc:14), or "none" to build and run on this machine. harness: files in the tree that are not the target's own
              code. release: the build as it ships, with no sanitizers, which executes runs on. upstream: where its issues and
              history are, for the check that a fault is not already reported. about: a line on what the target is.

    The project gets the kit's checks (reproduces, distinct, and as extra checks executes and, when there is an upstream, not reported: an extra
    check), a copy of the tree for each loop to start in, and a lead for each of its own source files of at least 50
    lines (see surface), a round each, largest first, at most 100."""
    project = check_name(data.get("project"))
    home = PROJECTS / project
    if not home.is_dir():
        raise ValueError("no such project")
    if config_problem(project):
        raise ValueError(config_problem(project))
    text = lambda k, limit=2000: data[k].strip()[:limit] if isinstance(data.get(k), str) else ""
    source, entries = Path(text("source")).expanduser(), data.get("entries")
    entries = {"main": entries} if isinstance(entries, str) else entries
    if not source.is_absolute() or not source.is_dir():
        raise ValueError("source must be the full path of the folder that holds the target's source tree")
    crashes = data.get("crashes") is True
    if data.get("crashes") not in (None, False, True) or (crashes and text("remote")):
        raise ValueError("crashes may only be true, and is for a target built or run on this machine or in a container: it dying of a fault signal is then a fault. On another machine an entry script has to judge that")
    if not text("build") and not (crashes or text("remote")):  # a tree of programs with no source, or a target on another machine, has nothing to build
        raise ValueError('build is required: the command that builds the tree with sanitizers, for example "make CC=gcc CFLAGS=\'-g -O1 -fsanitize=address,undefined\'"')
    steps = {}
    for key, what in (("secret", "a file the target must not give back"), ("written", "a file the target must not be able to make")):
        if data.get(key) is not None:
            if not (text(key) and re.fullmatch(r"/[\w.+-]+(?:/[\w.+-]+)+", text(key)) and text("system") != "windows"):
                raise ValueError(f"{key} is the full path of {what} (not on a Windows machine)")
            steps[key] = text(key)
    if data.get("privilege") is not None:
        uid = 0 if data["privilege"] == "root" else data["privilege"]
        if not (isinstance(uid, int) and not isinstance(uid, bool) and 0 <= uid < 1 << 31 and text("system") != "windows"):
            raise ValueError('privilege is "root" or a user id: the planted program has to be started by that account for its flag to count (not on a Windows machine)')
        steps["privilege"] = uid
    if not isinstance(entries, dict) or not 0 < len(entries) <= 12 or not all(isinstance(k, str) and re.fullmatch(r"\w[\w.-]{0,39}", k) and isinstance(v, str) and "/in" in v and len(v) <= 1000 for k, v in entries.items()):
        raise ValueError('entries must name 1 to 12 commands that each take the input at /in, for example {"cli": "./tool /in"}')
    harness = [posixpath.normpath(str(h).strip().replace("\\", "/")).strip("/")[:300] for h in data["harness"][:50]] if isinstance(data.get("harness"), list) else []  # ./tool.c is tool.c
    for h in harness:  # a harness file that is not in the tree would quietly leave the real one counted as the target's own code
        if h in (".", "") or h == ".." or h.startswith("../") or not (source / h).exists():
            raise ValueError(f'harness names "{h}", which is not a file or folder in the source tree')
    if (text("remote") or text("reset")) and text("image", 200) != "none":
        raise ValueError('remote and reset go with "image": "none": a container here has no network to reach another machine')
    if text("remote") and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@:-]*", text("remote")):
        raise ValueError("remote is an ssh destination, like user@vm")
    if text("system") and not (text("system") == "windows" and text("remote")):
        raise ValueError('system may only be "windows", and says what the remote machine runs')
    for key, shape, what in (("as", r"[a-z_][a-z0-9_-]{0,31}", "an account on this machine, which every entry is run as"), ("lab", r"[A-Za-z0-9_][A-Za-z0-9_.@:-]*", "an ssh destination, like user@lab-vm"),
                             ("program", r"/[\w.+-]+(?:/[\w.+-]+)*", "the full path the program is put at on the other machine")):
        if text(key) and not (re.fullmatch(shape, text(key)) and text("remote")):
            raise ValueError(f"{key} goes with remote and is {what}")
    if text("as"):
        try:
            import pwd
            own = pwd.getpwuid(os.getuid()).pw_name
        except (ImportError, KeyError):
            own = ""
        if text("as") == own:
            raise ValueError(f'as is {own}, the account Hades itself runs as, which holds the checks\' key to the target: entries have to run as another account, one that holds no key to it')
    limits = {}
    for key, most, what in (("seconds", 3600, "how long one run of an entry may take, in seconds: a whole number from 1 to 3600 (20 if not given)"),
                            ("max_bytes", 1 << 28, "the largest input, in bytes: a whole number up to 268435456 (1048576 if not given)")):
        if data.get(key) is not None:
            if not (isinstance(data[key], int) and not isinstance(data[key], bool) and 0 < data[key] <= most):
                raise ValueError(f"{key} is {what}")
            limits[key] = data[key]
    if text("program") and text("system"):
        raise ValueError("program is for a machine that is not Windows")
    if (text("lab_reset") and not text("lab")) or (text("lab") and text("lab") == text("remote")):
        raise ValueError("lab is a second machine, the one the rounds may change; lab_reset is the command that puts it back")
    win = r"C:\Users\Public\hades-win.cmd" if text("system") == "windows" else text("program") or "/tmp/hades-win"  # the program whose starting is code execution
    if len({win, win + ".flag", *[steps[k] for k in ("secret", "written") if k in steps]}) < 2 + sum(k in steps for k in ("secret", "written")):
        raise ValueError("secret, written and the planted program are three different files")
    with LOCK:
        if working(project):
            raise ValueError("stop the project's loops first: a new target makes every earlier verdict stale")
        tree, draft = home / "src", home / "src.new"
        commit = ""  # which version this is: a maintainer needs it, and a round can look the history up from it
        if (source / ".git").exists():
            try:
                commit = subprocess.run(["git", "-C", str(source), "rev-parse", "--short=12", "HEAD"], capture_output=True, text=True, timeout=10).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass
            commit = commit if re.fullmatch(r"[0-9a-f]{7,40}", commit) else ""
        if source.resolve() != tree.resolve() and (home.resolve() in [source.resolve(), *source.resolve().parents] or source.resolve() in home.resolve().parents):
            raise ValueError("source holds, or is inside, the project's own folder; name the tree where it lives")
        if source.resolve() != tree.resolve():  # the project's own copy: what the checks build is never a round's working tree
            shutil.rmtree(draft, ignore_errors=True)
            shutil.copytree(source, draft, symlinks=True, ignore=shutil.ignore_patterns(".git"))
            shutil.rmtree(tree, ignore_errors=True)
            os.replace(draft, tree)
        spec = {"image": text("image", 200) or "gcc:14", "source": "src", "build": text("build") or "true", "entries": entries,
                **({"crashes": True} if crashes else {}), **steps,
                **({"release": text("release")} if text("release") else {}), **({"harness": harness} if harness else {}),
                **{k: text(k, 1000) for k in ("remote", "system", "reset", "as", "lab", "lab_reset", "program") if text(k)}, **limits}
        (home / "target.json").write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
        run = lambda gate: ["{python}", "{kit}/vr.py", gate, "{project}"]  # filled in on the machine that runs it
        cfg = config(project)
        cfg.pop("gates", None)  # the older name of the list
        seconds, size = limits.get("seconds", 20), limits.get("max_bytes", 1 << 20)
        long = min(1440, max(20, -(-seconds * 8 // 60) + 10))  # a check is up to eight runs of an entry, and the build
        cfg["checks"] = [{"name": "reproduces", "command": run("reproduces"), "timeout_min": long},
                        {"name": "distinct", "command": run("distinct"), "timeout_min": max(10, long // 2)},
                        {"name": "executes", "command": run("executes"), "required": False, "timeout_min": long},
                        # It searches the internet, which a machine may not have: an extra check, so a claim is confirmed without it.
                        *([{"name": "not reported", "required": False, "timeout_min": 15, "refute":
                            "Programs have already replayed this fault (reproduces and distinct passed); do not test that again. Search the target's issue tracker, commit history and "
                            f"advisories ({text('upstream', 300)}) for an earlier report or fix of this same fault: the same function and the same kind of fault. "
                            "Answer 'known' only if you opened a report or commit that describes it, and give its URL. A different fault in the same function is "
                            "not the same fault. If you searched and found none, it stands; say what you searched for. The verdict is known or stands, never refuted."}] if text("upstream") else [])]
        cfg["lock"], cfg["agent_files"] = ["target.json", "src"], "src"  # the copy each loop starts with, in the project's folder
        cfg["artifact"] = ('a JSON file: {"entry": "' + "|".join(entries) + '", "input_hex": "..."} ("input_text", or "input_file": a path beside the artifact\'s own JSON file, may stand in for "input_hex"); '
                           'for the executes check add "exploit_hex" (or "exploit_text", "exploit_file"): an input through the same entry that makes the target, '
                           f'built as it ships, start the program at {win}' + (" on the target machine" if spec.get("lab") else f' on {spec["remote"]}' if spec.get("remote") else "")
                           + "; on the sanitizer build the exploit must show the same fault as the input")
        where = ", ".join(x for x in (f"commit {commit}" if commit else "", text("upstream", 300)) if x)
        cfg["target"] = "\n".join([  # facts a round cannot read off the tree: what it is, the only ways in, what counts, how the checks build it
            (text("about", 600) or source.name) + (f" ({where})" if where else "") + ": the source tree your working folder starts as a copy of.",
            f"Untrusted input reaches it only through these entries, each run in the built tree with the input at /in (at most {size:,} bytes, and {seconds} s for one run):",
            *[f"- {k}: `{v}`" for k, v in entries.items()],
            *(["Nothing an entry writes is read as a fault here, because an entry may be your own program: "
               + ("what counts is what only the target could have done, as said below." if steps.get("written") or steps.get("secret") else "the one result that counts is code execution.")] if spec.get("as") else
              ["Nothing reads a sanitizer's report from another machine: a fault there is what an entry is written to report itself, the same three runs of three."] if spec.get("remote") else
              ["A fault is a sanitizer report whose first frame in the tree is in the target's own code" + (f' (not in {", ".join(harness)})' if harness else "")
               + ", or what an entry is written to report itself, the same three runs of three. A hang, a leak and running out of memory are not faults."]),
            *(["The target dying of a fault signal (SIGSEGV, SIGBUS, SIGILL, SIGFPE, or an abort where the C library says it found the heap or the stack corrupted) is a fault too, "
               "the same three runs of three; its place is the file and offset it died at. An assertion, a plain abort() and an exit status alone are not."] if crashes else []),
            *([f'The target making the file {steps["written"]}, which each run of a check takes away first, is a fault: a file write.'] if steps.get("written") else []),
            *([f'Each run of a check puts words of its own in {steps["secret"]}. A run whose output holds them is a fault: a file read.'] if steps.get("secret") else []),
            f"Code execution is the target starting {win}" + (" on the machine it runs on" if spec.get("lab") else f' on {spec["remote"]}, the machine it runs on' if spec.get("remote") else "")
            + ", a program that each run of a check puts there."
            + (f' It counts only when user {steps["privilege"]} started it: who owns the file it leaves says who that was.' if "privilege" in steps else ""),
            *([f'The target machine is the checks\' own. {spec["lab"]} is a copy of it that is yours: log in over ssh, debug on it, break it'
               + (f'; `{spec["lab_reset"]}` puts it back' if spec.get("lab_reset") else "") + "."] if spec.get("lab") else []),
            *(["In an entry {host} is the machine's name: the target's when a check runs it" + (", the lab's when you do." if spec.get("lab") else ".")] if any("{host}" in v for v in entries.values()) else []),
            *([f'The checks run every entry as the account {spec["as"]}, which cannot log in to the target machine: what an entry runs gets there only through the target.'] if spec.get("as") else []),
            ("Built on this machine" if spec["image"] == "none" else f'Built in the {spec["image"]} container image') + f' with: `{spec["build"]}`'
            + (f'; and as it ships with: `{spec["release"]}`' if spec.get("release") else ""),
            # Every loop of the first real runs built the target again for itself, three to five minutes each, and three invented a build of their own.
            *([f'It is built already, both ways: `{sys.executable} {KIT / "vr.py"} build {PROJECTS / project}` names the two container images without building again '
               "(the tree is at /work in each; run one with `docker run --rm --network none -v <your input>:/in:ro <image> sh -c '<the entry>'`). Try inputs there, not on a build of your own. "
               "Others share this machine's memory: give a container that runs many inputs a limit (`--memory=1g`)."]
              if spec["image"] != "none" and not spec.get("remote") else []),
            # Rounds on a weaker model mutated whole files at a parser whose checksums refused every one; the rounds that found the fault read the decoder first.
            "Read the code an input passes through before you run many inputs at it, and build the input from what the code checks: "
            "a format with checksums, lengths or magic numbers refuses a mutated file long before the code worth reaching. "
            "A fault reasoned from the source and shown with one made input is worth more than a fuzzer's hours."])[:4000]
        if not str(cfg.get("goal") or "").strip():
            cfg["goal"] = "This target has faults that untrusted input can reach through its entries. Find the inputs, and take each as far as it goes: to code execution where it can be reached."
        if not str(cfg.get("rules") or "").strip():
            cfg["rules"] = (f'Work in your working folder. Nothing you write is aimed at anything but {spec["lab"]}, your copy of the target machine: the checks run your artifact against the target itself. One artifact per fault.'
                            if spec.get("lab") else
                            f'Work in your working folder. Nothing you write is aimed at anything but {spec["remote"]}, the machine the target runs on. One artifact per fault.'
                            if spec.get("remote") else
                            "Work only in your working folder, on this machine: nothing you write is aimed at anything but the target as built here. One artifact per fault.")
        save_config(project, cfg)
        files = surface(tree, harness)
        leads = [{"text": f"{rel}: {lines:,} lines", "score": 1} for rel, lines in files[:100]]
        if not files:  # a tree with no source: its programs are the places to look
            files = programs(tree, harness)
            leads = [{"text": f"{rel}: a program of {size:,} bytes, with no source", "score": 2} for rel, size in files[:100]]
        queued = add_leads({"project": project, "leads": leads}) if leads else {"added": []}
    return {**public_config(project), "leads": len(queued["added"]), "files": len(files),
            "check": shown([sys.executable, str(KIT / "vr.py"), "build", str(home.resolve())])}


SHOWN = re.compile(r"^REPRODUCES: ([^|\n]+?) \| ([^|\n]+?) \| through ([^|\n]+?) \| [^|\n]*\| (\d+ of \d+)[ \t]*$", re.M)  # the fault, its place, the entry and the runs, as reproduces printed them
RAN = re.compile(r"^EXECUTES: (remote code execution: )?[^|\n]*\| through [^|\n]+? \| on ([^|\n]+?) \| [^|\n]*\| (\d+ of \d+)[ \t]*$", re.M)  # the build executes ran on, and the runs
AGAINST = re.compile(r"^AGAINST: (.+)$", re.M)  # what executes read of the program and the machine its code execution was shown against
ACCESS = re.compile(r"^(?:==\d+==[ \t]*)?(READ|WRITE) of size (\d+)\b|^(?:==\d+==[ \t]*)?The signal is caused by a (READ|WRITE) memory access", re.M)  # the sanitizer's own line on what the bad access was
STACK = re.compile(r"(?:^[ \t]*(?:#\d+ |\.\.\. \(\d+ more calls here, not kept\)).*\n?)+", re.M)  # the first stack of a sanitizer's report (the bad access itself), with the row the check puts where it left calls out
CALL = re.compile(r"\s*#\d+ 0x[0-9a-f]+ in (.+?) /work/(\S+?):(\d+)(?::\d+)?[ \t]*$")  # a frame in the target's tree, by the rule reproduces places a fault with; a C++ name has spaces in it
GAP = re.compile(r"\s*\.\.\. \((\d+) more calls here, not kept\)")


def access(detail):
    """What the bad access was, as the sanitizer's report in a check's output says it: "a write of 1 byte", or "" when the
    report has no such line (undefined behaviour, a fault an entry judged). A write is not a read, and neither is a
    crash on an address in the zero page: this is the first thing someone weighing the fault asks."""
    m = ACCESS.search(detail or "")
    if not m:
        return ""
    if m.group(1):
        return f'a {m.group(1).lower()} of {int(m.group(2)):,} byte{"" if int(m.group(2)) == 1 else "s"}'
    return f'a {m.group(3).lower()} at a bad address' + (", which the sanitizer places in the zero page, where a null pointer points" if "address points to the zero page" in detail else "")


def variants(project, claim):
    """A claim was just confirmed: queue one lead for the same mistake made elsewhere, worth two rounds. One confirmed
    fault is the best evidence there is of where the next one is, and nothing else in the queue says so. It is queued
    once: a claim that takes another further shows that one's fault, and its lead is already there."""
    n = next((x for x in research(project) if x["id"] == claim), None)
    rep = ((n or {}).get("checks") or {}).get("reproduces") or {}
    seen = SHOWN.search(rep.get("detail") or "") if n and n["bucket"] == "confirmed" and not n.get("further") and rep.get("live") else None
    # Code execution with no report names no place in the code to look beside. The lead names the claim and not the file, so rounds spent on it are not counted as work on the file the fault is in.
    if seen and not re.fullmatch(r".* through [\w.-]+", seen.group(1)):  # one that names a place: code execution, a file made or given back, a death nothing could follow, name none
        # In the first real runs seven confirmed claims in one 236-line file queued seven of these, fourteen rounds' worth, and kept
        # four loops running with nothing left to find. So: one for a function, whatever the kind of fault, and none for undefined
        # behaviour alone (an overflowing int, a misaligned read), which says little about where memory is next mishandled.
        function = seen.group(1).rpartition(" in ")[2]
        if seen.group(1).startswith("undefined:") or any(x.get("text", "").startswith("The mistake behind [") and x["text"].endswith(f" in {function}), made again elsewhere in the target") for x in research(project)):
            return
        add_leads({"project": project, "leads": [{"text": f"The mistake behind [{claim}] ({seen.group(1)}), made again elsewhere in the target", "score": 2}]})


def reach(project):
    """What a research round can reach on the machine Hades runs on, in a line, or "" when the project names no recipe
    this install has. It is read from the recipe's command: one that starts through sudo as another account is held to
    what that account may do; any other runs as Hades's own account, with everything that account has. A round reads
    and builds the target's tree, so what is in the tree can steer it; what it can then touch is this."""
    named = str((config(project).get("loop") or {}).get("recipe") or "") or next((r["recipe"] for r in launched(project) if r["alive"]), "")
    command = (recipes().get(named) or {}).get("command")
    if not command:
        return ""
    try:
        import pwd
        me = pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):
        import getpass
        me = getpass.getuser()
    other = next((command[i + 1] for i in range(1, len(command) - 1) if command[i] in ("-u", "--user")), "") if Path(command[0]).name == "sudo" else ""
    if other and other != me:
        return f"Rounds run as {other} (recipe {named}), not as {me}, the account Hades runs as: a round can reach what {other} can, which should not include this install, {WORK / '.hades'} or a key to the target."
    return (f"Rounds run as {me} (recipe {named}), the account Hades runs as, so a round can reach all that account can: its files and keys, the network, this API, "
            "and the key a verdict is recorded with. The target's tree is code a round reads, builds and runs, and can steer it. For a target that is not trusted, "
            'run the rounds as another account (a recipe whose command starts "sudo -n -u <account> --") or run Hades on a machine that is thrown away.')


def bare(name):
    """A function's name without its parameter list, as reproduces names the function a fault is in (see bare in kit/vr.py)."""
    name = " ".join(str(name).split())
    cut = re.sub(r"(?:\s*\[clone [^\]]*\]|\s+(?:const|volatile|&&?))+$", "", name)
    if cut.endswith(")"):
        depth = 0
        for i in range(len(cut) - 1, -1, -1):
            depth += (cut[i] == ")") - (cut[i] == "(")
            if not depth:
                if cut[:i].strip() and not cut[:i].rstrip().endswith("operator"):
                    name = cut[:i].rstrip()
                break
    return name.replace("|", "¦")[:120]


def calls(detail, harness=()):
    """The way from the entry to the fault, outermost call first, read from the first stack in what reproduces printed:
    each frame in the target's tree (a harness file's too, marked), and {"gap": n} where calls are missing, because the
    check left the middle of a deep stack out or the record did not keep the report's first rows."""
    stack, steps, first = STACK.search(detail), [], None
    for row in (stack.group(0).splitlines() if stack else []):
        gap, call = GAP.match(row), CALL.match(row)
        if gap:
            steps.append({"gap": int(gap.group(1))})
            continue
        if first is None:
            first = int(row.split()[0][1:])
        if call:
            file = posixpath.normpath(call.group(2))
            steps.append({"fn": bare(call.group(1)), "file": file, "line": int(call.group(3)),
                          **({"harness": True} if any(file == h or file.startswith(h + "/") for h in harness) else {})})
    if first:  # the stack does not begin at the fault: its first rows were cut off
        steps.insert(0, {"gap": first})
    return steps[::-1]


def source_files(project):
    """The target's own source files with their line counts, read off the tree by the rule that queues a lead for each."""
    t = target_spec(project)
    tree = PROJECTS / project / str(t.get("source") or "src")
    if not t or not tree.is_dir():
        return []
    files = surface(tree, [h for h in t.get("harness") or [] if isinstance(h, str)], least=10)
    return [{"id": rel, "group": rel.split("/")[0] if "/" in rel else "", "weight": lines} for rel, lines in files[:2000]]


SANITIZER = re.compile(r"-f(no-)?sanitize=([\w,-]+)|-Z ?sanitizer=([\w,-]+)")  # in a build line; -fno-sanitize-recover= is not one of these
NOT_UNDEFINED = {"address", "kernel-address", "hwaddress", "memory", "kernel-memory", "thread", "leak", "fuzzer", "fuzzer-no-link", "safe-stack", "shadow-call-stack", "cfi", "dataflow", "kcfi"}


def what_counts(project):
    """What can count in this project and what cannot, worked out from its target alone, before any round: the kinds of
    fault the build's sanitizers report (read from the build line, so a sanitizer a build script turns on is not seen),
    the entry scripts that judge a run themselves (those that name $HADES_FAULT), and where executes runs. Each item is
    {"what", "why"}. Nobody declares any of it and no check reads it: it describes the checks, it is not one."""
    spec = target_spec(project)
    if not spec.get("entries"):
        return None
    build, on = str(spec.get("build") or ""), []
    for off, names, rust in SANITIZER.findall(build):
        for n in (names or rust).split(","):
            on = [x for x in on if x != n] if off else on + [n] * (n not in on and bool(n))
    tree = PROJECTS / project / str(spec.get("source") or "src")
    harness = [h for h in spec.get("harness") or [] if isinstance(h, str)]
    judged = []  # files of the harness, or run by an entry, that write the fault's line themselves
    for rel in dict.fromkeys(harness + [w.lstrip("./") for v in spec["entries"].values() for w in str(v).split()[:3] if w.startswith("./")]):
        f = tree / rel
        try:
            for g in ([f] if f.is_file() else sorted(x for x in f.rglob("*") if x.is_file())[:50] if f.is_dir() else []):
                if g.stat().st_size <= 1 << 20 and b"HADES_FAULT" in g.read_bytes():
                    judged.append(g.relative_to(tree).as_posix())
        except OSError:
            pass
    seconds, size = spec.get("seconds") or 20, spec.get("max_bytes") or 1 << 20
    win = r"C:\Users\Public\hades-win.cmd" if spec.get("system") == "windows" else spec.get("program") or "/tmp/hades-win"
    far, alone = spec.get("remote"), spec.get("as")
    undefined = [n for n in on if n not in NOT_UNDEFINED]
    reads = not far  # nothing reads a sanitizer's report from another machine
    yes, no = [], []
    kinds = (("address" in on or "hwaddress" in on, "Memory faults", "overflows of the heap, the stack and globals; use after free, return or scope; double and bad frees; a crash on a bad address; stack overflow", "address"),
             (bool(undefined), "Undefined behaviour", "signed overflow, a bad shift, a null or misaligned pointer, an index past a fixed array, and what else that sanitizer checks" if "undefined" in undefined else "only these of its checks: " + ", ".join(undefined), "undefined-behaviour"),
             ("memory" in on, "Reads of uninitialized memory", "a value used before anything was written to it", "memory"))
    if alone:
        no.append({"what": "Any fault an entry reports" if spec.get("written") or spec.get("secret") else "Any fault short of code execution",
                   "why": f"entries run as {alone} and may be the claim's own program, so nothing an entry writes is read as a fault"})
    else:
        for have, what, why, name in kinds:
            if have and reads:
                yes.append({"what": what, "why": why, "from": "the build's " + name + " sanitizer"})
            elif far:
                no.append({"what": what, "why": "nothing reads a sanitizer's report from another machine"})
            else:
                no.append({"what": what, "why": f"the build line names no {name} sanitizer"})
        if spec.get("crashes"):
            yes.append({"what": "The target dying of a fault signal", "why": "SIGSEGV, SIGBUS, SIGILL, SIGFPE, or an abort where the C library says it found the heap or the stack corrupted; its place is the file and offset it died at", "from": "the target's \"crashes\""})
        if judged:
            yes.append({"what": "What an entry reports itself", "why": "the script writes the fault's line when the property it tests is broken", "from": ", ".join(judged[:6])})
        else:
            no.append({"what": "A wrong answer or a broken rule", "why": "such as a path that leaves its root or a check that is skipped: no sanitizer speaks for one, and no entry script here judges a run itself"})
        no.append({"what": "Data races", "why": "no check reads a thread sanitizer's report"})
        no.append({"what": "A failed assertion or an abort", "why": "an assertion or a plain abort() is not memory gone wrong" if spec.get("crashes") else "with no sanitizer report it is not a fault"})
        if harness:
            no.append({"what": "A fault in the harness", "why": "its first frame in the tree has to be in the target's own code, not in " + ", ".join(harness[:6])})
    for key, what, why in (("written", "A file write", "the target made {}, a file each run takes away first"), ("secret", "A file read", "what a run printed holds the words that run alone put in {}")):
        if spec.get(key):
            yes.append({"what": what, "why": why.format(spec[key]), "from": f'the target\'s "{key}"'})
        else:
            no.append({"what": what + " short of code execution", "why": f'the target names no "{key}" file for a run to show it by'})
    no.append({"what": "A hang, a leak, running out of memory", "why": f"no answer in {seconds} s is a hang, and none of the three is a fault"})
    no.append({"what": "Anything the entries cannot reach", "why": "only the input at /in changes between runs; the rest of each command is fixed"})
    # The same, as a plain list of names: every type of fault, and whether this target can show it.
    mem, und, uninit = (bool(have and reads and not alone) for have, *_ in kinds)
    sanitizer = lambda name: f"entries run as {alone}, so only code execution counts" if alone else "nothing reads a sanitizer's report from another machine" if far else f"the build line names no {name} sanitizer"
    types = [*[{"name": n, "here": mem, **({} if mem else {"why": sanitizer("address")})} for n in ("Heap buffer overflow", "Stack buffer overflow", "Global buffer overflow", "Use after free", "Double or bad free", "Stack overflow", "Crash on a bad address")],
             {"name": "Undefined behaviour", "here": und, **({} if und else {"why": sanitizer("undefined-behaviour")})},
             {"name": "Uninitialized read", "here": uninit, **({} if uninit else {"why": sanitizer("memory")})},
             {"name": "Broken rule, judged by an entry", "here": bool(judged) and not alone, **({} if judged and not alone else {"why": "no entry script here judges a run itself"})},
             {"name": "Death by a fault signal, with no sanitizer", "here": bool(spec.get("crashes")) and not alone, **({} if spec.get("crashes") and not alone else {"why": 'the target does not set "crashes"'})},
             {"name": "File write", "here": bool(spec.get("written")), **({} if spec.get("written") else {"why": 'the target names no "written" file'})},
             {"name": "File read", "here": bool(spec.get("secret")), **({} if spec.get("secret") else {"why": 'the target names no "secret" file'})},
             {"name": "Code execution", "here": True},
             {"name": "Remote code execution", "here": bool(far and alone), **({} if far and alone else {"why": 'the target has to run on another machine ("remote"), with the entries run as an account that cannot log in there ("as")'})},
             *[{"name": n, "here": False, "why": why} for n, why in (("Data race", "no check reads a thread sanitizer's report"), ("Hang", "not a fault here"), ("Memory leak", "not a fault here"), ("Out of memory", "not a fault here"))]]
    which = "the build as it ships" if spec.get("release") else f"{far}, as that machine runs the target" if far else "the sanitizer build"
    execution = {"program": win, "on": which, **({"remote": True} if far and alone else {}), **({"as_user": spec["privilege"]} if spec.get("privilege") is not None else {}),
                 **({} if spec.get("release") or far else {"weak": "The target names no release build, so executes runs on the sanitizer build, which stops most exploits at their first bad write."})}
    return {"types": types, "counts": yes, "not": no, "execution": execution, "only": " or ".join(["code execution", *(["a file write"] if spec.get("written") else []), *(["a file read"] if spec.get("secret") else [])]) if alone else "",
            "limits": {"seconds": seconds, "max_bytes": size}, **({"as": alone} if alone else {}),
            "rule": "" if alone else "A fault counts when its first frame in the tree is in the target's own code and it shows the same in three runs of three. The target starting the planted program counts with no report at all.",
            "read_from": "the target: its build line, its entries and its harness files. A sanitizer that a build script turns on without the build line naming it is not seen here."}


STANDING = {"confirmed": "confirmed", "checking": "being checked", "not_passed": "did not pass", "not_checked": "not checked", "out_of_rounds": "out of rounds"}  # a claim's bucket in the record's own words
SURFACE_CACHE = {}  # project: (what the files were read from, the files, the pattern that finds their names in a lead, the files each text seen so far names)


def file_matcher(files):
    """One pattern for every name a file goes by: its path, and its own name where no other file shares it. A name
    shorter than three characters, or one that is a plain word, would match prose rather than a place, so it is left out."""
    base = {}
    for u in files:
        base.setdefault(u["id"].rsplit("/", 1)[-1], []).append(u["id"])
    names = {}
    for u in files:
        own = u["id"].rsplit("/", 1)[-1]
        for n in [u["id"]] + ([own] if "/" in u["id"] and len(base[own]) == 1 else []):
            if len(n) >= 3 and (len(n) >= 5 or re.search(r"[^a-z]", n)):  # "the" or "data" is prose; "md4c.c" is a place
                names.setdefault(n, u["id"])
    rx = re.compile("(?<![\\w./-])(" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + ")(?![\\w-])") if names else None
    return names, rx


def surface_view(project):
    """The attack surface as the record holds it, and nothing anyone drew. Three things:
    entries: the ways untrusted input gets in, from the target.
    paths: one for each claim whose fault a program reproduced: the entry the input came through, the calls in the
    target's tree between that entry and the fault (the first stack of the sanitizer's report, outermost first; a
    harness file's calls are among them, marked), the fault, and what executes said. A fault judged by the entry, or
    code execution with no report, has no calls. unplaced are the claims no check has reproduced; unread are those a
    check of the project's own reproduced without printing the kit's line.
    files: the target's source files with the effort the record holds for each. A lead or claim whose text names a
    file counts as effort there: a round's word. A file is worked when rounds were spent on a lead that names it; that
    says where the effort went, never that the code is sound. Only a reproduced fault's own place makes one confirmed."""
    project = check_name(project)
    home = PROJECTS / project
    stamp = tuple((f.stat().st_mtime_ns if f.exists() else 0) for f in (home / "target.json", home / "src"))
    have = SURFACE_CACHE.get(project)
    if not have or have[0] != stamp:
        files = source_files(project)
        have = SURFACE_CACHE[project] = (stamp, files, file_matcher(files), {})
    _, files, (names, rx), named = have
    if len(named) > 50000:  # every text a record ever held: start again
        named.clear()
    ids = {u["id"] for u in files}
    found = {u["id"]: {"leads": [], "claims": [], "confirmed": [], "rounds": 0, "ruled_out": 0, "queued": 0} for u in files}
    spec = target_spec(project)
    harness = [h for h in spec.get("harness") or [] if isinstance(h, str)]
    paths, unplaced, unread = [], [], []
    for n in research(project):
        if n["bucket"] == "dropped" and not n.get("taken_further"):
            continue
        checks = n.get("checks") or {}
        rep = checks.get("reproduces") or {}
        shown = SHOWN.search(rep.get("detail") or "") if rep.get("verdict") == "passed" and rep.get("live") else None
        place = shown.group(2).rpartition(":")[0] if shown else ""
        placed = [place] if place in ids else []  # the file the program saw the fault in
        text = " ".join(str(n.get(k) or "") for k in ("text", "next"))
        if not placed and rx and text not in named:  # one pattern of every file's name over every lead is slow: each text is searched once
            named[text] = tuple(dict.fromkeys(names[m] for m in rx.findall(text)))
        hits = placed or list(named.get(text, ()))
        confirmed = n["bucket"] == "confirmed" or n.get("taken_further")
        for k in hits:
            f = found[k]
            f["leads"].append(n["id"])
            f["rounds"] += n.get("attempts") or 0
            f["ruled_out"] += n["bucket"] in ("ruled_out", "out_of_rounds")
            f["queued"] += n["bucket"] == "queued"
            if confirmed and placed:
                f["confirmed"].append(n["id"])
            elif n.get("status") == "supported":  # a claim whose fault no check placed here: the round's word that it is here
                f["claims"].append(n["id"])
        if n["bucket"] in ("dropped", "ruled_out"):  # taken further: the claim that took it further draws the fault
            continue
        if not shown:
            if rep.get("verdict") == "passed" and rep.get("live"):  # reproduced, by a check that does not print the kit's line: there is nothing to draw it from
                unread.append(n["id"])
            elif n.get("status") == "supported":
                unplaced.append(n["id"])
            continue
        ex = checks.get("executes") or {}
        ran = RAN.search(ex.get("detail") or "") if ex.get("verdict") == "passed" else None
        stood = AGAINST.search(ex.get("detail") or "")
        paths.append({"id": n["id"], "text": str(n.get("text") or "")[:240], "bucket": n["bucket"], "at": n.get("at") or "",
                      "entry": shown.group(3), "fault": shown.group(1), "where": shown.group(2), "runs": shown.group(4),
                      "steps": calls(rep.get("detail") or "", harness),
                      "executes": {"verdict": ex.get("verdict"), "on": ran.group(2) if ran else "", "runs": ran.group(3) if ran else "", **({"remote": True} if ran and ran.group(1) else {}),
                                   **({"against": stood.group(1)[:600]} if ran and stood else {})} if ex.get("live") and ex.get("verdict") else None,
                      **({"access": access(rep.get("detail"))} if access(rep.get("detail")) else {})})
    out = []
    for u in files:
        f = found[u["id"]]
        state = "confirmed" if f["confirmed"] else "claimed" if f["claims"] else "worked" if f["rounds"] or f["ruled_out"] else "queued" if f["queued"] else "untouched"
        out.append({**u, **f, "state": state})
    runs = f'another machine ({spec["remote"]})' if spec.get("remote") else "this machine, with no container" if spec.get("image") == "none" else f'a container ({spec["image"]})' if spec.get("image") else ""
    return {"entries": [{"name": k, "command": str(v)} for k, v in (spec.get("entries") or {}).items()], "runs": runs, "about": str(spec.get("about") or ""),
            "paths": sorted(paths, key=lambda w: (int("".join(c for c in w["id"] if c.isdigit()) or 0), w["id"])),  # in the order the claims were made, so the map does not move when one is worked on
            "unplaced": unplaced, "unread": unread, "files": out, "counts": what_counts(project),
            "note": "worked: rounds were spent on a lead that names the file. It says where effort went, not that the code is sound."}


RETESTS = {}  # project: the retest running now
now = lambda: dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def retest(data):
    """Replay every confirmed claim against another version of the target: {"project", "source", "label"}. source is the
    full path of that version's tree, built the same way. Each claim gets one of: same (the same fault), other (a
    different fault), none (no fault now), error. It is kept beside the claims and changes nothing about them."""
    project = check_name(data.get("project"))
    home = PROJECTS / project
    if not (home / "target.json").is_file():
        raise ValueError("the project has no target to retest")
    source = Path(str(data.get("source") or "")).expanduser()
    if not source.is_absolute() or not source.is_dir():
        raise ValueError("source must be the full path of the folder that holds the other version's tree")
    label = str(data.get("label") or "").strip()[:80]
    if not label and (source / ".git").exists():
        try:
            label = subprocess.run(["git", "-C", str(source), "describe", "--tags", "--always"], capture_output=True, text=True, timeout=10).stdout.strip()[:80]
        except (OSError, subprocess.SubprocessError):
            pass
    label = label or source.name
    spec = json.loads((home / "target.json").read_text(encoding="utf-8"))
    if spec.get("remote") or spec.get("reset"):
        raise ValueError("this target runs on another machine, where the version it runs is the deployed one: put the other version there and run the checks, instead of a retest here")
    with LOCK:
        was = last_retest(project) or {}
        if RETESTS.get(project, {}).get("state") == "running" or (was.get("pid") and pid_alive(was["pid"])):
            raise ValueError("a retest of this project is already running")
        job = {"source": str(source), "label": label, "started": now(), "state": "running", "results": {}, "target": fingerprint(project, config(project))}
        RETESTS[project] = job
        (home / "retest.json").write_text(json.dumps(job, indent=1) + "\n", encoding="utf-8")

    def go():
        env = {**os.environ, "PROJECT_VIEW_URL": f"http://127.0.0.1:{PORT}", "HADES_WORK": str(WORK)}
        try:
            child = subprocess.Popen([sys.executable, str(KIT / "vr.py"), "retest", str(home.resolve()), str(source)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
            job["pid"] = child.pid
            (home / "retest.json").write_text(json.dumps(job, indent=1) + "\n", encoding="utf-8")
            try:
                stdout, stderr = child.communicate(timeout=4 * 3600)
            except subprocess.TimeoutExpired:
                child.kill()
                stdout, stderr = child.communicate()
            done = subprocess.CompletedProcess(child.args, child.returncode, stdout, stderr)
            for row in done.stdout.splitlines():
                try:
                    r = json.loads(row)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("id"):
                    job["results"][r["id"]] = {k: str(r.get(k) or "")[:600] for k in ("result", "was", "now", "detail")}
            job["state"] = "done" if done.returncode == 0 or job["results"] else "failed"
            if job["state"] == "failed":
                job["detail"] = (done.stdout + done.stderr).strip()[-600:]
        except (OSError, subprocess.SubprocessError) as e:
            job.update(state="failed", detail=str(e)[:600])
        job["finished"] = now()
        job.pop("pid", None)
        (home / "retest.json").write_text(json.dumps(job, indent=1) + "\n", encoding="utf-8")
    threading.Thread(target=go, daemon=True).start()
    return {"retest": job}


def last_retest(project):
    try:
        job = RETESTS.get(project) or json.loads((PROJECTS / project / "retest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if job.get("state") == "running" and project not in RETESTS:  # the server stopped while it ran
        job = {**job, "state": "failed", "detail": "the server stopped before the retest finished"}
    if job.get("target") != fingerprint(project, config(project)):  # run against another target or other checks: its results are about something else
        job = {**job, "stale": True}
    return job


def pid_alive(pid):
    """Whether a process this server started is still running. On Windows os.kill(pid, 0) would end it, so there the answer is no."""
    if os.name == "nt" or not isinstance(pid, int):
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def set_project(data, create=False):
    """Set the goal, rules, direction, pause or loop settings. The target is set only with set_target, which also makes the checks build it."""
    project = check_name(data.get("project"))
    if not create and not (PROJECTS / project).is_dir():
        raise ValueError("no such project")
    problem = config_problem(project)
    if problem:  # writing now would replace the person's file with an empty one plus this change
        raise ValueError(problem)
    loop = clean_loop(data["loop"]) if "loop" in data else None
    offered = recipes()
    if loop and loop.get("recipe") and offered and loop["recipe"] not in offered:
        raise ValueError("loop.recipe must be one of: " + ", ".join(offered))
    if "direction" in data:
        if not isinstance(data["direction"], str) or len(data["direction"]) > 4000:
            raise ValueError("direction must be text of up to 4,000 characters")
    if "target" in data:  # words about the target would change the brief while the checks kept building the real one
        raise ValueError("the target is set with POST /api/target, which also gives the checks what to build")
    with LOCK:
        cfg = config(project)
        for k in ("goal", "rules"):
            if isinstance(data.get(k), str):
                cfg[k] = data[k][:2000]
        if isinstance(data.get("paused"), bool):
            cfg["paused"] = data["paused"]
        if loop is not None:  # the object sent replaces the stored one
            cfg["loop"] = loop
        if "direction" in data:
            cfg["direction"] = data["direction"].strip()
            if not cfg["direction"]:
                del cfg["direction"]
        (PROJECTS / project).mkdir(parents=True, exist_ok=True)
        save_config(project, cfg)
        load(project)
    return public_config(project)


# ---------- the brief: everything a round with no memory needs, generated from the project ----------

def brief(project, agent):
    """What one round of the loop is given, as text."""
    return plan(project, agent)[0]


def check_lines(project, cfg, gates):
    """One line for each of the project's checks, as a round is told them, and how to try an artifact on the lab machine when there is one."""
    lab = target_spec(project).get("lab")
    # A round started through sudo, or by anything that does not hand it this server's environment, has no way to know the
    # port: on another port than the usual one every distinct a round ran for itself said it could not reach the server.
    here = f"PROJECT_VIEW_URL=http://127.0.0.1:{PORT} " if PORT != 8765 and not WINDOWS else ""
    also = lambda g: "" if required(g) else "(an extra check: it runs only on what passed the checks above, and does not decide whether a result counts) "
    return [*[f'- {g["name"]}: ' + also(g) + (here + shown([fill(part, project) for part in g["command"]]) + ("" if any("{artifact}" in part for part in g["command"]) else " <artifact>")
                                             if "command" in g else "a separate round that sees only your claim and tries to refute it. It is told: " + g["refute"]) for g in gates],
            *([f'- To run an artifact against {lab} the way the checks run it against the target: ' + shown([fill(part, project) for part in ("{python}", "{kit}/vr.py", "try", "{project}")]) + " <artifact>"]
              if lab and any("vr.py" in part for g in gates for part in g.get("command", [])) else [])]


def sub_context(project):
    """What a coordinator's subagent is told besides its task: the target, the goal and the rules, and what a result has to
    pass to count. Nothing of where the project stands: the coordinator knows that, and wrote the task from it."""
    cfg = config(check_name(project))
    gates = gates_of(cfg)
    stops, hint = [g for g in gates if required(g)], str(cfg.get("artifact") or "").strip()[:600]
    # The direction is the person's word on what every round does, and a subagent is a round: three coordinators in a row
    # had to copy it into each task by hand, and the subagents whose tasks lacked it went where it forbids.
    direction = str(cfg.get("direction") or "").strip()
    return "\n".join([*([f"THE PERSON'S CURRENT DIRECTION (it outranks your task): {direction}", ""] if direction else []),
                      *[f"{k.upper()}: {cfg[k]}" for k in ("target", "goal", "rules") if isinstance(cfg.get(k), str) and cfg[k].strip()],
                      *(["", f"A RESULT COUNTS ONLY WHEN IT PASSES {'THE CHECKS, in this order' if len(stops) > 1 else 'THE CHECK'}: " + ", ".join(g["name"] for g in stops) + ".",
                         "- They run after the round, on what the coordinator claims. A check is run on an artifact" + (f": {hint}" if hint else "")
                         + ". Leave it as a file and give its path in your reply.",
                         *check_lines(project, cfg, gates),
                         "- The checks and what they read are not yours to edit. If one looks wrong, say so in your reply."] if gates else [])])


def shown(command):
    """A command as someone would type it in this machine's shell."""
    return subprocess.list2cmdline(command) if WINDOWS else shlex.join(command)


def rounds_on(project):
    """lead id -> the agent whose round is on it right now."""
    on, live = {}, working(project)
    for e in load(project):
        if e["type"] == "activity" and e.get("agent"):
            if STARTED.match(e.get("text") or ""):
                on[e["agent"]] = (e.get("data") or {}).get("frame") if isinstance(e.get("data"), dict) else None
            elif re.match(r"(?:Round|Iteration) \d+ (finished|ended badly)|Loop stopped", e.get("text") or ""):
                on.pop(e["agent"], None)
    return {f: a for a, f in on.items() if f and a in live}


HELD = {}  # (project, lead id) -> (agent, when): a lead just handed to a loop, until its round is seen to start


def in_flight(project, events, agent):
    """The leads other loops are on right now, so two rounds side by side never take the same one."""
    busy = {f for f, a in rounds_on(project).items() if a != agent}
    return busy | {f for (p, f), (a, when) in list(HELD.items()) if p == project and a != agent and time.time() - when < 120}


def plan(project, agent, hold=False):
    """(the brief, the id of the lead it gives the round or None). The model does the research; the harness keeps the
    record from its closing handoff, so every line here is about the work."""
    cfg, events = config(check_name(project)), list(load(project))
    update = next((e for e in reversed(events) if e["type"] == "note" and e.get("agent") != agent and HANDOFF.search(e.get("body") or "")), {})  # what another loop last said
    notes = [e for e in events if e["type"] == "note" and e.get("agent") == agent and e.get("body")]
    claims, gates = research(project), gates_of(cfg)
    dead = [n for n in claims if n.get("status") == "contradicted"]
    ruled = [f'- {n.get("text", "")[:300]}' + (f' (why: {n["conditions"][:200]})' if n.get("conditions") else "") for n in dead[:20]]
    live = [n for n in claims if n.get("status") not in ("contradicted", "superseded")]
    line = queue(claims)
    busy = in_flight(project, events, agent)
    free = [n for n in line if n["id"] not in busy]  # the round chooses where to go; a free lead is offered as a place to start, and binds only when the person put it first
    others = working(project) - {agent}  # a second look is worth most from another loop, which may be another model: it is left for one when one is running
    offered = next((n for n in free if not (others and doubter(n) == agent)), None) or next(iter(free), None)
    # The sweep is the target's own files, one lead each, and a round's own leads outrank every one of them. In the first real
    # runs that ended the sweep after round one: of 100 files 96 were never offered, and the file with the known fault fell from
    # 6th in the queue to 36th. So every other round of a loop is offered the best file nobody has looked at yet: one round
    # follows the evidence, the next looks somewhere new (a fuzzer's schedule does the same with its seeds).
    sweep = [n for n in free if SWEEP.match(n.get("text") or "") and n.get("origin") == "queue" and not n["attempts"]]
    if offered and not offered["priority"] and sweep and offered not in sweep and len(notes) % 2 == 1:
        offered = sweep[0]
    # The sweep is queued by size, which says nothing about where input is parsed. The rounds can tell, and are asked to, once.
    files = [n for n in line if SWEEP.match(n.get("text") or "") and n.get("origin") == "queue"]
    rank = len(files) >= 8 and all(n.get("score") in (None, 1) for n in files) and sum(1 for e in events if e["type"] == "note") < 3
    if offered and hold:
        HELD[(project, offered["id"])] = (agent, time.time())
    # The closing note is the round's memory of its last round. On a different lead it would pull this round off its own.
    before = (notes[-1].get("data") or {}).get("frame") if notes and isinstance(notes[-1].get("data"), dict) else None
    recall = notes and (before is None or before == (offered["id"] if offered else None))  # a note about a different lead would pull this round off its own
    recall = recall and not (offered and offered.get("doubt"))  # a second look is a fresh one: the note may be the very round that ruled the lead out
    stops = [g for g in gates if required(g)]
    if gates:
        hint = str(cfg.get("artifact") or "").strip()[:600]
        rounds = [g for g in gates if "command" not in g]
        rule = [f"A RESULT COUNTS ONLY WHEN IT PASSES {'THE CHECKS, in this order' if len(stops) > 1 else 'THE CHECK'}: " + ", ".join(g["name"] for g in stops) + ".",
                "- They run after the round, on every Results line. End a line with [check: <artifact>] to name what should be checked"
                + (f": {hint}" if hint else "") + ". A command check cannot run without one.",
                *(lines := check_lines(project, cfg, gates))[:len(gates)],
                "- A check sees the Results line and its artifact, and nothing else from this round."
                + (" Each line costs " + ("a full checking round." if len(rounds) == 1 else f"up to {len(rounds)} full checking rounds.") if rounds else ""),
                *lines[len(gates):],
                "- The checks and what they read are not yours to edit. If one looks wrong, say so in your Handoff."]
    else:
        rule = ["Nothing re-checks your results, so every result you report is a claim. Say what you observed and how to see it again."]
    out = [*steering(cfg, events),
           *(["YOUR CLOSING NOTE FROM YOUR LAST ROUND (your only memory of it)", notes[-1]["body"][-2000:], ""] if recall else []),
           *[f"{k.upper()}: {cfg[k]}" for k in ("target", "goal", "rules") if isinstance(cfg.get(k), str) and cfg[k].strip()],
           *([] if str(cfg.get("goal") or "").strip() else
             ["GOAL: none yet. Work from the direction above."] if str(cfg.get("direction") or "").strip() else
             ["GOAL: none yet. Do not invent work: say in your handoff that the project has no goal, and stop."]),
           "",
           # What the round is for, and nothing about how: the model does the research.
           "The person put one lead first, named at the end of this brief: start there. What else you see goes on Leads lines." if offered and offered["priority"] else
           "This round is yours: go where you think the most is to be found. The end of this brief names a place to start if nothing better calls; what you do not get to goes on Leads lines." if offered else
           "Nothing is queued, so this round is yours: find what is worth finding, however you see fit. What you do not get to goes on Leads lines.",
           *(["A Results or Ruled out line that settles a lead or claim listed below starts with its id in brackets, like [k12]."] if live else []),
           "Nobody is watching. Where only the person could decide, take the cautious option and say so on the Assumed line.",
           "",
           *rule]
    questions = [q for q in merged(events, "question").values() if q["asker"] != "you"]
    words = {}  # the answer arrives as a later event without the question's text, so take the text from where it was asked
    for e in events:
        if e["type"] == "question" and e.get("text"):
            words.setdefault(e.get("id"), e["text"])
    answered, waiting = [q for q in questions if q.get("answer")][-6:], [q for q in questions if not q.get("answer")][-6:]
    if answered:
        out += ["", "THE PERSON DECIDED (treat as fact)", *[f'- {words.get(q["id"], "")[:300]}\n  Answer: {q["answer"][:600]}' for q in answered]]
    if waiting:
        out += ["", "ASSUMPTIONS IN FORCE (earlier rounds made them in the person's place; keep to them, and do not raise them again, "
                "unless one contradicts the goal or the rules: then follow those and say so on the Assumed line)",
                *[f'- {words.get(q["id"], "")[:300]}' for q in waiting]]
    if update:
        out += ["", f'THE LATEST HANDOFF FROM ANOTHER LOOP ({update.get("agent")})', prose(update["body"][HANDOFF.search(update["body"]).start():])[:2000]]
    title = lambda n: f'- [{n["id"]}] {n.get("text", "")[:200]}' + (" (the person's priority)" if n["priority"] else "")
    by = {g["name"]: g for g in gates}

    more = lambda some, cap: [f"  and {len(some) - cap} more"] if len(some) > cap else []  # a list cut short says so

    def halted(n, indent="  ", rows=8):  # what the check a claim did not pass said, for whoever has to answer it
        got = n["checks"][n["at"]]
        said = "\n".join(indent + "  " + row for row in (got.get("detail") or "").strip().splitlines()[-rows:])[-700:]
        through = [g["name"] for g in gates[:n["standing"]]]
        word = "could not run" if n["state"] == "error" else "says it is already known" if got.get("verdict") == "known" else "said no"
        return [*([f'{indent}Passed: {", ".join(through)}.'] if through else []),
                f'{indent}Did not pass {n["at"]} ({word}) on {got.get("checked") or n.get("artifact") or "the claim alone"}' + (":\n" + said if said.strip() else ".")]

    confirmed = sorted((n for n in live if n["state"] == "confirmed"), key=lambda n: (-n["beyond"], -n["weight"]))
    if confirmed:
        out += ["", f"CONFIRMED (passed {'every required check' if len(stops) > 1 else 'the required check'}: build on these; to take one further, claim it again starting the Results line with its id)",
                *[f'- [{n["id"]}] {n.get("text", "")[:300]}' + (f' (artifact: {n["artifact"]})' if n.get("artifact") else "") + extras(n, gates) for n in confirmed[:20]], *more(confirmed, 20)]
    stopped = sorted((n for n in live if n["state"] in ("failed", "error") and n is not offered), key=lambda n: -n["standing"])
    old = [n for n in stopped if n["checks"][n["at"]].get("verdict") == "known"]  # nothing to repair: one line each, so no round finds them a second time
    stopped = [n for n in stopped if n not in old]
    if old:
        out += ["", "ALREADY KNOWN (a check found each reported elsewhere: do not claim them again, in these or other words)",
                *[f'- [{n["id"]}] {n.get("text", "")[:200]}' for n in old[:30]], *more(old, 30)]
    if stopped:
        out += ["", "CLAIMED, BUT DID NOT PASS A CHECK (repair one and claim it again, or rule it out)"]
        for n in stopped[:8]:  # with many that did not pass, each gets the check's last few lines, not all eight
            out += [f'- [{n["id"]}] {n.get("text", "")[:300]}', *halted(n, rows=8 if len(stopped) <= 3 else 3)]
        out += more(stopped, 8)
    claimed = [n for n in live if n.get("status") != "open" and n["state"] in (None, "not_checked", "checking") and n is not offered]
    out += ["", "CLAIMED, NOT YET THROUGH THE CHECKS (another round's word, nothing more)" if gates else "CLAIMED (another round's word, nothing more)", *map(title, claimed[:12]), *more(claimed, 12)] if claimed else []
    later = [n for n in line if n is not offered and n["state"] != "failed"]
    out += ["", "ALSO QUEUED (other leads: take one if it is the better place to go; not to be proposed again as leads)", *map(title, later[:20]),
            *([f"  and {len(later) - 20} more"] if len(later) > 20 else [])] if later else []
    untouched = [n for n in sweep if n is not offered and n not in later[:20]]
    if rank:
        out += ["", f"RANK THE FILES FIRST. The {len(files)} files below are queued in order of size, which says nothing about where untrusted input is parsed. "
                "Before other work, read what the entries call and what parses the input's formats, then score the files on your Leads lines: a line that starts with "
                "a queued lead's id re-scores that lead, like `[k6] [score: 4] decodes the container's blocks from the file`. Give 4 to the files that parse bytes "
                "the input controls (ten at most), 3 to those close behind, and leave the rest unnamed. The queue follows the scores from the next round on.",
                *[f'- [{n["id"]}] {n.get("text", "")[:120]}' for n in files[:100]]]
    elif untouched:
        out += ["", "FILES NOBODY HAS LOOKED AT YET (the best-scored first; a round's own leads do not replace these)", *map(title, untouched[:8]), *more(untouched, 8)]
    spent = [n for n in live if n["stalled"]]
    out += ["", "OUT OF ROUNDS (their rounds are spent, and they are still open)", *map(title, spent[:8]), *more(spent, 8)] if spent else []
    out += ["", "RULED OUT (each is one round's finding that an approach did not work, not proof that it cannot)", *ruled, *more(dead, 20)] if ruled else []
    if offered:
        mark = f'[{offered["id"]}]'
        out += ["", f'A PLACE TO START (round {offered["attempts"] + 1} of {offered["budget"]} on it' + ("; the person marked it: start here" if offered["priority"] else "") + ")",
                *thread_lines(offered),
                *([f"It is a claim that did not pass a check. Answer what the check said:", *halted(offered, ""),
                   "If the check showed it is already known or that it cannot be made to happen, rule it out; do not reword it and claim it again."]
                  if offered["state"] == "failed" else []),
                f"If you work it and cannot settle it, say what blocked you and start your Next line with {mark} and the quickest test for it."
                + ("" if offered["priority"] else " If you go elsewhere, do not name it: it stays queued and this round is not counted against it.")]
    return "\n".join(out) + "\n", offered["id"] if offered else None


def sent(project):
    """For the page's How this works: the text a research round would be sent if one started now, with what the loop
    adds to it, and what each check runs or sends, word for word. Reading it changes nothing. The checking briefs are
    shown on the newest claim, or on a stand-in when the record has none yet."""
    cfg, claims = config(check_name(project)), research(project)
    spec = importlib.util.spec_from_file_location("hades_loop", ROOT / "scripts" / "loop.py")  # what the loop adds lives with the loop
    loop = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loop)
    set_ = clean_loop(cfg.get("loop"), strict=False)
    timeout = set_.get("timeout_min", 0)
    made = [n for n in claims if n.get("status") == "supported"]
    blank = {"id": "k1", "text": "<the claim, as the round wrote it on its Results line>", "artifact": "<the file the claim named>"}
    gates = []
    for g in gates_of(cfg):
        n = (made or [blank])[-1]
        text = (shown([fill(part, project) for part in g["command"]]) + ("" if any("{artifact}" in part for part in g["command"]) else " <artifact>") if "command" in g
                else refuter_brief(n, g))
        gates.append({"name": g["name"], "kind": "command" if "command" in g else "refute", "required": required(g), "text": text})
    own = recipes().get(set_.get("recipe") or "") or {}
    try:  # whether a launch now would be a coordinator, and with how many subagents at a time
        most = team({**recipe_defaults(own), **set_}, "subagents" in set_ or "subagents" in clean_loop(own, strict=False))
    except ValueError:
        most = 0
    most = 1 if most and one_machine(project) else most
    return {"round": loop.framed(plan(project, "a new loop")[0], str(WORK / project / "<agent>"), timeout, bool(set_.get("keep_background")),
                                 loop.coordinating("python3 <sub.py> <the round's address>", most) if most else ""), "checks": gates, "example": not made}


def writeups(project, name=None):
    """The project's write-ups: explanations an assistant wrote for the person, each a Markdown file in the project's
    writeups/ folder. They are files so that they can be shared, edited and kept like any other document. They are not
    part of the record: no round reads them and no check tests them. With a name, that one with its text."""
    folder, out = PROJECTS / check_name(project) / "writeups", []
    files = sorted((f for f in folder.glob("*.md") if f.is_file() and NAME.match(f.stem)), key=lambda f: -f.stat().st_mtime)[:200] if folder.is_dir() else []
    for f in files:
        if name not in (None, f.stem):
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")[:400000]
        except OSError:
            continue
        head = next((line.lstrip("#").strip() for line in text.splitlines() if line.startswith("#") and line.lstrip("#").strip()), "")
        out.append({"name": f.stem, "title": head[:120] or f.stem.replace("-", " "), "path": str(f.resolve()),
                    "modified": dt.datetime.fromtimestamp(f.stat().st_mtime, dt.timezone.utc).isoformat(timespec="seconds"), **({"body": text} if name else {})})
    if name is not None:
        if not out:
            raise ValueError("no write-up has that name")
        return out[0]
    return out


def artifact(project, thread):
    """The file a claim names as its artifact, for a person to read on the page: up to 64 kB of it. It is served only
    from this project's own working folders (<work folder>/<project>/), whatever path the claim wrote."""
    n = next((x for x in research(check_name(project)) if x["id"] == thread), None)
    if not n or not n.get("artifact"):
        raise ValueError("that claim names no artifact")
    home = (WORK / project).resolve()
    path = Path(n.get("folder") or home, n["artifact"]).resolve()
    if home not in path.parents or not path.is_file():
        raise ValueError("the artifact is not a file in this project's working folders")
    size, raw = path.stat().st_size, path.open("rb").read(65536)
    if b"\0" in raw:  # not text: say so, and show how it starts
        return {"name": path.name, "size": size, "binary": True, "hex": raw[:512].hex()}
    return {"name": path.name, "size": size, "text": raw.decode("utf-8", "replace"), "cut": size > len(raw)}


def report(project, thread):
    """One confirmed result written up for someone outside the project: what was found, how to see it again, and
    what checked it. It is assembled from the record alone, so no model spends a round writing it, and this machine's
    own paths are taken out of what the checks printed."""
    cfg = config(check_name(project))
    n = next((x for x in research(project) if x["id"] == thread), None)
    if not n or n["state"] != "confirmed":
        raise ValueError("a report is written for a confirmed claim; name one by its id")
    def tidy(text):  # a path under this install or this person's home says nothing to a reader elsewhere, and gives away where it ran
        text = str(text)
        for here, name in sorted({(str(WORK.resolve()), "<work>"), (str(WORK), "<work>"), (str(ROOT.resolve()), "<hades>"), (str(ROOT), "<hades>")}, key=lambda x: -len(x[0])):
            text = text.replace(here, name)
        return text.replace(str(Path.home()), "~")
    gates, got = gates_of(cfg), lambda g: (n.get("checks") or {}).get(g["name"]) or {}
    ran = [g for g in gates if got(g).get("live")]
    last = lambda g: (tidy(got(g).get("detail") or "").strip().splitlines() or [""])[-1][:300]
    word = lambda g: {"passed": "passed" if "command" in g else "could not refute it", "failed": "said no", "known": "found it already reported"}.get(got(g)["verdict"], "could not run")
    kind = lambda g: "a command" if "command" in g else "a fresh round shown only the claim"
    when = max((got(g).get("ts") or "" for g in ran if required(g)), default="")[:10]
    # The heading and the first paragraph are what a program saw, in the check's own words: the fault, its place, the way
    # in. What the round wrote about it comes after, marked as the round's: a claim's wording is where a fault gets
    # called more than it was shown to be, and a reader outside has only this page to tell the two apart.
    said, rep, ex = " ".join(str(n.get("text") or "").split()), (n.get("checks") or {}).get("reproduces") or {}, (n.get("checks") or {}).get("executes") or {}
    seen = SHOWN.search(rep.get("detail") or "") if rep.get("live") and rep.get("verdict") == "passed" else None
    saw = []
    if seen:
        fault, where, entry, runs = (x.strip() for x in seen.groups())
        way = str((target_spec(project).get("entries") or {}).get(entry) or entry)
        flagged = fault.startswith("code execution through ")
        head = f"Code execution through `{way}`" if flagged else f"{fault[:1].upper()}{fault[1:]}" + (f", judged by the entry `{way}`" if where == "judged by the entry" else f" ({where}), through `{way}`")
        took = RAN.search(ex.get("detail") or "") if ex.get("live") and ex.get("verdict") == "passed" else None
        stood = AGAINST.search(ex.get("detail") or "") if took else None
        saw = ["", "What a program saw: " + (f"the input made the target start a program it was never meant to run ({where})" if flagged else "the fault above")
               + (f", {access(rep.get('detail'))}" if access(rep.get("detail")) else "") + f", in {runs} runs, through the entry `{entry}`."
               + (f' It was taken to {"remote " if took.group(1) else ""}code execution, {took.group(3)} runs on {took.group(2)}'
                  + (f", against this: {stood.group(1)[:600]}." if stood else ".") if took else
                  " It was not taken to code execution: `executes` said no." if ex.get("live") and ex.get("verdict") == "failed" and not flagged else "")
               + ("" if took or flagged else " This is a fault reproduced through an entry the project's owner declared. Whether it is a vulnerability under the target's own threat model is for its maintainers to say.")]
    out = [f"# {head if seen else said}", "",
           f'Confirmed{" on " + when if when else ""}: it passed ' + ", ".join(g["name"] for g in ran if required(g)) + "."
           + "".join(f' The extra check "{g["name"]}" {word(g)}.' for g in ran if g.get("required") is False), *saw]
    # What was studied, for someone outside the project: what it is and which version, without what is addressed to a round.
    studied = str(cfg.get("target") or "").strip().split("\n")[0].removesuffix(": the source tree your working folder starts as a copy of.")
    built = next((x for x in str(cfg.get("target") or "").split("\n") if x.startswith("Built ")), "")  # both builds: the one a sanitizer speaks on, and the one as it ships
    for label, text in (("Studied", studied), ("Looking for", str(cfg.get("goal") or "").strip()), ("How it was built", built[6:7].upper() + built[7:])):
        if text:
            out += ["", f"{label}: {tidy(text)[:2000]}"]
    if seen:
        out += ["", "## What the round said", "", "The words of the round that claimed it. No check tested them beyond what is above.", "", tidy(said)[:2000], *(["", tidy(n["body"])[:4000]] if n.get("body") else [])]
    elif n.get("body"):
        out += ["", "## What was found", "", tidy(n["body"])[:4000]]
    out += ["", "## How to see it again", ""]
    if n.get("digest") and artifact_hash(n.get("folder"), n["artifact"]) != n["digest"]:  # what is on disk now is not what the checks ran on
        out += [f'The input was the file `{Path(n["artifact"]).name}`, but that file has changed or gone since the checks ran on it, so it is not shown here. '
                "Claim it again to have the checks run on what it holds now."]
    elif n.get("artifact"):
        try:
            held = artifact(project, thread)
            out += [f'The input is the file `{held["name"]}` ({held["size"]} bytes).', ""]
            out += ["```", tidy(held["text"])[:4000].rstrip(), "```"] if "text" in held and held["size"] <= 4000 else ["It is too large or not text to print here: attach the file when you send this report."]
        except ValueError:
            out += [f'The input is the file `{Path(n["artifact"]).name}` in the round\'s folder: attach it when you send this report.']
    first = next((g for g in gates if "command" in g and required(g)), None)
    if first:
        if not any("{kit}" in part for part in first["command"]):  # the kit's own check says how to see the fault without Hades, which is what a reader outside has
            argv = [part.replace("{project}", ".") for part in first["command"]]
            argv[0] = "python3" if argv[0] == "{python}" else Path(argv[0]).name if os.path.isabs(argv[0]) else argv[0]  # the reader has their own interpreter, wherever it lives
            out += ["", "Run:", "", "```", shown(argv) + ("" if any("{artifact}" in p for p in first["command"]) else f' {Path(n.get("artifact") or "<the input>").name}'), "```"]
        if got(first).get("detail"):
            out += ["", "It printed:", "", "```", "\n".join(tidy(got(first)["detail"]).strip().splitlines()[-40:]), "```"]
    out += ["", "## What checked it", "", *[f'- **{g["name"]}** ({kind(g)}): {word(g)}.' + (f' "{last(g)}"' if last(g) and ("command" not in g or not required(g)) else "") for g in ran],
            *(["", "A fresh round that could not refute a claim is weaker evidence than a command that passed."] if any("refute" in g for g in gates) else []),
            "", f'Written by Hades from its record on {dt.datetime.now(dt.timezone.utc).date().isoformat()}.']
    return "\n".join(out) + "\n"


def spent(project):
    """What the project has cost, in the one unit Hades counts: model rounds. A research round is one; so is each
    subagent a coordinator starts, and each run of a refuter. "launch" is what the loops running now have used, against the launch's limit if it has one."""
    events, gates = load(project), {g["name"]: g for g in gates_of(config(project))}
    runs = [r for r in launched(project) if r["alive"]]
    since, limit = (LAUNCHES.get(project) or {}).get("since") if runs else None, (LAUNCHES.get(project) or {}).get("spend") if runs else None
    rounds = [e for e in events if e["type"] == "activity" and STARTED.match(e.get("text") or "")]
    subs = [e for e in events if e["type"] == "activity" and SUB_STARTED.match(e.get("text") or "")]
    checks = [e for e in events if e["type"] == "research" and e.get("source") == "gate" and "command" not in gates.get(e.get("gate"), {"command": 1})]
    seconds = sum(e["data"]["stats"]["seconds"] for e in events if e["type"] == "activity" and isinstance(e.get("data"), dict)
                  and isinstance(e["data"].get("stats"), dict) and isinstance(e["data"]["stats"].get("seconds"), (int, float)))
    return {"research": len(rounds), "subagents": len(subs), "checking": len(checks), "seconds": round(seconds),
            "confirmed": sum(1 for n in research(project) if n["bucket"] == "confirmed"),
            "launch": sum(1 for e in rounds + subs + checks if e.get("ts", "") >= since) if since else None,
            "limit": limit or None}


def over(project):
    """Why the loops on this project should start nothing more, or None: the launch has used its spend limit. Every loop
    asks before each round and each checking round, so the one limit holds however many loops there are (give or take
    the rounds already under way when it is reached)."""
    cost = spent(project)
    return f'reached the launch\'s spend limit of {cost["limit"]} model rounds' if cost["limit"] and (cost["launch"] or 0) >= cost["limit"] else None


def left(project):
    """How many more model rounds the launch running now may start, or None when it has no limit: what a coordinator
    needs to know before it writes tasks for subagents that could never start."""
    cost = spent(project)
    return max(0, cost["limit"] - (cost["launch"] or 0)) if cost["limit"] else None


def done(project):
    """Why another round would have nothing to start from, or None: the last round reported no result and no lead, and
    nothing is queued or being checked. A loop asks only after a round of its own, so every launch gets one round."""
    if any(n["bucket"] in ("queued", "checking") for n in research(project)):
        return None
    body = next((e.get("body") or "" for e in reversed(load(project)) if e["type"] == "note"), "")
    marks = [m for m in HANDOFF.finditer(body) if not body[m.end():m.end() + 3].lstrip().startswith("<")]
    if not marks:
        return None
    parts = handoff_items(body[marks[-1].start():])
    return None if parts["results"] or parts["leads"] else "the last round found nothing new and left no leads, and nothing is queued"


def status(project, base):
    """Where a project stands, as plain text: is it running and on what, how far each claim got, what is next. This is
    what an assistant reads first when the person asks it what is going on."""
    cfg, events = config(check_name(project)), list(load(project))
    if not (PROJECTS / project).is_dir():
        raise ValueError("no such project")
    claims, gates = research(project), gates_of(cfg)
    live = [n for n in claims if n.get("status") not in ("contradicted", "superseded")]
    by = lambda state: [n for n in live if n["state"] == state]
    line, ago = queue(claims), _ago
    runs, cost = launched(project), spent(project)
    alive = next((r for r in runs if r["alive"]), None)
    marks = [(i, e) for i, e in enumerate(events) if e["type"] == "activity" and re.match(r"((?:Round|Iteration) \d+ (started|finished|ended badly)|Loop stopped|A round ended without)", e.get("text") or "")]
    began = next(((i, e) for i, e in reversed(marks) if STARTED.match(e["text"])), None)
    stopped = next((e for _, e in reversed(marks) if e["text"].startswith("Loop stopped")), None)
    silent = next((i for i, e in reversed(marks) if e["text"].startswith("A round ended without")), -1)
    def round_line(i, last, running):
        mine = lambda e: e.get("agent") == last.get("agent")
        over = any(j > i and mine(e) and not e["text"].startswith("A round ended without") for j, e in marks)  # finished, ended badly, or the loop stopped
        noted = any(j > i and e["type"] == "note" and mine(e) for j, e in enumerate(events))
        given = (last.get("data") or {}).get("frame")
        on = next((n for n in claims if n["id"] == given), None)
        return ("Last round: " if over or not running else "Round ended, its checks are running now (a refuter is a full round of the model): " if noted else "Round in progress: ") \
            + f'round {last["text"].split()[1]} of this run, by {last.get("agent") or "unknown"}, started {ago(last.get("ts"))}, ' \
            + (f'offered [{on["id"]}] {on.get("text", "")[:120]} as a place to start' if on else "nothing was queued, so it chose where to look")
    # One line for each loop that is running; when none is, the last round of all.
    latest = lambda agent: next(((i, e) for i, e in reversed(marks) if STARTED.match(e["text"]) and e.get("agent") == agent), None)
    doing = [round_line(*at, True) for at in (latest(r["agent"]) for r in runs if r["alive"]) if at] if alive else [round_line(*began, False)] if began else []
    title = lambda n: f'- [{n["id"]}] {n.get("text", "")[:200]}'
    kind = lambda g: ", ".join(filter(None, ["extra, not required" if g.get("required") is False else "", "refuter" if "refute" in g else "", f'on {g["recipe"]}' if g.get("recipe") else ""]))
    out = [f'Hades project "{project}"   page: {base}/#/{project}   record: {base}/api/research?project={project}',
           "Goal: " + (str(cfg.get("goal") or "").strip() or "none set"),
           *(["Direction: " + cfg["direction"].strip()[:400]] if isinstance(cfg.get("direction"), str) and cfg["direction"].strip() else []),
           "Loop: " + ("paused by the person; " if cfg.get("paused") else "")
           + ("running as " + ", ".join(f'{r["agent"]} ({r["recipe"]}' + (f', {r["model"]}' if r.get("model") else "") + ")" for r in runs if r["alive"]) + f', up to {alive["settings"].get("rounds") or "unlimited"} rounds each' if alive else
              # A loop that outlived a restart of this server is not among those it started, but it is still at work.
              "running as " + ", ".join(sorted(working(project))) + " (started before this server was restarted, so its settings are not shown; /api/stop ends it)" if working(project) else
              "not running" + (f' ({stopped["text"].replace(" 1 rounds", " 1 round")}, {ago(stopped.get("ts"))})' if stopped else "")),
           *doing,
           *([f'Each round is a coordinator: it alone writes the handoff, and may hand work to subagents, {alive["settings"]["subagents"]} at a time'
              + (" (1 at a time here, because the target is not in containers)" if one_machine(project) and alive["settings"]["subagents"] > 1 else "") + ". A subagent is a model round."]
             if alive and alive["settings"].get("subagents") else []),
           *(["PROBLEM: " + config_problem(project) + ". The loop holds until it is fixed."] if config_problem(project) else []),
           *(["Second look: on. A lead is closed only when two rounds have ruled it out; the second is not shown the first one's reasons."] if second_look(project) else []),
           "Checks: " + (" -> ".join(g["name"] + (f" ({kind(g)})" if kind(g) else "") for g in gates) if gates else
                        "none, so every result stays a claim and nothing can be confirmed. Give the project a target (POST /api/target, see AGENTS.md): "
                        "a program has to replay a result before it counts."),
           *([reach(project)] if reach(project) else []),
           f'Spent: {cost["research"]} research round{"" if cost["research"] == 1 else "s"}' + (f', {cost["subagents"]} by subagents' if cost["subagents"] else "") + (f' and {cost["checking"]} by checks a model runs' if cost["checking"] else "") + f', for {cost["confirmed"]} confirmed.'
           + (f' This launch: {cost["launch"]} of {cost["limit"]} model rounds.' if cost["limit"] else ""),
           f'Counts: {len(by("confirmed"))} confirmed, ' + "".join(f'{sum(1 for x in by("confirmed") if ((x.get("checks") or {}).get(g["name"]) or {}).get("live") and x["checks"][g["name"]]["verdict"] == "passed")} of them also passed {g["name"]}, ' for g in gates if g.get("required") is False)
           + f'{len(by("failed")) + len(by("error"))} did not pass, {len(by("checking"))} being checked, '
           f'{len([n for n in live if n.get("status") == "supported" and n["state"] in (None, "not_checked")])} not checked, '
           f'{len([n for n in claims if n.get("status") == "contradicted"])} ruled out, {len([n for n in live if n["bucket"] == "queued"])} queued, {len([n for n in live if n["bucket"] == "out_of_rounds"])} out of rounds']
    if by("confirmed"):
        out += ["", "CONFIRMED (passed every required check; those that also passed extra checks first)",
                *[title(n) + extras(n, gates) + (f' (artifact: {n["artifact"]})' if n.get("artifact") else "")
                  for n in sorted(by("confirmed"), key=lambda n: (-n["beyond"], -n["weight"]))[:20]],
                *([f'  and {len(by("confirmed")) - 20} more'] if len(by("confirmed")) > 20 else [])]
    further = [n for n in claims if n.get("taken_further")]
    out += ["", "TAKEN FURTHER (confirmed, and now dropped for the confirmed claim that goes further)",
            *[title(n) + f' (taken further as [{n["taken_further"]}])' for n in further[:8]], *([f"  and {len(further) - 8} more"] if len(further) > 8 else [])] if further else []
    halted = sorted(by("failed") + by("error"), key=lambda n: -n["standing"])
    if halted:
        out += ["", "DID NOT PASS (a required check said no, or could not run)"]
        for n in halted[:10]:
            got = n["checks"][n["at"]]
            said = (got.get("detail") or "").strip().splitlines()
            word = "could not run" if n["state"] == "error" else "says it is already known (it is not queued again)" if got.get("verdict") == "known" else "said no"
            out += [title(n), f'  passed {n["standing"]} of {len([g for g in gates if required(g)])}; {n["at"]} {word}' + (f': {said[-1][:240]}' if said else "")]
        out += [f"  and {len(halted) - 10} more"] if len(halted) > 10 else []
    for heading, some in (("BEING CHECKED (the check runs after the current round, or at the next launch)", by("checking")),
                          ("NOT CHECKED (a round's word; no check could run on it)", [n for n in live if n.get("status") == "supported" and n["state"] in (None, "not_checked")])):
        out += ["", heading, *[title(n) + (f' (at {n["at"]})' if n.get("at") else "") + (" (marked by the person)" if n["priority"] else "") for n in some[:8]],
                *([f"  and {len(some) - 8} more"] if len(some) > 8 else [])] if some else []
    if line:
        out += ["", "QUEUE (each round is offered the first as a place to start, and may go elsewhere)", *[title(n) + f' ({n["attempts"]} of {n["budget"]} rounds spent' + ("; marked by the person" if n["priority"] else "")
                                                                                                                    + (f'; ruled out once{" by " + doubter(n) if doubter(n) else ""}, a second round decides' if n.get("doubt") else "") + ")" for n in line[:8]],
                *([f"  and {len(line) - 8} more"] if len(line) > 8 else [])]
    aside = [n for n in live if n["bucket"] == "out_of_rounds"]  # not the one whose last round is running now
    out += ["", "OUT OF ROUNDS (rounds spent, not settled)", *map(title, aside[:8])] if aside else []
    held = [q for q in merged(events, "question").values() if q["asker"] != "you" and not q.get("answer")]
    words = {}
    for e in events:
        if e["type"] == "question" and e.get("text"):
            words.setdefault(e.get("id"), e["text"])
    out += ["", "ASSUMPTIONS IN FORCE (a round made each in the person's place; answer one to overrule it)", *[f'- [{q["id"]}] {words.get(q["id"], "")[:240]}' for q in held[-8:]]] if held else []
    at, note = next(((i, e) for i, e in reversed(list(enumerate(events))) if e["type"] == "note" and HANDOFF.search(e.get("body") or "")), (-1, None))
    if note:  # its results, dead ends, assumptions and leads are all above as threads; what is left is what it did and what it would do next
        out += ["", f'LATEST HANDOFF ({note.get("agent") or "unknown"}, {ago(note.get("ts"))})',
                *(["(A later round ended without a Handoff block, so nothing was recorded from it; this is the one before.)"] if silent > at else []),
                prose(note.get("body") or note.get("text") or "")[:1200]]
    elif silent >= 0:
        out += ["", "No handoff yet: the last round ended without a Handoff block, so nothing was recorded from it."]
    view = surface_view(project)
    if view["entries"] or view["files"]:
        out += ["", f'ATTACK SURFACE (page: {base}/#/{project}/surface)',
                *[f'- way in: {e["name"]}: {e["command"]}' + ("" if any(w["entry"] == e["name"] for w in view["paths"]) else " (no fault reproduced through it)") for e in view["entries"]]]
        wc = view.get("counts")
        if wc:  # what the checks can see here at all, so that an empty map is not read as a clean target
            ex = wc["execution"]
            out += ["- can count: " + ("; ".join(f'{c["what"]} ({c["from"]})' for c in wc["counts"]) or ("only code execution" if wc["only"] else "no fault: the build line names no sanitizer and no entry script judges a run")),
                    "- cannot count: " + "; ".join(c["what"] for c in wc["not"]),
                    f'- code execution: the target starting {ex["program"]}, which executes asks for on {ex["on"]}' + (', printed as "remote code execution"' if ex.get("remote") else "") + (". " + ex["weak"] if ex.get("weak") else "")]
        for w in view["paths"][:12]:  # what a program saw: the entry, the calls in the target's own code, the fault, and whether it was taken to code execution
            ex = w["executes"]
            out.append(f'- [{w["id"]}] {" > ".join([w["entry"], *dict.fromkeys(st.get("fn") or "..." for st in w["steps"])])} > {w["fault"]} ({w["where"]}; {w["access"] + "; " if w.get("access") else ""}{STANDING.get(w["bucket"], w["bucket"])}{" " + w["at"] if w["bucket"] == "not_passed" and w["at"] else ""})'
                       + (f' > {"remote " if ex.get("remote") else ""}code execution, {ex["runs"]} on {ex["on"]}' + (f' (against: {ex["against"][:400]})' if ex.get("against") else "") if ex and ex["verdict"] == "passed" else " > not taken to code execution" if ex else ""))
        if len(view["paths"]) > 12:
            out.append(f'- and {len(view["paths"]) - 12} more reproduced faults: GET {base}/api/surface?project={project}')
    if view["files"]:
        weight = sum(u["weight"] for u in view["files"]) or 1
        share = lambda *states: round(100 * sum(u["weight"] for u in view["files"] if u["state"] in states) / weight)
        out += [f'Source files, by lines: {share("worked", "claimed", "confirmed")}% worked, {share("queued")}% only queued, {share("untouched")}% untouched. Worked means rounds were spent on a lead naming the file, not that it is sound.',
                *[f'- untouched: {u["id"]} ({u["weight"]:,})' for u in sorted((u for u in view["files"] if u["state"] == "untouched"), key=lambda u: -u["weight"])[:5]]]
    job = last_retest(project)
    if job:
        res = job.get("results") or {}
        out += ["", f'RETEST against {job["label"]} ({job["state"]}, started {ago(job.get("started"))})',
                *(["  (run against an earlier target or other checks: these results are about that, not this)"] if job.get("stale") else []),
                *[f'- [{k}] {r["result"]}' + (f': now {r["now"]}' if r.get("result") == "other" else f': {r["detail"][:200]}' if r.get("detail") and r.get("result") != "same" else "") for k, r in res.items()],
                *([f'  {job["detail"][:300]}'] if job.get("detail") else [])]
    pages = writeups(project)
    out += ["", f'WRITE-UPS (your explanations for the person, shown on the page; each is a Markdown file in {(PROJECTS / project / "writeups").resolve()})',
            *([f'- {w["name"]}.md: {w["title"]}' for w in pages[:20]] or ["- none yet"]),
            "When the person asks to understand something, answer them and save the explanation there: revise the file that covers it, or add one."]
    p = f'"project": "{project}"'
    first, best = line[0]["id"] if line else "k1", next((n["id"] for n in claims if n["bucket"] == "confirmed"), "k1")  # ids that exist here, where there are any
    out += ["", f"WHAT YOU CAN DO (each is JSON POSTed to {base}; the loop never waits for any of it)",
            f'- Queue leads: /api/leads {{{p}, "leads": ["..."]}}',
            f'- Put a lead first, with its rounds to spend again: /api/events {{{p}, "type": "research", "id": "{first}", "priority": true, "source": "you"}}',
            '- Drop a lead or a claim, or rule it out: the same, with "status": "superseded" or "contradicted" in place of priority',
            f'- Tell every round something: /api/project {{{p}, "direction": "..."}}',
            f'- Overrule an assumption: /api/events {{{p}, "type": "question", "id": "q1", "answer": "...", "source": "you"}}',
            f'- Hold or release the loop: /api/project {{{p}, "paused": true}}. Start or stop it: /api/launch or /api/stop {{{p}}} (starting spends the person\'s model usage: ask first)',
            f'- Run loops side by side, each working alone, in place of one coordinator: launch with "subagents": 0 and "workers": 2 to 4. Then add one more beside those running: /api/launch {{{p}, "add": true}} (a "recipe" there starts a different agent). Stop one: /api/stop {{{p}, "agent": "name"}}',
            f'- Hand a confirmed claim to someone outside the project: GET {base}/api/report?project={project}&id={best} gives it as Markdown, from the record',
            '- Say how many rounds a lead is worth, or reopen one: the same event as putting it first, with "score": 4 or "status": "open"',
            f'- Replay every confirmed claim against another version of the target: /api/retest {{{p}, "source": "/full/path/to/that/tree"}}',
            f"- Checks, loop settings, new projects: {base}/AGENTS.md"]
    return "\n".join(out) + "\n"


def _ago(ts):
    try:
        seconds = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(str(ts))).total_seconds()
    except (TypeError, ValueError):
        return "at an unknown time"
    return "just now" if seconds < 90 else f"{seconds / 60:.0f} min ago" if seconds < 5400 else f"{seconds / 3600:.0f} h ago" if seconds < 172800 else f"{seconds / 86400:.0f} days ago"


PROJECT_READS = ("/api/messages", "/api/events", "/api/project", "/api/checks", "/api/report", "/api/artifact", "/api/writeup",
                 "/api/research", "/api/sent", "/api/brief", "/api/terminal", "/api/run-details", "/api/surface")


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body=None, ctype="application/json"):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def local(self):
        """True when the request names this server by a local address. A page on another site can be made to resolve
        here, but it then arrives under that site's name, and is refused."""
        host = self.headers.get("Host", "")
        return not host or (re.fullmatch(r"[\w.\-\[\]:]{1,100}", host) is not None and urlparse("http://" + host).hostname in ("127.0.0.1", "::1", "localhost"))

    def do_GET(self):
        if not self.local():
            return self.reply(403, {"error": "Hades answers only on this machine's own address."})
        url = urlparse(self.path)
        arg = lambda k: (parse_qs(url.query).get(k) or [""])[0]
        if url.path in PROJECT_READS or (url.path == "/api/status" and arg("project")):  # every read about one project names one that exists
            if not NAME.match(arg("project")) or not (PROJECTS / arg("project")).is_dir():
                return self.reply(404, {"error": "no such project"})
        try:
            if url.path == "/":
                self.reply(200, (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
            elif url.path == "/AGENTS.md":
                self.reply(200, (ROOT / "AGENTS.md").read_bytes(), "text/markdown; charset=utf-8")
            elif url.path == "/api/projects":
                offered, problem = launchers(), launcher_file()[1]
                # epoch changes on every server start, so an open page knows to refetch instead of mixing two logs
                self.reply(200, [{"id": p, "config": public_config(p), "count": len(load(p)), "epoch": BOOT, "hold": hold(p),
                                  "launched": launched(p), "spent": spent(p), "writeups": writeups(p), "retest": last_retest(p), "launchers": offered, "launcherError": problem} for p in project_ids()])
            elif url.path in ("/api/terminal", "/api/run-details"):
                if url.path == "/api/run-details":
                    return self.reply(200, run_details(arg("project"), arg("agent"), arg("session"), int(arg("round") or 0)))
                tail = console_tail(arg("project"), arg("agent"), arg("session"))
                self.reply(200 if tail is not None else 404, tail or {"error": "No attached terminal."})
            elif url.path == "/api/messages":
                project = arg("project")
                with LOCK:
                    messages = list(islice((e for e in reversed(load(project)) if e["type"] == "message"), 20))
                self.reply(200, messages)
            elif url.path == "/api/events":
                events, after = load(check_name(arg("project"))), max(0, int(arg("after") or 0))
                self.reply(200, {"events": events[after:after + 5000]})
            elif url.path == "/api/project":
                self.reply(200, {**public_config(check_name(arg("project"))), "hold": hold(arg("project")), "over": over(arg("project")), "left": left(arg("project")), "done": done(arg("project"))})
            elif url.path == "/api/status":
                host = self.headers.get("Host", "")
                base = "http://" + (host if re.fullmatch(r"[\w.\-\[\]:]{1,100}", host) else f"127.0.0.1:{PORT}")
                text = status(arg("project"), base) if arg("project") else "".join(
                    f'{p}: {(config(p).get("goal") or "no goal")[:100]}   {base}/api/status?project={p}\n' for p in project_ids()) or "No projects yet.\n"
                self.reply(200, text.encode(), "text/plain; charset=utf-8")
            elif url.path == "/api/checks":
                self.reply(200, gates_pending(arg("project"), arg("agent")[:80]))
            elif url.path == "/api/report":
                self.reply(200, report(arg("project"), arg("id")[:80]).encode(), "text/markdown; charset=utf-8")
            elif url.path == "/api/artifact":
                self.reply(200, artifact(arg("project"), arg("id")[:80]))
            elif url.path == "/api/writeup":
                self.reply(200, writeups(arg("project"), arg("name")[:80]))
            elif url.path == "/api/surface":
                self.reply(200, surface_view(arg("project")))
            elif url.path == "/api/research":
                self.reply(200, research(arg("project"), arg("q")))
            elif url.path == "/api/sent":
                self.reply(200, sent(arg("project")))
            elif url.path == "/api/brief":
                text, lead = plan(arg("project"), arg("agent")[:80], hold=arg("as") == "json")
                if arg("as") == "json":  # the loop asks this way, to learn which lead its round was given
                    return self.reply(200, {"brief": text, "lead": lead, "context": sub_context(arg("project"))})
                self.reply(200, text.encode(), "text/plain; charset=utf-8")
            else:
                self.reply(404, {"error": "not found"})
        except ValueError as e:
            self.reply(400, {"error": str(e)})
        except Exception as e:  # our bug, not the caller's: say so plainly instead of hanging up
            traceback.print_exc()
            self.reply(500, {"error": f"server error: {type(e).__name__}: {e}"})

    def do_POST(self):
        # Every write starts or steers an agent that can run commands, so a web page open in the person's browser must not
        # be able to make one. A browser sends such a page's request with its Origin, and cannot send JSON across sites
        # without asking first; the loop, curl and this server's own page all pass.
        origin = self.headers.get("Origin")
        if not self.local() or (origin is not None and origin != "http://" + self.headers.get("Host", "")) or self.headers.get_content_type() != "application/json":
            return self.reply(403, {"error": "Send JSON (Content-Type: application/json) from this machine; requests from other sites are refused."})
        try:
            size = int(self.headers.get("Content-Length", 0))
            if size > 200000:
                return self.reply(413, {"error": "request is larger than 200 kB"})
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError("body must be a JSON object")
            path = urlparse(self.path).path
            if path == "/api/events":
                out = ingest({k: v for k, v in data.items() if k != "further"})  # what a claim takes further is read from a handoff, never told
            elif path == "/api/messages":
                out = ingest({**data, "type": "message"})
            elif path == "/api/project":
                out = set_project(data)
            elif path == "/api/new":
                out = new_project(data)
            elif path == "/api/target":
                out = set_target(data)
            elif path == "/api/leads":
                out = add_leads(data)
            elif path == "/api/retest":
                out = retest(data)
            elif path == "/api/launch":
                out = launch(data)
            elif path == "/api/stop":
                out = stop(data)
            else:
                return self.reply(404, {"error": "not found"})
        except ValueError as e:
            return self.reply(400, {"error": str(e)})
        except Exception as e:
            traceback.print_exc()
            return self.reply(500, {"error": f"server error: {type(e).__name__}: {e}"})
        self.reply(200, out)

    def log_message(self, *args):
        pass


def starter():
    """The first project on a fresh install, with no goal yet. The person types what to research on the page."""
    return set_project({"project": "workspace", "goal": ""}, create=True)


def migrate():
    """Move the folders loops worked in out of the install: from agent-work/ (where an agent found this install's
    AGENTS.md and CLAUDE.md on its way up) to the work folder. Each loop's folder moves on its own, so a move that was
    cut short is finished at the next start, and nothing already in the work folder is replaced. While a loop is still
    running there, nothing moves."""
    old = ROOT / "agent-work"
    if not old.is_dir():
        return
    for mark in old.glob("*/*/loop.pid"):
        try:
            if running_loop(int(mark.read_text(encoding="utf-8").split()[0]), mark.parent.parent.name, mark.parent.name):
                print(f"A loop is still running in {mark.parent}: its folders stay in {old} until it stops and the server starts again", flush=True)
                return
        except (OSError, ValueError, IndexError):
            pass
    some = False
    for part in sorted(old.iterdir()):
        for each in (sorted(part.iterdir()) if part.is_dir() and (WORK / part.name).is_dir() else [part]):  # a project already there: its loops one by one
            there = WORK / each.relative_to(old)
            if not there.exists():
                there.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(each), str(there))
                some = True
    for left in sorted((p for p in old.rglob("*") if p.is_dir()), reverse=True):
        if not any(left.iterdir()):
            left.rmdir()
    if not any(old.iterdir()):
        old.rmdir()
    if some:
        print(f"Moved the loops' working folders from {old} to {WORK}", flush=True)


def serve():
    migrate()
    print(f"Hades on http://127.0.0.1:{PORT}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    if "--dashboard" in sys.argv and not project_ids():
        starter()
    serve()
