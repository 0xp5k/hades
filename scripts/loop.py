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
        print(f"[loop] {text}", flush=True)
    data = {"loop_session": a.session, **{k: v for k, v in extra.items() if v}}
    try:
        call("/api/events", {"project": a.project, "type": "activity", "text": text, "agent": a.agent, "harness": a.harness, "model": a.model, "data": data})
    except OSError:
        pass  # the server being briefly away must not stop the loop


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


def run_harness(args, brief, timeout, env=None, keep=False, cwd=None):
    """Run one round. Shows the harness's output as it arrives and also returns it. Returns (exit code or reason, output)."""
    proc = start(args, env, cwd)
    family = Family(proc)
    if env is not None:
        record_input(env, "cli" if cli_name(args[0]) else "wrapper", args, brief.encode("utf-8"))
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
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
            tail = (tail + decoder.decode(chunk))[-KEEP:]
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

    def write(self, text):
        with self.lock:
            if text:
                sys.stdout.buffer.write(text.encode("utf-8", errors="replace"))
                sys.stdout.buffer.flush()
                self.fresh = text.endswith("\n")
                self.tail = (self.tail + text)[-KEEP:]

    def line(self, text):
        with self.lock:
            self.write(("" if self.fresh else "\n") + text + "\n")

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


def run_stream(args, brief, timeout, env, keep=False):
    """Run one round of a direct `claude -p`, showing its work as it happens. Returns (exit code or reason, Claude's
    final reply, statistics). Nothing is sent to it after the brief."""
    proc = start(args, env)
    family, screen, done, timed_out = Family(proc), Screen(), threading.Event(), threading.Event()
    stats, used = {"tools": 0}, set()
    if env is not None:
        record_input(env, "cli", args, brief.encode("utf-8"))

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


def framed(brief, cwd, timeout_min, keep=False):
    """The brief as the round is sent it: what the server wrote, then where the round works, when it ends, and the
    handoff to end with. None of these is in the record, and each changes what a round should do."""
    brief += (f"\nYou are working in {cwd}. It persists: earlier rounds' files are here, the next round starts from what you leave "
              "(programs included), and the checks run here on the path you name, so never overwrite an earlier artifact.\n")
    brief += ("The round is over when your reply ends: nothing wakes you again, and a reply without the block below records nothing. "
              + ("What you left running keeps running for the next round.\n" if keep else
                 "What you left running is stopped then, a container that mounts this folder included.\n"))
    if timeout_min:
        brief += (f"The round is stopped at {timeout_min:g} minutes, and a stopped round leaves no handoff.\n")
    brief += (f"{NOTES} in this folder is what the rounds here have learned about the target that the next should not have to learn again "
              "(how to build and run it, the input's format, where things are, what was tried and what it showed). Read it first if it is there, "
              "and before you end add what you learned. It is your notes, not the record: nothing reads it but the next round.\n")
    return brief + "\n\n" + HANDOFF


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
            brief, lead = call("/api/brief?" + query + "&as=json"), None
            try:  # the server also says which lead it gave the round, so the round's note can be counted against it
                given = json.loads(brief)
                brief, lead = given["brief"], given.get("lead")
            except (ValueError, KeyError, TypeError):
                pass
        except (OSError, ValueError) as e:
            print(f"[loop] cannot reach {URL} ({e}); retrying in 15 s", flush=True)
            time.sleep(15)
            continue

        n += 1
        # Where it is working, and for how long: neither is in the record, and both change what a round should do.
        # The next round knows only the handoff and this folder, so both are where anything worth keeping has to go.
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
                if live:
                    code, output, stats = run_stream(argv, brief, a.timeout_min * 60, env, a.keep_background)
                else:
                    code, output = run_harness(argv, brief, a.timeout_min * 60, env, a.keep_background)
        except OSError as e:
            return finish(f"Loop stopped: could not start the harness ({e})")
        finally:
            os.unlink(f.name)
        stats = {"seconds": round(time.time() - began, 1), **stats}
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
