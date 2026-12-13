#!/usr/bin/env python3
"""Run any harness against a project, round after round. The Start button on the page runs this; so can you.

  python3 scripts/loop.py my-project --agent claude-1 -- claude -p
  python3 scripts/loop.py my-project --agent other-1  -- my-harness --prompt-file {brief_file}

Each round starts the harness fresh, with the project's current brief as its prompt:
  1. Stop if a limit is reached, a file named STOP exists here, or its last round found nothing new, left no leads
     and nothing is queued. Wait while the person has the project paused.
  2. Fetch the brief from the server (instructions plus where things stand right now).
  3. Run your command. The brief is sent on its standard input. In the arguments, {brief_file} is
     replaced with the path of a file holding it, and {brief} with the text itself.
  4. Save the round's closing handoff as its note: the record is made from it.
  5. Run every check that is due on what the round claimed, and record each verdict. A check is a command (exit code 0
     passes, 2 says it could not run, any other says no) or a refuter (a harness started fresh, shown only the claim and asked to kill it). Checks run here, after
     the round's harness has ended: the agent does not report its own verdict.
  6. Report how the round ended, then go again.

With --subagents N the round is a coordinator: its brief also names a command (sub.py) that hands a task to a subagent,
a fresh run of the same harness in the same folder. The loop starts each one, N at a time, counts it against the
launch's spend limit, shows it on the terminal under its name, hands its reply back to the coordinator, and ends it
with the round. Only the coordinator's handoff is recorded. Without the flag a round works alone.

A direct "claude -p" command is shown as it works: its text, tool calls and tool results as they happen. Nothing is
sent to a round after its brief.

Everything after "--" is your harness command, exactly as you would type it. The harness needs to be
allowed to do the project's work without asking; how you grant that is specific to the harness.

Environment: PROJECT_VIEW_URL (default http://127.0.0.1:8765), and HADES_WORK (default ~/.hades/work): the folder
whose .hades/key the server made. A verdict is sent with that key; it is read only when a verdict is sent, and given
neither to the harness nor to a check.
"""
import argparse
import codecs
import socket
import shlex
import shutil
import signal
import sqlite3
import json
import os
import queue
import re
import select
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

URL = os.environ.get("PROJECT_VIEW_URL", "http://127.0.0.1:8765").rstrip("/")
WORK = Path(os.environ.get("HADES_WORK") or Path.home() / ".hades" / "work").expanduser()


def secret():
    """The key the server takes a verdict with, or "" when there is none yet (the verdict is then refused, and stays due)."""
    try:
        return (WORK / ".hades" / "key").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def call(path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    with urllib.request.urlopen(urllib.request.Request(URL + path, data, {"Content-Type": "application/json"}), timeout=15) as r:
        return r.read().decode()


def say(a, text, show=True, **extra):
    if show:
        emit(f"[loop] {text}")
    data = {"loop_session": a.session, **{k: v for k, v in extra.items() if v}}
    try:
        call("/api/events", {"project": a.project, "type": "activity", "text": text, "agent": a.agent, "harness": a.harness, "model": a.model, "data": data})
    except OSError:
        pass  # the server being briefly away must not stop the loop


OUT = threading.RLock()  # one line at a time reaches the terminal, whichever thread prints it
MAIN = []  # the Screen of the round under way, when it has one: a line from a subagent must not land inside a line of its text


def emit(text):
    """Print one whole line beside whatever the round itself is printing."""
    with OUT:
        if MAIN:
            MAIN[-1].line(text, keep=False)
        else:
            print(text, flush=True)


def cli_name(program):
    name = Path(program).name.lower()
    return name.split(".")[0] if name in ("codex", "claude", "codex.exe", "claude.exe", "codex.cmd", "claude.cmd") else ""


def resolve(command, windows=os.name == "nt"):
    """On Windows, find the program the way a shell would (claude.cmd, claude.exe). A .cmd or .bat program runs through
    cmd.exe, which cannot pass arbitrary text safely, so the brief must never be placed in its arguments."""
    if not windows:
        return command
    command = [shutil.which(command[0]) or command[0], *command[1:]]
    if command[0].lower().endswith((".cmd", ".bat")) and any("{brief}" in part for part in command[1:]):
        raise ValueError(f"{Path(command[0]).name} runs through cmd.exe, which cannot pass the brief safely as an argument; "
                         "use {brief_file} (or nothing: the brief is also sent on standard input)")
    return command


def record_input(env, stage, argv, payload, source="Captured at launch"):
    db = env.get("HADES_DETAILS_DB")
    if not db:
        return
    try:
        path = Path(db)
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
        conn = sqlite3.connect(path, timeout=2)
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS invocation
                (project TEXT, agent TEXT, session TEXT, round INTEGER, stage TEXT,
                 argv TEXT, command TEXT, stdin BLOB, source TEXT)""")
            conn.execute("INSERT INTO invocation VALUES (?,?,?,?,?,?,?,?,?)", (
                env["HADES_DETAILS_PROJECT"], env["HADES_DETAILS_AGENT"], env["HADES_LAUNCH_SESSION"],
                int(env["HADES_DETAILS_ROUND"]), stage, json.dumps(argv),
                subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv), payload, source))
            conn.commit()
        finally:
            conn.close()
    except (OSError, sqlite3.Error, KeyError, ValueError) as error:
        print(f"[loop] Run details unavailable: {error}", file=sys.stderr, flush=True)


def forward_cli(argv):
    """Forward a batch invocation after the wrapper has finished composing its input."""
    env = os.environ.copy()
    if "HADES_ORIGINAL_PATH" in env:
        env["PATH"] = env.pop("HADES_ORIGINAL_PATH")
    if sys.stdin.isatty():
        # Interactive input cannot be snapshotted before launch.
        return subprocess.call(argv, env=env)
    payload = sys.stdin.buffer.read()
    if os.name == "nt":  # CreateProcess finds only .exe by itself; claude and codex are usually .cmd shims
        argv = [shutil.which(argv[0], path=env.get("PATH")) or argv[0], *argv[1:]]
    record_input(env, "cli", argv, payload)
    # Inherit ordinary output descriptors, including the existing live terminal.
    if os.name != "nt":
        with tempfile.TemporaryFile() as stream:
            stream.write(payload)
            stream.seek(0)
            os.dup2(stream.fileno(), 0, inheritable=True)
            os.execvpe(argv[0], argv, env)
    return subprocess.run(argv, input=payload, env=env).returncode


def launch_env(a, n, argv, directory):
    env = os.environ.copy()
    if not env.get("HADES_DETAILS_DB"):
        return env
    env.update(HADES_DETAILS_PROJECT=a.project, HADES_DETAILS_AGENT=a.agent,
               HADES_DETAILS_ROUND=str(n), HADES_LAUNCH_SESSION=a.session)
    direct = cli_name(argv[0])
    if not direct:
        helper = str(Path(__file__).resolve())
        env["HADES_CAPTURE_CLI"] = helper
        if os.name == "posix":
            original = env.get("PATH", os.defpath)
            for name in ("claude", "codex"):
                program = shutil.which(name, path=original)
                if program:
                    shim = Path(directory) / name
                    prefix = shlex.join([sys.executable, helper, "--capture-cli", program])
                    shim.write_text('#!/bin/sh\nexec ' + prefix + ' "$@"\n', encoding="utf-8")
                    shim.chmod(0o700)
            env["HADES_ORIGINAL_PATH"] = original
            env["PATH"] = directory + os.pathsep + original
    return env


LEFTOVER_WAIT = 5  # seconds the output may stay open after the harness itself has exited
KEEP = 40000  # characters of a round's output kept for its note: a handoff is saved whole up to 30000 (see closing), and has to be here to be found


NOTES = "NOTES.md"  # the rounds' own notes on the target, in the folder they work in
GRACE = 3  # seconds a process gets to finish its files after SIGTERM, before SIGKILL
ROUNDS = []  # one entry per round this loop has started
KEPT = []  # with --keep-background, the families of earlier rounds; they end when the loop does


if os.name == "nt":  # job objects: the Windows way to end a process and everything it started
    import ctypes
    from ctypes import wintypes

    class _Basic(ctypes.Structure):  # JOBOBJECT_BASIC_LIMIT_INFORMATION
        _fields_ = [("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER), ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _Limits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION; IO_COUNTERS is six ULONGLONGs
        _fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", ctypes.c_ulonglong * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    for _name, _args, _result in (("CreateJobObjectW", (wintypes.LPVOID, wintypes.LPCWSTR), wintypes.HANDLE),
                                  ("SetInformationJobObject", (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD), wintypes.BOOL),
                                  ("AssignProcessToJobObject", (wintypes.HANDLE, wintypes.HANDLE), wintypes.BOOL),
                                  ("TerminateJobObject", (wintypes.HANDLE, wintypes.UINT), wintypes.BOOL),
                                  ("CloseHandle", (wintypes.HANDLE,), wintypes.BOOL)):
        getattr(_k32, _name).argtypes, getattr(_k32, _name).restype = _args, _result


def job_for(proc):
    """A kill-on-close job holding the harness and everything it starts, so even a loop killed outright takes them along.
    None if Windows refuses (an old version, or a job that forbids nesting)."""
    job, limits = _k32.CreateJobObjectW(None, None), _Limits()
    limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if job and _k32.SetInformationJobObject(job, 9, ctypes.addressof(limits), ctypes.sizeof(limits)) \
            and _k32.AssignProcessToJobObject(job, int(proc._handle)):  # 9: JobObjectExtendedLimitInformation
        return job
    error = ctypes.get_last_error()
    if job:
        _k32.CloseHandle(job)
    if not JOBLESS:
        JOBLESS.append(error)
        print(f"[loop] Windows refused a job object (error {error}); rounds end with taskkill instead, which misses "
              "processes whose parent has already exited", flush=True)
    return None


JOBLESS = []


def start(args, env, cwd=None):
    # On POSIX the harness gets its own process group, so the person's Ctrl-C reaches only the loop, which ends the round.
    return subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, cwd=cwd, start_new_session=os.name == "posix")


def processes():
    """{pid: (parent pid, process group, start time)} for every live process on POSIX; {} elsewhere or when it cannot be read."""
    table = {}
    if os.name != "posix":
        return table
    if os.path.isdir("/proc/self"):  # Linux: no child process needed
        for name in os.listdir("/proc"):
            try:
                with open(f"/proc/{name}/stat", "rb") as f:
                    fields = f.read().rsplit(b")", 1)[1].split()
                if fields[0] != b"Z":
                    table[int(name)] = (int(fields[1]), int(fields[2]), fields[19].decode())
            except (OSError, IndexError, ValueError):
                pass
        return table
    try:
        rows = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,stat=,lstart="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return table
    for row in rows.splitlines():
        parts = row.split(None, 4)
        if len(parts) == 5 and parts[0].isdigit() and parts[1].isdigit() and parts[2].isdigit() and not parts[3].startswith("Z"):
            table[int(parts[0])] = (int(parts[1]), int(parts[2]), parts[4])
    return table


class Family:
    """Every process a harness starts, learned while it runs. Claude Code gives each shell command its own process group,
    so killing the harness's group misses them, and once orphaned they can no longer be traced to the harness."""

    def __init__(self, proc):
        self.proc, self.known, self.seen = proc, {}, 0.0  # known: pid -> start time, which guards against pid reuse
        self.live, self.lock = True, threading.Lock()  # live: during its round, the harness's group names its own processes
        self.job = job_for(proc) if os.name == "nt" else None  # Windows: 0 once ended and closed

    def scan(self):
        with self.lock:  # the round's timer thread and the reader both scan
            return self._scan()

    def _scan(self):
        table, self.seen = processes(), time.time()
        children = {}
        for pid, (parent, _, _) in table.items():
            children.setdefault(parent, []).append(pid)
        alive = [pid for pid, began in self.known.items() if table.get(pid, (0, 0, None))[2] == began]
        # Anything left in the harness's own group counts too, so a child it started just before exiting is not missed.
        alive += [pid for pid, (_, group, _) in table.items() if self.live and group == self.proc.pid and pid not in alive]
        todo = alive + ([self.proc.pid] if self.proc.poll() is None else [])
        while todo:
            for pid in children.get(todo.pop(), []):
                if pid not in alive:
                    alive.append(pid)
                    todo.append(pid)
        self.known = {pid: table[pid][2] for pid in alive if pid != self.proc.pid}
        return alive

    def watch(self):  # from the round's timer thread: a process table every couple of seconds costs next to nothing
        if os.name == "posix" and time.time() - self.seen >= 2:
            self.scan()

    def end(self):
        end_all([self])


def end_all(families):
    """End each harness and everything it started: SIGTERM, then SIGKILL to whatever is left after GRACE. (Windows: the harness.)"""
    if os.name != "posix":  # Windows has no SIGTERM to give: the job ends at once
        for f in families:
            with f.lock:  # two threads may end the same round; a handle must be closed once
                if f.job:
                    _k32.TerminateJobObject(f.job, 1)
                    _k32.CloseHandle(f.job)
                    f.job = 0
                elif f.job is None and f.proc.poll() is None:
                    subprocess.run(["taskkill", "/PID", str(f.proc.pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for f in families:
            for kill, target in [(os.kill, pid) for pid in f.scan()] + [(os.killpg, f.proc.pid)] * f.live:
                try:
                    kill(target, sig)
                except OSError:
                    pass
        stop = time.time() + (GRACE if sig == signal.SIGTERM else 0)
        while time.time() < stop and any(f.proc.poll() is None or f.scan() for f in families):
            threading.Event().wait(0.2)


def finish_round(family, keep, abnormal):
    if keep and not abnormal:  # left running, but remembered so that stopping the loop still ends them
        found = family.scan()
        family.live = False  # from now on only the processes it found are its own: the group's number may be reused
        KEPT[:] = [f for f in KEPT if f.job or f.scan()] + [family] * bool(found or family.job)  # a Windows job is kept whole
    else:
        family.end()


def limit(timeout):
    return time.time() + timeout if timeout else float("inf")  # 0 means no time limit


LEFT = []  # output pipes still held by processes that earlier rounds left behind


def drain():  # one thread for the whole run reads and discards them, so those processes' writes never block or fail
    while True:
        for pipe in select.select(list(LEFT), [], [], 1)[0]:
            if not os.read(pipe.fileno(), 65536):  # its last writer has exited
                LEFT.remove(pipe)
                pipe.close()


def read_output(proc):
    """Yield the harness's output as it arrives. If the harness has exited but something it started still holds the output
    after LEFTOVER_WAIT, stop reading so the round can end; the round's end decides whether that process lives."""
    since, dropped = 0.0, threading.Event()
    if os.name == "posix":
        fd = proc.stdout.fileno()
        take = lambda: os.read(fd, 65536) if select.select([fd], [], [], 0.2)[0] else None  # None: nothing yet
    else:  # Windows pipes have no select(): a thread reads into a queue, and once abandoned discards until the output closes
        chunks = queue.Queue()

        def pump():
            try:
                while chunk := proc.stdout.read1(65536):
                    if not dropped.is_set():
                        chunks.put(chunk)
            except (OSError, ValueError):
                pass
            chunks.put(b"")

        def take():
            try:
                return chunks.get(timeout=0.2)
            except queue.Empty:
                return None
        threading.Thread(target=pump, daemon=True).start()
    while (chunk := take()) != b"":
        if chunk:
            yield chunk
        elif proc.poll() is not None:
            since = since or time.time()
            if time.time() - since > LEFTOVER_WAIT:
                dropped.set()
                if os.name == "posix":
                    LEFT.append(proc.stdout)
                    if not any(t.name == "hades-drain" for t in threading.enumerate()):
                        threading.Thread(target=drain, name="hades-drain", daemon=True).start()
                return


def lines(chunks):
    rest = b""
    for chunk in chunks:
        *whole, rest = (rest + chunk).split(b"\n")
        yield from whole
    if rest:
        yield rest


def run_harness(args, brief, timeout, env=None, keep=False, cwd=None, show=None, began=None, source="Captured at launch", extra=None):
    """Run one round. Shows the harness's output as it arrives and also returns it. Returns (exit code or reason, output).
    A subagent's run gives "show", which is handed its text instead of the terminal, and "began", which is handed its
    family, so that the round's end can end it."""
    proc = start(args, {**os.environ, **extra} if extra and env is None else env, cwd)
    family = Family(proc)
    if began:
        began(family)
    if env is not None:
        record_input(env, "cli" if cli_name(args[0]) else "wrapper", args, brief.encode("utf-8"), source)
    timed_out, done = threading.Event(), threading.Event()

    def guard(deadline=limit(timeout)):
        while not done.wait(0.2):
            family.watch()
            if time.time() > deadline:  # the person's time limit ends everything, kept processes included
                timed_out.set()
                return family.end()
    threading.Thread(target=guard, daemon=True).start()

    def feed():  # on its own thread, so a harness that prints before it reads cannot deadlock us
        try:
            proc.stdin.write(brief.encode("utf-8"))
            proc.stdin.close()
        except OSError:
            pass
    threading.Thread(target=feed, daemon=True).start()
    # Mirror flushed output even when the child has not written a newline. Keep just the
    # end of it in memory, enough to hold a whole handoff; stderr already goes directly to the launching terminal.
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    tail = ""
    try:
        for chunk in read_output(proc):
            text = decoder.decode(chunk)
            if show:
                show(text)
            else:
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
            tail = (tail + text)[-KEEP:]
    except BaseException:  # Ctrl-C or the dashboard's Stop: the harness's own group does not hear it, so end it here
        family.end()
        raise
    finally:
        done.set()
    tail = (tail + decoder.decode(b"", final=True))[-KEEP:]
    code = proc.wait()
    finish_round(family, keep, timed_out.is_set())
    # Windows programs end lines with \r\n; the saved note uses plain newlines everywhere
    return (f"timeout after {timeout / 60:g} min" if timed_out.is_set() else code), tail.replace("\r\n", "\n")


STREAM = ["--output-format", "stream-json", "--include-partial-messages", "--verbose"]
HANDOFF = """When you finish, end your final response with this block. It is saved as your only memory of this round and recorded on the page for you, so you do not need to report anything else.
Handoff: <what you did and what you observed, in a few sentences>
Results: <one line per result you are claiming, the strongest first and at most 8, or "none">
Ruled out: <one line per approach this round tested and saw fail, with what you ran or read that showed it, or "none". Not finding a way is not ruling it out: an approach that only looks impossible goes on Leads, with what you would try next. Something that turned out to be already known goes here too, with the reference>
Assumed: <anything only the person could have decided: the cautious choice you made instead, and why, or "none">
Leads: <one line per new place worth looking, most promising first, each with its quickest test and a score: [score: 4] direct evidence, [score: 3] plausible, [score: 1] a long shot; or "none">
Next: <the single most useful next step>"""


def streams(command):
    """A direct `claude -p` that takes its prompt on standard input can report its work as it happens."""
    rest = command[1:]
    return (bool(command) and cli_name(command[0]) == "claude" and any(x in ("-p", "--print") for x in rest)
            and not any(x.split("=")[0] in ("--input-format", "--output-format") for x in rest)
            and not any("{brief" in x for x in command))


class Screen:
    """Print a Claude Code event stream as a readable terminal transcript."""
    FIELDS = ("command", "file_path", "path", "pattern", "url", "query", "prompt", "description")

    def __init__(self):
        self.fresh, self.streamed, self.tail, self.lock = True, False, "", threading.RLock()
        self.started, self.calls, self.last = False, {}, None

    def write(self, text, keep=True):
        with self.lock:
            if text:
                sys.stdout.buffer.write(text.encode("utf-8", errors="replace"))
                sys.stdout.buffer.flush()
                self.fresh = text.endswith("\n")
                if keep:  # the tail is what the round said; a subagent's line shown beside it is not
                    self.tail = (self.tail + text)[-KEEP:]

    def line(self, text, keep=True):
        with self.lock:
            self.write(("" if self.fresh else "\n") + text + "\n", keep)

    def call(self, block, indent):
        given = block.get("input") if isinstance(block.get("input"), dict) else {}
        shown = next((str(given[k]) for k in self.FIELDS if given.get(k)), "") or (json.dumps(given, ensure_ascii=False) if given else "")
        shown = shown[:800] + (" ..." if len(shown) > 800 else "")
        self.calls[block.get("id")], self.last = f"{block.get('name', 'tool')}  {shown.splitlines()[0][:70] if shown else ''}".strip(), block.get("id")
        self.line(f"\n{indent}> {block.get('name', 'tool')}  " + shown.replace("\n", "\n" + indent + "    "))

    def outcome(self, block, indent):
        content = block.get("content")
        if isinstance(content, list):
            content = "\n".join(str(part.get("text", "")) if isinstance(part, dict) and part.get("type") == "text"
                                else f"({part.get('type', 'data') if isinstance(part, dict) else 'data'})" for part in content)
        rows = str(content or "(no output)").strip().splitlines() or ["(no output)"]
        more = len(rows) - 12
        rows = [row[:300] + (" ..." if len(row) > 300 else "") for row in rows[:12]] + ([f"... {more} more lines"] if more > 0 else [])
        if block.get("is_error"):
            rows[0] = "error: " + rows[0]
        asked = self.calls.pop(block.get("tool_use_id"), "")
        if asked and block.get("tool_use_id") != self.last:  # calls made together report back in their own order
            rows.insert(0, f"(from {asked})")
        self.last = None
        self.line("\n".join(f"{indent}  | {row}" for row in rows))

    def show(self, packet):
        kind, nested = packet.get("type"), bool(packet.get("parent_tool_use_id"))
        indent = "    " if nested else ""
        if kind == "system" and packet.get("subtype") == "init" and not self.started:  # it repeats on every turn
            self.started = True
            self.line(f"[claude] Session started · {packet.get('model', 'model not reported')}")
        elif kind == "stream_event" and not nested:
            event = packet.get("event") or {}
            delta = event.get("delta") or {}
            if event.get("type") == "content_block_start" and (event.get("content_block") or {}).get("type") == "text":
                self.line("")
            elif delta.get("type") == "text_delta" and delta.get("text"):
                self.write(delta["text"])
                self.streamed = True
        elif kind in ("assistant", "user"):
            content = (packet.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    self.call(block, indent)
                elif block.get("type") == "tool_result":
                    self.outcome(block, indent)
                elif block.get("type") == "text" and kind == "assistant":
                    if nested or not self.streamed:  # already on screen when it arrived as deltas
                        self.line("\n" + indent + str(block.get("text", "")).replace("\n", "\n" + indent))
                    self.streamed = False


def run_stream(args, brief, timeout, env, keep=False, screen=None, began=None, source="Captured at launch"):
    """Run one round of a direct `claude -p`, showing its work as it happens. Returns (exit code or reason, Claude's
    final reply, statistics). Nothing is sent to it after the brief. A subagent's run gives its own screen, and "began",
    which is handed its family."""
    proc = start(args, env)
    family, done, timed_out = Family(proc), threading.Event(), threading.Event()
    mine = screen is None
    if mine:
        screen = Screen()
        MAIN.append(screen)
    if began:
        began(family)
    stats, used = {"tools": 0}, set()
    if env is not None:
        record_input(env, "cli", args, brief.encode("utf-8"), source)

    def guard(deadline=limit(timeout)):
        while not done.wait(0.2):
            family.watch()
            if time.time() > deadline:
                timed_out.set()
                return family.end()
    threading.Thread(target=guard, daemon=True).start()

    def feed():
        try:
            proc.stdin.write(brief.encode("utf-8"))
            proc.stdin.close()
        except OSError:
            pass
    threading.Thread(target=feed, daemon=True).start()
    replies, results, failed = [], 0, False
    try:
        for raw in lines(read_output(proc)):
            try:  # a stray invalid byte must not cost a whole packet
                packet = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                packet = None
            if not isinstance(packet, dict):  # the CLI's own plain messages, such as a sign-in error
                screen.line(raw.decode("utf-8", errors="replace").rstrip("\r"))
                continue
            kind = packet.get("type")
            if kind == "result":
                results += 1
                replies.append(str(packet.get("result") or ""))
                failed = bool(packet.get("is_error"))
                if failed and packet.get("result"):
                    screen.line(str(packet["result"]))
                for field, key in (("total_cost_usd", "cost_usd"), ("num_turns", "turns")):
                    if isinstance(packet.get(field), (int, float)) and not isinstance(packet.get(field), bool):
                        stats[key] = packet[field]
                usage = packet.get("usage") if isinstance(packet.get("usage"), dict) else {}
                for key, fields in (("input_tokens", ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
                                    ("output_tokens", ("output_tokens",))):
                    counts = [usage[f] for f in fields if isinstance(usage.get(f), int) and not isinstance(usage.get(f), bool)]
                    if counts:
                        stats[key] = stats.get(key, 0) + sum(counts)
            else:
                if kind == "assistant":
                    content = (packet.get("message") or {}).get("content")
                    for block in content if isinstance(content, list) else []:
                        if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id") not in used:
                            used.add(block.get("id"))
                            stats["tools"] += 1
                screen.show(packet)
    except BaseException:  # Ctrl-C or the dashboard's Stop: the harness's own group does not hear it, so end it here
        family.end()
        raise
    finally:
        done.set()
        if mine:
            MAIN.remove(screen)
    code = proc.wait()
    finish_round(family, keep, timed_out.is_set())
    screen.line("")
    if "cost_usd" in stats:
        stats["cost_usd"] = round(stats["cost_usd"], 6)
    outcome = (f"timeout after {timeout / 60:g} min" if timed_out.is_set() else None) or code or (1 if failed else 0 if results else "exited without a result")
    return outcome, ("\n\n".join(r for r in replies if r) or screen.tail).replace("\r\n", "\n"), stats


COLOUR = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")  # some agents colour their labels; the labels are read as plain text
VERDICT = re.compile(r"^\s*(?:[-*]\s+)?\**\s*verdict\s*\**\s*:\s*\**\s*(refuted|known|stands)\b(?!\s*\**\s*[-:]?\s*<)", re.I | re.M)


def over(query):
    """Why this loop should start no more model rounds, or None: the launch it belongs to has used its spend limit. The
    server keeps the one count, so the limit holds for every loop of the launch, including ones added later."""
    try:
        return json.loads(call("/api/project?" + query)).get("over")
    except (OSError, ValueError, AttributeError):
        return None


def left(query):
    """How many more model rounds the launch may start, or None when it has no limit or the server cannot say."""
    try:
        room = json.loads(call("/api/project?" + query)).get("left")
    except (OSError, ValueError, AttributeError):
        return None
    return room if isinstance(room, int) and not isinstance(room, bool) else None


def run_checks(a, query, command):
    """Run the project's checks on what the round claimed. The server names, for each claim with an artifact, the next check
    it has not passed; passing one makes the next due, so ask again until nothing is. A command check passes on exit code
    0, could not run on 2 (it is run again, as an error is), and says no on any other. A refuter passes when a fresh round, shown only the claim, ends with "Verdict: stands"; "refuted" fails it,
    and "known" fails it for good (what is already known cannot be repaired). An extra check is a check the project
    marked as not required: it is run the same way, on a claim the required checks have already confirmed. A check that cannot start, runs out of time
    or (a refuter) gives no verdict is an error. Each verdict goes on the claim's thread."""
    done, silent = set(), 0
    for _ in range(10):  # at most this many checks deep
        try:
            pending = json.loads(call("/api/checks?" + query)).get("pending") or []
        except (OSError, ValueError, AttributeError):
            return
        pending = [x for x in pending if isinstance(x, dict) and (x.get("id"), x.get("check")) not in done]
        if not pending:
            return
        for item in pending:
            done.add((item.get("id"), item.get("check")))
            if not isinstance(item.get("command"), list):
                # Every claim is settled before the next research round, so that round's brief carries the verdicts. A harness
                # that twice gives no verdict is not one that can refute (a plain script, say): leave the rest due.
                if silent >= 2 or over(query):
                    continue
            artifact, limit = str(item.get("artifact") or ""), float(item.get("timeout_min") or 10) * 60
            # A check runs in the folder the claim's round worked in, where its artifact was left, whichever loop runs it.
            where = item.get("cwd") if isinstance(item.get("cwd"), str) and os.path.isdir(item["cwd"]) else None
            print(f"\n[loop] Check {item.get('check')} for [{item.get('id')}]" + (f" on {artifact}" if artifact else ""), flush=True)
            try:
                if isinstance(item.get("command"), list):
                    argv = [part.replace("{artifact}", artifact) for part in item["command"]]
                    argv = resolve(argv + ([] if any("{artifact}" in part for part in item["command"]) else [artifact]))
                    if os.name == "nt" and argv[0].lower().endswith((".cmd", ".bat")):
                        # cmd.exe would read the artifact's name, which a model wrote, as part of a command line
                        raise ValueError(f"{Path(argv[0]).name} runs through cmd.exe, which cannot be handed an artifact safely; make the check an .exe or a script run by an interpreter")
                    os.environ["HADES_CLAIM"] = str(item.get("id") or "")  # which claim this run is about, for a check that reads the record
                    code, output = run_harness(argv, "", limit, cwd=where)
                    # 0 passes; 2 is a check saying it could not run (machine or setup trouble), which is run again; any other code says no
                    verdict = "passed" if code == 0 else "error" if code == 2 or not isinstance(code, int) else "failed"
                else:  # a refuter: the harness itself, fresh, with a brief that holds only the claim
                    brief = str(item.get("brief") or "")
                    if item.get("problem"):
                        raise ValueError(str(item["problem"]))
                    harness = resolve(item["harness"]) if isinstance(item.get("harness"), list) and item["harness"] else command  # the check may run on another agent
                    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", prefix="refute-", delete=False) as f:
                        f.write(brief)
                    try:
                        code, output = run_harness([part.replace("{brief_file}", f.name).replace("{brief}", brief) for part in harness], brief, limit, cwd=where)
                    finally:
                        os.unlink(f.name)
                    said = VERDICT.findall(COLOUR.sub("", output))
                    verdict = "error" if code != 0 or not said else {"refuted": "failed", "known": "known"}.get(said[-1].lower(), "passed")
                    silent = silent + 1 if verdict == "error" else 0
                detail = output.strip() if isinstance(code, int) else f"{output.strip()}\n{code}".strip()
            except (OSError, ValueError) as e:
                verdict, detail = "error", f"the check could not be started: {e}"
            print(f"[loop] Check {item.get('check')} {verdict} for [{item.get('id')}]", flush=True)
            try:  # "gate" is the name the event keeps on disk
                call("/api/events", {"project": a.project, "type": "research", "id": item.get("id"), "source": "gate", "gate": item.get("check"),
                                     "verdict": verdict, "detail": detail[-4000:], "checked": artifact, "digest": item.get("digest") or "",
                                     "fp": item.get("fp"), "secret": secret()})
            except urllib.error.HTTPError as e:  # refused: it stays due, and the reason is worth reading (another work folder's key, checks that changed)
                print(f"[loop] The server did not record that verdict: {e.read().decode('utf-8', 'replace')[:300]}", flush=True)
            except OSError:
                pass  # the server was away: it stays due, and runs again after the next round


def clock(minutes):
    """The time of day, in UTC, that many minutes from now: a deadline a round can hold against `date -u`. Rounds given
    only a count of minutes could not tell how far in they were."""
    return time.strftime("%H:%M UTC", time.gmtime(time.time() + minutes * 60))


def framed(brief, cwd, timeout_min, keep=False, team=""):
    """The brief as the round is sent it: what the server wrote, then where the round works, when it ends, how to hand
    work to subagents when it may ("team", from coordinating), and the handoff to end with. None of these is in the
    record, and each changes what a round should do."""
    brief += (f"\nYou are working in {cwd}. It persists: earlier rounds' files are here, the next round starts from what you leave "
              "(programs included), and the checks run here on the path you name, so never overwrite an earlier artifact.\n")
    brief += ("The round is over when your reply ends: nothing wakes you again, and a reply without the block below records nothing. "
              + ("What you left running keeps running for the next round.\n" if keep else
                 "What you left running is stopped then, a container that mounts this folder included.\n"))
    if timeout_min:
        brief += (f"The round is stopped at {timeout_min:g} minutes, at {clock(timeout_min)} by `date -u`, and a stopped round leaves no handoff.\n")
    brief += (f"{NOTES} in this folder is what the rounds here have learned about the target that the next should not have to learn again "
              "(how to build and run it, the input's format, where things are, what was tried and what it showed). Read it first if it is there, "
              "and before you end add what you learned. It is your notes, not the record: nothing reads it but the next round.\n")
    return brief + (("\n" + team) if team else "") + "\n\n" + HANDOFF


# ---------- one coordinator, and the subagents it starts ----------
# With --subagents the round is a coordinator: it alone is in the loop and writes the handoff, and it may hand work to
# subagents, each a fresh run of the same harness on one task the coordinator wrote. The loop starts them, because the loop
# is what can count them against the spend limit, show them on the terminal, and end them with the round. The round reaches
# the loop through sub.py, a small program it runs from its shell, so this works with any harness that has one.

SUB = Path(__file__).with_name("sub.py")
LINGER = 300  # seconds a subagent still running is given after its coordinator's reply has ended
LATE = "REPLY.md"  # where every subagent's reply is kept whole, in its own folder: the coordinator is handed only the end of a long one
UNTOLD = "UNTOLD"  # beside it when the coordinator never saw the reply: the next round is pointed at those
MOST_SUBS = 24  # in one round, however many run at a time: a round that starts more than this is not coordinating
REPLY = 12000  # characters of a subagent's reply the coordinator is handed: the end of it, where the findings are


def coordinating(command, most, left=None, minutes=0):
    """What a coordinator is told about its subagents. "command" is how it reaches the loop, as it would type it. "left" is
    how many model rounds the launch may still start (None: no limit), and "minutes" the round's own time limit."""
    budget = ("" if left is None else
              f"The launch may start {left} more model round{'' if left == 1 else 's'}, and each subagent is one: a start past that is refused. " if left > 0 else
              "The launch has no model rounds left, so no subagent can start this round: work alone. ")
    return (f"YOU ARE THE COORDINATOR. Only you are in the loop: your handoff is all that is recorded of this round. You may hand work to subagents. "
            "Each is a fresh agent like you, in this folder, with no memory, that works on one task you write and replies to you alone.\n"
            f"  {command} start TASK_FILE ...   starts one for each file and prints its name (s1, s2, ...). "
            + ("One runs at a time here, because there is one target; the rest wait their turn." if most == 1 else f"Up to {most} run at a time; the rest wait their turn.")
            + " Put --lead k12 before the file whenever the task is on a queued lead, a second look at one included, so the round is counted against it; "
            "--lead goes with one file, so start tasks on different leads with one start call each. "
            "Each subagent is told to keep its files in its own folder, sub/round-N/<its name>/, so name no other folder in a task; "
            "it is also told the person's direction, the target, the goal and the checks, so a task need not repeat them.\n"
            f"  {command} wait                  returns when one has finished, or after 100 seconds (--seconds N for longer, if your shell allows a command that long): "
            "it prints each new reply, and who is still running. Call it again until none is.\n"
            f"  {command} stop s2               ends one.\n"
            "A subagent is told the target, the goal and the checks, and nothing else of this brief, so write each task to stand alone: where to look, "
            "what would settle it, what is already known. Each costs a model round. Use them where the work divides: several leads at the same time, "
            "a long dig that would fill your own context, a fresh attempt to break a claim before you make it. What one replies is its word and nothing more: "
            "nothing of it is recorded or checked until you put it on your own Results, Ruled out or Leads lines, so run what it left before you claim it.\n"
            # Each line below answers something the first real runs lost model rounds to.
            + budget + "Give each subagent a different place: one queued lead each, named with --lead, and no two on the same file "
            "unless a claim there already passed the checks. A lead is ruled out only by a subagent that reached the code it names: one that could not build "
            "an input for it has settled nothing, and goes back on Leads.\n"
            "Do not end your reply while a subagent is running: what it would have said is lost to this round. Call wait until none is"
            + (f", and start nothing in the last ten minutes of your {minutes:g}" if minutes else "") + ". wait also says how long the round has left. "
            "Each reply is also kept whole in the subagent's folder, sub/round-N/<name>/REPLY.md. A subagent's result is not in the record until it is on your Results line: "
            "run the checks on its artifact yourself and claim it. A subagent still running when your reply ends is given a few minutes to finish; its reply is then saved under sub/ for the next round to read, "
            "and is recorded nowhere.\n")


def sub_brief(name, n, task, context, cwd, minutes, lead=""):
    """What a subagent is sent: who it is, what a round is told of the target and its checks, the coordinator's task, and where it works."""
    folder = f"sub/round-{n}/{name}"
    return (f"You are a subagent. The coordinator of round {n} wrote the task below, and your final reply goes to it and to nobody else.\n\n"
            + (context.strip() + "\n\n" if context.strip() else "")
            + "YOUR TASK" + (f" (lead [{lead}])" if lead else "") + "\n" + task.strip() + "\n\n"
            f"You are working in {cwd}, the coordinator's folder, and other subagents may be working in it at the same time. "
            f"Put every file you make under {folder}/ (create it), whatever folder the task names, and change nothing outside it. "
            f"{NOTES} there is what earlier rounds learned about the target: read it first if it is there, and leave it as it is.\n"
            + (f"You are stopped at {minutes:.0f} minutes, at {clock(minutes)} by `date -u`, and a stopped subagent replies nothing: reply before then, whatever other time the task names.\n" if minutes else "")
            + "This machine's memory is shared with the other subagents: give a container that runs many inputs a limit (`--memory=1g`), and run one at a time.\n"
            "An artifact that holds its input as input_hex can be checked from any folder; an input_file is read from beside the artifact's own JSON file.\n"
            "Your reply is all the coordinator sees of your work, and nothing is recorded from it. Say what you ran and what you saw, word for word where it "
            "matters (the command, the first lines of the fault), the path of each file worth keeping, and what you did not get to. "
            "Not finding a way is not showing there is none: say which it was.\n")


class SubScreen(Screen):
    """A subagent's `claude -p` on the terminal: one line for each tool call, under its name. Its text is kept, not shown."""

    def __init__(self, name):
        super().__init__()
        self.name = name

    def write(self, text, keep=True):
        with self.lock:
            self.tail = (self.tail + text)[-KEEP:]

    def call(self, block, indent):
        given = block.get("input") if isinstance(block.get("input"), dict) else {}
        shown = next((str(given[k]) for k in self.FIELDS if given.get(k)), "")
        emit(f"[{self.name}] > {block.get('name', 'tool')}  {shown.splitlines()[0][:160] if shown else ''}".rstrip())

    def outcome(self, block, indent):
        pass


class SubLines:
    """Any other harness's subagent on the terminal: what it prints, a line at a time, under its name."""

    def __init__(self, name):
        self.name, self.rest = name, ""

    def __call__(self, text):
        *whole, self.rest = (self.rest + text).split("\n")
        for row in whole:
            emit(f"[{self.name}] {COLOUR.sub('', row).rstrip()[:300]}")


class Subs:
    """The subagents of one round: a listener on this machine that the coordinator's sub.py talks to, and the runs it starts.
    The address holds a key made for the round, which only the coordinator's brief names, so a subagent cannot start its own."""

    def __init__(self, a, n, command, live, env, most, deadline, context, query, lead):
        self.a, self.n, self.command, self.live, self.env = a, n, command, live, env
        self.deadline, self.context, self.query, self.lead = deadline, context, query, lead
        self.jobs, self.threads, self.changed, self.closed = {}, [], threading.Condition(), False
        self.slots, self.key, self.ending = threading.Semaphore(most), uuid.uuid4().hex[:20], False
        subs = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                try:
                    if self.path != "/" + subs.key:
                        raise LookupError
                    asked = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 1 << 20)).decode("utf-8"))
                    said = {"start": subs.start, "wait": subs.wait, "stop": subs.stop}[asked.pop("do")](**asked)
                except LookupError:
                    return self.send_error(404)
                except (ValueError, TypeError) as error:
                    said = {"error": str(error)}
                body = json.dumps(said).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
                subs.told(said.get("finished") or [])  # only once it was sent: a reply that never arrived is given again

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/{self.key}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def start(self, task="", lead="", minutes=0):
        if not isinstance(task, str) or not task.strip():
            raise ValueError("the task is empty: write what the subagent should do")
        if len(task) > 20000:
            raise ValueError("the task is over 20000 characters: say where to look and what would settle it, and leave the rest in a file it can read")
        lead = str(lead or "").strip().strip("[]")
        if lead and not re.fullmatch(r"[\w.-]{1,80}", lead):
            raise ValueError("--lead takes a lead's id as the brief shows it, like k12")
        if not isinstance(minutes, (int, float)) or isinstance(minutes, bool) or minutes < 0:
            raise ValueError("--minutes takes a number of minutes")
        with self.changed:
            if self.closed or self.ending:
                raise ValueError("the round is over")
            if len(self.jobs) >= MOST_SUBS:
                raise ValueError(f"this round has started {MOST_SUBS} subagents, the most one round may: work with what they found")
            # Asked here, so that "started" is never said of one that cannot run. Those already waiting their turn are counted,
            # because each will be a model round when it starts.
            queued = sum(1 for j in self.jobs.values() if j["state"] == "waiting")
            room = left(self.query)
            if room is not None and room - queued <= 0:
                raise ValueError("not started: the launch's spend limit leaves no model round for it"
                                 + (f" ({queued} already waiting their turn will use what is left)" if queued and room > 0 else ""))
            job = {"id": f"s{len(self.jobs) + 1}", "task": task, "lead": lead, "minutes": minutes, "state": "waiting", "reply": "", "outcome": "",
                   "began": 0.0, "ended": 0.0, "family": None, "told": False, "stats": {}}
            self.jobs[job["id"]] = job
            thread = threading.Thread(target=self.work, args=(job,), daemon=True)
            self.threads.append(thread)
        thread.start()
        return {"id": job["id"]}

    def end(self, job, outcome, reply="", stats=None):
        with self.changed:
            job.update(state="done", outcome=str(outcome), reply=reply, ended=time.time(), stats=stats or {})
            self.changed.notify_all()

    def work(self, job):
        name = job["id"]
        with self.slots:
            if self.closed or self.ending or job["state"] == "done":  # stopped, or the round ended, while it waited its turn
                return job["state"] == "done" or self.end(job, "not started: the round ended")
            why = over(self.query)
            if why:  # a subagent is a model round, and counts against the launch's limit like any other
                return self.end(job, f"not started: {why}")
            left = self.deadline - time.time()
            timeout = min(x for x in (job["minutes"] * 60, left, float("inf")) if x > 0) if left > 0 else 1
            timeout = 0 if timeout == float("inf") else timeout
            brief = sub_brief(name, self.n, job["task"], self.context, os.getcwd(), timeout / 60, job["lead"])
            with self.changed:
                job.update(state="running", began=time.time())
            # Counted when it starts, as a round is: against the launch's spend, and against its lead unless that is the round's own.
            say(self.a, f"Subagent {name} started (round {self.n})", frame=job["lead"] if job["lead"] != self.lead else None, task=job["task"].strip()[:300])
            code, output, stats = "could not start", "", {}
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", prefix="brief-", delete=False) as f:
                f.write(brief)
            try:
                if os.name == "posix":
                    os.chmod(f.name, 0o644)
                argv = [part.replace("{brief_file}", f.name).replace("{brief}", brief) for part in self.command]
                hold = lambda family: job.update(family=family)
                if self.live:
                    code, output, stats = run_stream(argv[:1] + STREAM + argv[1:], brief, timeout, self.env, screen=SubScreen(name), began=hold, source=f"Subagent {name}")
                else:
                    code, output = run_harness(argv, brief, timeout, self.env, show=SubLines(name), began=hold, source=f"Subagent {name}")
            except OSError as error:
                code = f"could not start ({error})"
            finally:
                os.unlink(f.name)
            if job["state"] == "done":  # stopped by the coordinator, which was told so then
                return
            stats = {"seconds": round(time.time() - job["began"], 1), **stats}
            reply = COLOUR.sub("", output).strip()
            saved = ""
            if reply:  # whole, where the coordinator and the next round can read it: wait hands over only the end of a long one
                try:
                    folder = Path("sub") / f"round-{self.n}" / name
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / LATE).write_text(reply + "\n", encoding="utf-8")
                    saved = f"\n(the whole reply is in {folder.as_posix()}/{LATE})" if len(reply) > REPLY else ""
                except OSError:
                    pass
            reply = ("... " if len(reply) > REPLY else "") + reply[-REPLY:] + saved
            self.end(job, "the round ended" if self.closed else code, reply, stats)
            say(self.a, f"Subagent {name} " + ("stopped: the round ended" if self.closed else "finished (exit 0)" if code == 0 else f"ended badly ({code})"), stats=stats)

    def wait(self, seconds=100, ids=()):
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or not isinstance(ids, (list, tuple)):
            raise ValueError("wait takes --seconds N and subagents' names")
        unknown = [x for x in ids if x not in self.jobs]
        if unknown:
            raise ValueError(f"no subagent named {unknown[0]} in this round")
        until, named = time.time() + max(0, min(seconds, 3600)), lambda j: not ids or j["id"] in ids
        with self.changed:
            while True:
                # Each reply is handed over once; asked for by name, it is handed over again.
                fresh = [j for j in self.jobs.values() if j["state"] == "done" and named(j) and (ids or not j["told"])]
                active = [j for j in self.jobs.values() if j["state"] != "done" and named(j)]
                if fresh or not active or self.closed or time.time() >= until:
                    break
                self.changed.wait(min(1, max(0.05, until - time.time())))
            now = time.time()
            return {"minutes_left": round((self.deadline - now) / 60, 1) if self.deadline != float("inf") else None,
                    "finished": [{"id": j["id"], "outcome": j["outcome"], "reply": j["reply"], "minutes": round((j["ended"] - j["began"]) / 60, 1) if j["began"] else 0} for j in fresh],
                    "running": [{"id": j["id"], "state": j["state"], "minutes": round((now - j["began"]) / 60, 1) if j["began"] else 0} for j in active]}

    def told(self, finished):
        with self.changed:
            for item in finished:
                self.jobs[item["id"]]["told"] = True

    def stop(self, ids=()):
        if not isinstance(ids, (list, tuple)) or not ids:
            raise ValueError("stop takes the names of the subagents to end")
        unknown = [x for x in ids if x not in self.jobs]
        if unknown:
            raise ValueError(f"no subagent named {unknown[0]} in this round")
        ended = []
        for job in [self.jobs[x] for x in ids if self.jobs[x]["state"] != "done"]:
            ran = job["state"] == "running"
            self.end(job, "stopped by the coordinator")
            job["told"] = True
            if job["family"]:
                job["family"].end()
            if ran:
                say(self.a, f"Subagent {job['id']} stopped by the coordinator")
            ended.append(job["id"])
        return {"stopped": ended}

    def close(self):
        """The round is over: end every subagent still running, and say what the round's subagents cost. One that is
        running is first given a little time to finish, up to the round's own limit: in the first real runs a quarter of
        a coordinator's model rounds went to subagents that were ended unheard when its reply ended. What such a one
        replies is saved in its folder for the next round to read. It is recorded nowhere, as no subagent's reply is."""
        with self.changed:
            self.ending = True  # nothing more starts
            for job in self.jobs.values():
                if job["state"] == "waiting":
                    job.update(state="done", outcome="not started: the round ended", ended=time.time())
            until = min(self.deadline, time.time() + LINGER)
            while any(j["state"] == "running" for j in self.jobs.values()) and time.time() < until:
                self.changed.wait(1)
            for job in self.jobs.values():
                if job["state"] == "done" and job["reply"] and not job["told"]:
                    try:
                        folder = Path("sub") / f"round-{self.n}" / job["id"]
                        folder.mkdir(parents=True, exist_ok=True)
                        if not (folder / LATE).exists():
                            (folder / LATE).write_text(job["reply"] + "\n", encoding="utf-8")
                        (folder / UNTOLD).write_text("", encoding="utf-8")
                        job["told"] = True
                    except OSError:
                        pass
            self.closed = True
            self.changed.notify_all()
        end_all([j["family"] for j in self.jobs.values() if j["state"] == "running" and j["family"]])
        for thread in self.threads:
            thread.join(GRACE + LEFTOVER_WAIT + 5)
        end_all([j["family"] for j in self.jobs.values() if j["state"] == "running" and j["family"]])  # one that was only just starting
        self.server.shutdown()
        self.server.server_close()
        ran = [j for j in self.jobs.values() if j["began"]]
        total = {"subagents": len(ran)} if ran else {}
        for key in ("cost_usd", "input_tokens", "output_tokens", "tools"):
            counts = [j["stats"][key] for j in ran if isinstance(j["stats"].get(key), (int, float))]
            if counts:
                total[key] = round(sum(counts), 6)
        return total


def containers(folder):
    """The running containers that mount this folder. A fuzzer or a server a round starts in a container is its
    background process too, and no signal to the round's own processes reaches it: it would outlive the round and the loop."""
    try:
        return subprocess.run(["docker", "ps", "-q", "--filter", f"volume={folder}"], capture_output=True, text=True, timeout=20,
                              stdin=subprocess.DEVNULL).stdout.split()
    except (OSError, subprocess.SubprocessError):  # no Docker here, or it is not running: then there is nothing of the kind
        return []


def end_containers(folder):
    found = containers(folder)
    if found:
        print(f"[loop] Stopping {len(found)} container{'' if len(found) == 1 else 's'} the round left running on this folder", flush=True)
        try:
            subprocess.run(["docker", "rm", "-f", *found], capture_output=True, timeout=120, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass


def closing(output):
    """What is saved of a round: from its last Handoff marker on, so a long handoff keeps its head; else the end of what it printed."""
    text = COLOUR.sub("", output).strip()
    marks = [m.start() for m in re.finditer(r"^[ \t]*(?:[-*#]+[ \t]*)?(?:\*\*|__)?[ \t]*handoff[ \t]*(?:\*\*|__)?[ \t]*:", text, re.I | re.M)]
    return text[marks[-1]:][:30000] if marks else text[-6000:]


def main():
    try:
        run_loop()
    finally:  # however the loop ends, the processes kept between rounds end with it
        end_all(KEPT)
        KEPT.clear()
        if ROUNDS:  # only where a round has worked: this folder is then the loop's own
            end_containers(os.getcwd())


def run_loop():
    p = argparse.ArgumentParser(description="Run a harness against a Hades project, nonstop.",
                                usage="loop.py PROJECT [options] -- HARNESS COMMAND ...")
    p.add_argument("project")
    p.add_argument("--agent", default=os.environ.get("PROJECT_VIEW_AGENT") or socket.gethostname(), help="this agent's name on the page")
    p.add_argument("--harness", help="label shown on the page (default: the command's name)")
    p.add_argument("--model", help="model name shown on the page (default: taken from a --model in the harness command)")
    p.add_argument("--max-iterations", type=int, default=0, help="stop after this many (default: no limit)")
    p.add_argument("--max-hours", type=float, default=0, help="stop after this long (default: no limit)")
    p.add_argument("--timeout-min", type=float, default=0, help="end one round after this many minutes (default 0: no limit)")
    p.add_argument("--pause", type=float, default=5, help="seconds between rounds (default 5)")
    p.add_argument("--subagents", type=int, default=0, help="make each round a coordinator that may hand work to subagents, this many at a time (default 0: a round works alone)")
    p.add_argument("--keep-background", action="store_true", help="leave processes the agent started running between rounds; they still end when a round hits its time limit or the loop stops")
    # Split at the first "--" ourselves, so the harness command can contain any flags it likes.
    argv = sys.argv[1:]
    cut = argv.index("--") if "--" in argv else len(argv)
    a, command = p.parse_args(argv[:cut]), argv[cut + 1:]
    if not command:
        p.error("give the harness command after --, for example:  -- claude -p")
    if not sys.stdout.isatty():  # the dashboard reads this log as UTF-8, whatever the platform's own encoding
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    a.session = os.environ.get("HADES_LAUNCH_SESSION") or uuid.uuid4().hex
    a.harness = a.harness or os.path.basename(command[0])
    if not a.model and "--model" in command[:-1]:  # most harnesses take the model this way; report it so the page can show it
        a.model = command[command.index("--model") + 1]
    try:
        command = resolve(command)
    except ValueError as error:
        p.error(str(error))
    live = streams(command)  # a direct `claude -p` reports its work as it happens; any other program's output is shown as it prints
    # The dashboard's Stop sends SIGTERM on POSIX; Ctrl-Break is its Windows console cousin. Either way the finally clauses
    # then end the round. (Killed outright on Windows, the loop's job handles close and take the round with them.)
    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: sys.exit(143))
    print("[loop] This run: " + ", ".join(filter(None, [
        f"up to {a.max_iterations} rounds" if a.max_iterations else "rounds until stopped",
        f"for at most {a.max_hours:g} hours" if a.max_hours else "",
        f"{a.timeout_min:g} min limit per round" if a.timeout_min else "no time limit per round",
        "keeps background processes between rounds" if a.keep_background else "stops background processes when a round ends",
        f"each round is a coordinator with up to {a.subagents} subagent{'' if a.subagents == 1 else 's'} at a time" if a.subagents > 0 else "",
        f"model {a.model}" if a.model else ""])), flush=True)
    query = urllib.parse.urlencode({"project": a.project, "agent": a.agent})
    started, n, failures = time.time(), 0, 0
    finish = lambda text: say(a, text)

    while True:
        if os.path.exists("STOP"):
            return finish("Loop stopped: found a STOP file")
        if a.max_iterations and n >= a.max_iterations:
            return finish(f"Loop stopped: reached {a.max_iterations} round{'' if a.max_iterations == 1 else 's'}")
        if a.max_hours and time.time() - started > a.max_hours * 3600:
            return finish(f"Loop stopped: reached {a.max_hours:g} hours")
        try:
            state = json.loads(call("/api/project?" + query))
            if state.get("hold"):  # the person paused the project
                print(f"[loop] on hold: {state['hold']}; checking again in 15 s", flush=True)
                time.sleep(15)
                continue
            if state.get("over"):  # the launch this loop belongs to has used its spend limit
                return finish(f"Loop stopped: {state['over']}")
            if n and state.get("done"):  # after a round of its own: another would start from the same nothing
                return finish(f"Loop stopped: {state['done']}")
            brief, lead, context = call("/api/brief?" + query + "&as=json"), None, ""
            try:  # the server also says which lead it gave the round, so the round's note can be counted against it
                given = json.loads(brief)
                brief, lead, context = given["brief"], given.get("lead"), str(given.get("context") or "")
            except (ValueError, KeyError, TypeError):
                pass
        except (OSError, ValueError) as e:
            print(f"[loop] cannot reach {URL} ({e}); retrying in 15 s", flush=True)
            time.sleep(15)
            continue

        n += 1
        # Where it is working, and for how long: neither is in the record, and both change what a round should do.
        # The next round knows only the handoff and this folder, so both are where anything worth keeping has to go.
        subs, client, team = None, None, {}
        if a.subagents > 0:
            # The round runs sub.py from a copy beside its brief: a recipe may run the harness as an account that cannot read this install.
            with tempfile.NamedTemporaryFile("wb", suffix=".py", prefix="hades-sub-", delete=False) as c:
                c.write(SUB.read_bytes())
            client = c.name
            if os.name == "posix":
                os.chmod(client, 0o644)
            subs = Subs(a, n, command, live, None, a.subagents, limit(a.timeout_min * 60), context, query, lead)
            reach = [sys.executable if os.name == "nt" else "python3", client, subs.url]
            late = sorted(str(p.with_name(LATE)) for p in Path("sub").glob(f"round-{n - 1}/*/{UNTOLD}")) if n > 1 else []
            room = left(query)  # asked before this round is counted, and this round is one of them
            brief = framed(brief, os.getcwd(), a.timeout_min, a.keep_background,
                           coordinating(subprocess.list2cmdline(reach) if os.name == "nt" else shlex.join(reach), a.subagents,
                                        None if room is None else max(0, room - 1), a.timeout_min)
                           + ("Subagents of your last round replied after it had ended. Nothing of what they said is recorded; read it before you hand the same work out again: "
                              + ", ".join(late) + "\n" if late else ""))
        else:
            brief = framed(brief, os.getcwd(), a.timeout_min, a.keep_background)
        ROUNDS.append(n)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", prefix="brief-", delete=False) as f:
            f.write(brief)
        if os.name == "posix":
            os.chmod(f.name, 0o644)  # a recipe may run the harness as another account, which has to be able to read its brief
        say(a, f"Round {n} started", frame=lead)  # with a lead the round settles it; without one it widens ("frame" is its name in the record)
        began, stats = time.time(), {}
        try:
            argv = [part.replace("{brief_file}", f.name).replace("{brief}", brief) for part in command]
            if live:
                argv = argv[:1] + STREAM + argv[1:]
            with tempfile.TemporaryDirectory(prefix="hades-launch-") as directory:
                env = launch_env(a, n, argv, directory)
                if subs:
                    subs.env = env
                try:
                    if live:
                        code, output, stats = run_stream(argv, brief, a.timeout_min * 60, env, a.keep_background)
                    else:
                        code, output = run_harness(argv, brief, a.timeout_min * 60, env, a.keep_background)
                finally:  # however the round ended, its subagents end with it, while what they were started with is still there
                    team = subs.close() if subs else {}
        except OSError as e:
            return finish(f"Loop stopped: could not start the harness ({e})")
        finally:
            os.unlink(f.name)
            if client:
                os.unlink(client)
        stats = {"seconds": round(time.time() - began, 1), **stats}
        for key, value in team.items():  # what the round's subagents used is part of what the round cost
            stats[key] = round(stats.get(key, 0) + value, 6) if isinstance(stats.get(key, 0), (int, float)) else value
        if not a.keep_background:
            end_containers(os.getcwd())
        if output.strip():  # keep the harness's own account of the round where the person can read it
            try:
                call("/api/events", {"project": a.project, "type": "note", "agent": a.agent, "harness": a.harness,
                                     "key": f"Round {n} · {a.agent} · {time.strftime('%Y-%m-%d %H:%M')}",
                                     "data": {"loop_session": a.session, "cwd": os.getcwd(), **({"frame": lead} if lead else {})}, "body": closing(output)})
            except OSError:
                pass
        run_checks(a, query, command)  # also after a round that printed nothing: what is still due is due all the same

        if code == 0:
            say(a, f"Round {n} finished (exit 0)", stats=stats)
            failures = 0
            time.sleep(a.pause)
        else:  # back off, so a harness that fails instantly does not spin
            failures += 1
            wait = min(300, a.pause * 2 ** failures)
            say(a, f"Round {n} ended badly ({code}); waiting {wait:g} s before the next", stats=stats)
            time.sleep(wait)


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["--capture-cli"]:
            sys.exit(forward_cli(sys.argv[2:]))
        main()
    except KeyboardInterrupt:
        print("\n[loop] stopped by Ctrl-C")
