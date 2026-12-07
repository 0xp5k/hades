#!/usr/bin/env python3
"""The checks of a Hades project: programs that decide whether a claimed vulnerability is real, and how far it goes.
Hades runs them on each claim's artifact; a round may run them on its own work first.

  vr.py reproduces PROJECT ARTIFACT   exit 0: the input makes the target fault in its own code, the same three runs of three
  vr.py distinct   PROJECT ARTIFACT   exit 0: no earlier claim in the record shows the same fault
  vr.py executes   PROJECT ARTIFACT   exit 0: the input makes the target, built as it ships, run a program it was never meant to
  vr.py build      PROJECT            build the target now and run every entry once on an empty input (the check of a new target)
  vr.py try        PROJECT ARTIFACT   the same runs on the lab machine, for a round's own use: it records nothing
  vr.py retest     PROJECT TREE       replay every confirmed claim on TREE, another version of the source built the same way:
                                      one JSON line per claim, its result same, other, none, unclear or error. It changes no verdict.

Exit 0: passed. Exit 1: the check ran and said no (a problem with the artifact itself is a no too). Exit 2: the check could
not run (Docker, the build, ssh, the reset, the Hades server, or anything unexpected): it is worth running again.

PROJECT is the project's folder. Its target.json says what the target is:

  {"image": "gcc:14",                        a Linux container image that can build the target, or "none" (see below)
   "source": "src",                          the source tree, a folder beside target.json
   "build": "make CFLAGS='-g -fsanitize=address,undefined'",     run once in the tree, in the container, with no network
   "release": "make",                        optional: the build as it ships, with no sanitizers, for executes
   "entries": {"cli": "./tool /in"},         how untrusted bytes reach the target: each a command run in the built tree,
                                             with the input at /in. These are the only ways in, so they are the threat model.
   "harness": ["harness.c"],                 optional: files in the tree that are not the target's own code
   "remote": "user@vm",                      optional, with "image": "none": the machine the target runs on, reached by ssh
   "system": "windows",                      optional, with "remote": that machine runs Windows (PowerShell over ssh)
   "reset": "virsh snapshot-revert vm clean",  optional, with "image": "none": run here before every run, to put things back
   "as": "hades-exploit",                    optional, with "remote": the account on this machine every entry runs as (see below)
   "lab": "root@lab-vm",                     optional, with "remote": a copy of that machine that is the rounds' own
   "lab_reset": "virsh snapshot-revert lab clean",  optional, with "lab": what puts the lab machine back
   "program": "/opt/hades-win",              optional, with "remote": where the program is put there, if not /tmp/hades-win
   "seconds": 20, "max_bytes": 1048576}      optional limits on one run and on one input

ARTIFACT is a JSON file a round wrote: {"entry": "cli", "input_hex": "..."}, with "input_text" or "input_file" (a path
beside the artifact) in place of "input_hex". For executes it may also hold "exploit_hex", "exploit_text" or
"exploit_file": a second input through the same entry, for the build as it ships, which must show the same fault as the
input on the sanitizer build.

A fault is a sanitizer report (AddressSanitizer, MemorySanitizer, UndefinedBehaviorSanitizer) whose first frame in the
source tree is outside the harness files. A target with no sanitizer to speak for it can have an entry that judges the
run itself and writes one line, "<kind> in <where>", to the file named by $HADES_FAULT. A hang, a leak and running out
of memory are not faults.

Code execution is shown one way: in every run a small program exists at /tmp/hades-win, and it leaves a mark only this
kit can read. A run in which the target was made to start it has executed what the input chose, and no input can
leave the mark itself, because the mark holds a number made for that run. On the sanitizer build that is a fault like
any other (a command injection has no sanitizer report); executes asks for it on the build as it ships. When it
passes it also prints an "AGAINST:" line: how the program the entry starts was built (position-independent or at fixed
addresses, a stack protector, RELRO, a non-executable stack, fortified calls) and whether the machine randomizes
addresses, read from the program and the machine. "build" prints the same for each entry before any round.

Nothing a round wrote runs on this machine: the build and every run happen in a container with no network, and only
the input's bytes cross into it.

With "image": "none" there is no container: the tree is copied to a folder of its own on this machine, built there, and
every entry is run there. That is for a machine that is itself thrown away afterwards (a VM), and for an entry that
has to reach another machine: a script that sends the input to a service on another VM and writes the $HADES_FAULT
line when the property it guards is broken.

When the target runs on another machine, "remote" names it. The program is then planted there, over ssh, before each
run, and the flag it leaves is read back the same way: until the flag comes back from that machine, nothing has been
executed on it. "reset" is run here before every run, so each one meets the machine as it should be; without it a run
meets whatever the last one left. One run with an empty input comes first, and a flag that comes back from that one
means the machine is not as it should be. On a Windows machine ("system": "windows") the program is
C:\\Users\\Public\\hades-win.cmd and everything else is the same.

In an entry's command {host} is the machine's name: the target's when a check runs it, the lab's for "try". An entry
may run its input as a program ("python3 /in {host} 8080"): an exploit that talks to the target, which fixed bytes
cannot do. That program must not be able to log in to the target itself, so such a target names "as": an account on
this machine that holds no key to the target. Every entry is run as it, through "sudo -n -u", and before the runs
that count the check tries to log in to the target as that account: if that works, a flag from there would prove
nothing, and the check does not run. "lab" names a second machine set up like the target, which rounds may log in
to, debug on and break; the checks never use it, and "try" runs an artifact against it the way the checks run one
against the target.
"""
import base64
import hashlib
import json
import os
import posixpath
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

KINDS = ("heap-buffer-overflow", "stack-buffer-overflow", "global-buffer-overflow", "dynamic-stack-buffer-overflow", "container-overflow",
         "heap-use-after-free", "stack-use-after-return", "stack-use-after-scope", "double-free", "attempting free", "attempting double-free",
         "alloc-dealloc-mismatch", "use-of-uninitialized-value", "SEGV", "stack-overflow", "negative-size-param", "memcpy-param-overlap",
         "strcpy-param-overlap", "bad-free", "BUS", "FPE", "ILL")
FRAME = re.compile(r"^\s*#\d+ 0x[0-9a-f]+ in (.+?) (/\S+?):(\d+)(?::\d+)?[ \t]*$", re.M)  # the name may hold spaces: Parser::run(int, char const*)
STACK = re.compile(r"(?:^[ \t]*#\d+ .*\n?)+", re.M)  # one stack of a report: its rows, one after another


def bare(name):
    """A function's name as a fault is told apart by: without its parameter list (a C++ or Rust frame prints one), on
    one line, and with no | in it, which is what parts the fields of a check's verdict line."""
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
LINE = re.compile(r"^REPRODUCES: (.+?) \| ", re.M)  # what identifies a fault, in the line reproduces ends with
VERDICT = re.compile(r"^(?=\s*(?:REPRODUCES|EXECUTES|DISTINCT):)", re.M)
KEEP = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "TMPDIR", "SSH_AUTH_SOCK")  # all an entry gets of this machine's environment with "image": "none"


class Bad(ValueError):
    """The artifact itself is wrong: the check says no."""


def options(secret, halt):
    """What every run is told: where the sanitizer's report and the entry's fault line go, under names the input cannot
    know, and the exit status the undefined-behaviour sanitizer stops with, which the target cannot know either."""
    logs = f"log_path=/hades-out/san-{secret}:exitcode={halt}"
    return {"ASAN_OPTIONS": f"detect_leaks=0:allocator_may_return_null=1:{logs}", "MSAN_OPTIONS": logs,
            "UBSAN_OPTIONS": f"print_stacktrace=1:halt_on_error=1:{logs}", "HADES_FAULT": f"/hades-out/fault-{secret}"}


def tame(text):
    """Text the target had a hand in, made unable to pass for a check's own verdict line."""
    return VERDICT.sub("> ", "\n".join(text.splitlines()))
WIN, EXEC = "/tmp/hades-win", "code execution"  # the program a run proves code execution by starting, and what that fault is called
FAR = r"C:\Users\Public\hades-win.cmd"  # the same program on a Windows machine, where any account may write and run it
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]


def planted(t):
    """Where the program is, on the machine the target runs on."""
    return FAR if t.get("system") == "windows" else t.get("program") or WIN


def host(t):
    """The name of the machine the target runs on, as an entry reaches it: what {host} stands for."""
    return (t.get("remote") or "").rpartition("@")[2]


# What runs an entry as another account: as that account it can end what the entry started, which this one cannot.
RUNNER = "import os,signal,subprocess,sys\np=subprocess.Popen(['sh','-c',sys.argv[2]],start_new_session=True)\n" \
         "try:\n c=p.wait(timeout=float(sys.argv[1]))\nexcept subprocess.TimeoutExpired:\n os.killpg(p.pid,signal.SIGKILL);sys.exit(124)\n" \
         "sys.exit(c if c>=0 else 128-c)"


# What ends everything the other account is running. It is told who asked, and does nothing as that account itself.
SWEEP = "import os,signal,sys\nif os.getuid()!=int(sys.argv[1]):\n try:\n  os.kill(-1,signal.SIGKILL)\n except OSError:\n  pass"


def whoami():
    """The name of the account running this, from its user id and not from the environment, which anyone can set."""
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):
        import getpass
        return getpass.getuser()


def sweep(sudo):
    """End every process of the account entries run as: what one run left behind must not be there for the next, where
    it could send its own input at the target while another claim's check runs."""
    if sudo:
        try:
            subprocess.run([*sudo, sys.executable, "-c", SWEEP, str(os.getuid())], capture_output=True, stdin=subprocess.DEVNULL, timeout=30,
                           env={k: v for k, v in os.environ.items() if k != "SSH_AUTH_SOCK"})
        except (OSError, subprocess.TimeoutExpired):
            pass


def other(t):
    """The account entries run as, when it is not the one running this: ["sudo", "-n", "-u", account, "--"], else []."""
    return ["sudo", "-n", "-u", t["as"], "--"] if t.get("as") and t["as"] != whoami() else []


def plant(t, mark):
    """Put the program on the other machine, with this run's flag in it, and clear any flag left there. The machine
    says so itself: a run made with no program there could only say no, whatever the input does."""
    if t.get("system") == "windows":
        said = far(t, powershell(f"Remove-Item -ErrorAction SilentlyContinue '{FAR}.flag'; Set-Content -NoNewline -Encoding ascii -Path '{FAR}' -Value '@>\"{FAR}.flag\" echo {mark}'; "
                                 f"if ((Get-Content -Raw '{FAR}') -match '{mark}') {{ 'planted' }}"))
    else:
        at = shlex.quote(planted(t))  # the flag is written for anyone to replace: the account the target runs as may not be the one that reads it
        said = far(t, f"rm -f {at}.flag; cat > {at} && chmod 755 {at} && echo planted", f"#!/bin/sh\numask 0\nprintf %s {mark} > {at}.flag\n".encode())
    if "planted" not in said:
        raise ValueError(f'could not put {planted(t)} on {t["remote"]}: the account the checks log in with has to be able to write it there')


def taken(t):
    """The flag the program left on the other machine, if the target started it; and the program is taken away."""
    if t.get("system") == "windows":
        return far(t, powershell(f"if (Test-Path '{FAR}.flag') {{ (Get-Content -Raw '{FAR}.flag').Trim() }}; Remove-Item -ErrorAction SilentlyContinue '{FAR}', '{FAR}.flag'")).strip()
    at = shlex.quote(planted(t))
    return far(t, f"cat {at}.flag 2>/dev/null; rm -f {at} {at}.flag 2>/dev/null").strip()


def powershell(script):
    """A PowerShell script as one ssh command that means the same whatever shell answers on the other side."""
    return "powershell -NoProfile -NonInteractive -EncodedCommand " + base64.b64encode(script.encode("utf-16-le")).decode()
IN = re.compile(r"(?<![\w./-])/in(?![\w./-])")  # the input's place in an entry's command


def sh(command, cwd, seconds, env=None, sudo=(), clean=True):
    """One command on this machine: (exit code or None if it ran out of time, its standard output, its standard error).
    With sudo (see other) it runs as another account, with only what env names of this one's environment, and that
    account's own watcher ends it when its time is up: this account may not signal another's processes."""
    if os.name == "nt":
        raise ValueError('"image": "none" builds and runs the target on this machine, which needs a POSIX shell; name a container image instead')
    argv = [*sudo, "env", *[f"{k}={v}" for k, v in (env or {}).items() if k not in ("HOME", "USER", "LOGNAME", "SSH_AUTH_SOCK")],
            sys.executable, "-c", RUNNER, str(seconds), command] if sudo else ["sh", "-c", command]
    if sudo and env:  # whatever the sudo policy keeps, the other account is not handed this one's ssh agent
        env = {k: v for k, v in env.items() if k != "SSH_AUTH_SOCK"}
    p = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    try:
        out, err = p.communicate(timeout=seconds + 20 if sudo else seconds)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)  # the whole group: an entry may have started others
        except PermissionError:  # the other account's, and its watcher did not end them
            pass
        sweep(sudo)  # timed out with something of that account still running: here even a trial run ends it
        p.communicate()
        return None, "", ""
    if clean:  # an entry that ended may have left something running: nothing of that account outlives a run that counts
        sweep(sudo)
    out, err = out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
    if sudo and p.returncode == 124:
        return None, "", ""
    if sudo and p.returncode == 1 and err.startswith("sudo:"):
        raise ValueError(f"cannot run an entry as {sudo[3]}: {err.strip()[-300:]} (this account needs to run commands as it with sudo and no password)")
    return p.returncode, out, err


def far(t, script, data=b""):
    """One line of shell on the machine the target runs on, over ssh: what it printed."""
    try:
        done = subprocess.run([*SSH, t["remote"], script], input=data, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ValueError(f'cannot reach {t["remote"]} over ssh: {e}')
    if done.returncode == 255:
        raise ValueError(f'cannot reach {t["remote"]} over ssh: {done.stderr.decode("utf-8", "replace").strip()[-300:]}')
    return done.stdout.decode("utf-8", "replace")


def local(src, place, build):
    """The target built on this machine: a copy of the tree at place/work, the build run in it. Built once and kept; a
    second caller waits for the first."""
    import fcntl
    place.mkdir(parents=True, exist_ok=True)
    with open(place / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not (place / "built").is_file():
            shutil.rmtree(place / "work", ignore_errors=True)
            shutil.copytree(src, place / "work", symlinks=True)
            code, out, err = sh(build, place / "work", 3600)
            if code != 0:
                raise ValueError(((err or out)[-3000:] if code is not None else "the build did not finish in an hour"))
            (place / "built").write_text("")
    return place / "work"


def docker(*args, **kw):
    try:
        return subprocess.run(["docker", *args], capture_output=True, **kw)
    except FileNotFoundError:
        raise ValueError("docker is not installed; the target is built and run in a Linux container")


def target(project):
    """(the project's folder, its target.json), checked."""
    home = Path(project).resolve()
    try:
        t = json.loads((home / "target.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"cannot read {home / 'target.json'}: {e}")
    ok = isinstance(t, dict) and all(isinstance(t.get(k), str) and t[k].strip() for k in ("image", "source", "build")) \
        and isinstance(t.get("entries"), dict) and t["entries"] and all(isinstance(k, str) and isinstance(v, str) and v.strip() for k, v in t["entries"].items())
    if not ok:
        raise ValueError('target.json needs "image", "source", "build" and "entries" (a name for each command that takes the input at /in)')
    if not (home / t["source"]).is_dir():
        raise ValueError(f'the source tree {home / t["source"]} is not there')
    t["harness"] = [h for h in (posixpath.normpath(x.replace("\\", "/")).strip("/") for x in t.get("harness") or [] if isinstance(x, str) and x.strip()) if h != "."]
    for key in ("remote", "reset"):
        if t.get(key) is not None and not (isinstance(t[key], str) and t[key].strip() and t["image"] == "none"):
            raise ValueError(f'"{key}" goes with "image": "none": a container here has no network to reach another machine')
    if t.get("remote") and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@:-]*", t["remote"]):
        raise ValueError('"remote" is an ssh destination, like user@vm')
    if t.get("system") is not None and not (t["system"] == "windows" and t.get("remote")):
        raise ValueError('"system" may only be "windows", and says what the "remote" machine runs')
    for key, shape, what in (("as", r"[a-z_][a-z0-9_-]{0,31}", "an account on this machine, which every entry is run as"), ("lab", r"[A-Za-z0-9_][A-Za-z0-9_.@:-]*", "an ssh destination, like user@lab-vm"),
                             ("program", r"/[\w.+-]+(?:/[\w.+-]+)*", "the full path the program is put at on the other machine")):
        if t.get(key) is not None and not (isinstance(t[key], str) and re.fullmatch(shape, t[key]) and t.get("remote")):
            raise ValueError(f'"{key}" goes with "remote" and is {what}')
    if t.get("program") and t.get("system"):
        raise ValueError('"program" is for a machine that is not Windows: there the program is ' + FAR)
    if t.get("lab_reset") is not None and not (isinstance(t["lab_reset"], str) and t["lab_reset"].strip() and t.get("lab")):
        raise ValueError('"lab_reset" goes with "lab": the command that puts the lab machine back')
    if t.get("lab") == t.get("remote") and t.get("lab"):
        raise ValueError('"lab" is a second machine: the one the rounds may change, which the checks never use')
    for key, default, most in (("seconds", 20, 3600), ("max_bytes", 1 << 20, 1 << 28)):
        t[key] = min(t[key], most) if isinstance(t.get(key), int) and not isinstance(t.get(key), bool) and t[key] > 0 else default
    return home, t


def held(src):
    """What a source tree holds, as one hash: each file's path and contents. Not its size and time: a file changed
    and set back to its old time is another tree, and has to be built again."""
    tree = hashlib.sha256()
    for p in sorted(src.rglob("*")):
        if p.is_file():
            one = hashlib.sha256()
            with open(p, "rb") as f:
                for piece in iter(lambda: f.read(1 << 20), b""):
                    one.update(piece)
            tree.update(f"{p.relative_to(src).as_posix()}\0{one.hexdigest()}\n".encode())
    return tree.hexdigest()


def image(home, t, build=None):
    """The built target: the name of a container image, with the tree copied to /work and the build run there with no
    network, or with "image": "none" the folder on this machine it was built in. It is built on first use and kept
    until what the tree's files hold, the build command or the base image's name changes. build is the sanitizer build unless given."""
    src, tree = home / t["source"], held(home / t["source"])
    seal = lambda how: hashlib.sha256(json.dumps([t["image"], how, tree]).encode()).hexdigest()[:16]
    name, build = re.sub(r"[^a-z0-9_.-]", "-", home.name.lower()), build or t["build"]
    if home.resolve() not in src.resolve().parents:  # another version of the tree (a retest): built under a name of its own
        name += "-other"
    if t["image"] == "none":
        # Each account keeps its own built copies: a round that runs as another account builds one too ("try"), and neither can write the other's.
        kept, mine = Path(tempfile.gettempdir()).resolve() / f"hades-kit-built-{os.getuid()}", {f"{name}-{seal(how)}" for how in (t["build"], t.get("release")) if how}
        if kept.exists() and kept.stat().st_uid != os.getuid():
            raise ValueError(f"{kept} belongs to another account, so what is built there cannot be trusted: remove it")
        for old in kept.glob(name + "-*"):  # only the builds of the tree as it is now are kept
            if re.fullmatch(re.escape(name) + "-[0-9a-f]{16}", old.name) and old.name not in mine:
                shutil.rmtree(old, ignore_errors=True)
        try:
            return local(src, kept / f"{name}-{seal(build)}", build)
        except ValueError as e:
            shutil.rmtree(kept / f"{name}-{seal(build)}", ignore_errors=True)
            raise ValueError(f"could not build the target on this machine:\n{e}")
    tag = f"hades-kit-{name}:{seal(build)}"
    if docker("image", "inspect", tag).returncode:
        made = docker("build", "-q", "-t", tag, "--network", "none", "-f", "-", str(src), text=True, timeout=3600,
                      input=f'FROM {t["image"]}\nCOPY . /work\nWORKDIR /work\nRUN {json.dumps(["sh", "-c", build])}\n')
        if made.returncode:
            raise ValueError(f'could not build the target in {t["image"]}:\n{(made.stderr or made.stdout)[-3000:]}')
    return tag


def run(t, tag, command, data=b""):
    """One command in the built tree, in a fresh container with no network and no privileges, the input at /in; or,
    where the target was built on this machine, there. (exit code or None if it ran out of time, everything it printed,
    its standard error alone, the sanitizer's own report file, the entry's fault line, whether the target started the
    program at WIN)."""
    with tempfile.TemporaryDirectory(prefix="hades-kit-") as tmp:
        tmp = str(Path(tmp).resolve())
        out, given, win, name, mark = Path(tmp, "out"), Path(tmp, "in"), Path(tmp, "win"), "hades-kit-" + uuid.uuid4().hex[:12], secrets.token_hex(16)
        secret, halt = secrets.token_hex(8), 3 + secrets.randbelow(120)  # 3 to 122: not 0, 1, 2, nor what a shell or a signal gives
        # With "as" an entry may be the claim's own program, so nothing it could write is read: no report, no fault line. Only the flag counts.
        env = {} if t.get("as") else options(secret, halt)
        seconds, remote, back = t["seconds"], t.get("remote"), ""
        out.mkdir()
        given.write_bytes(data)
        os.chmod(tmp, 0o755), os.chmod(out, 0o777), os.chmod(given, 0o644)  # whoever the image runs as can read the input and write its report
        if isinstance(tag, Path):
            import fcntl
            with open(tag.parent / "win.lock", "w") as lock:  # WIN is one place on this machine, so one run at a time has it (the lock is in this account's own folder: another account cannot hold it)
                fcntl.flock(lock, fcntl.LOCK_EX)
                if t.get("reset") and sh(t["reset"], tag, 900)[0] != 0:
                    raise ValueError(f'the reset command did not succeed, so the run would not have met the target as it should be: {t["reset"]}')
                if remote:  # the proof lives where the target does
                    plant(t, mark)
                else:
                    Path(WIN).write_text(f"#!/bin/sh\nprintf %s {mark} > {shlex.quote(tmp + '/out/executed')}\n")
                    os.chmod(WIN, 0o755)
                try:
                    code, said, err = sh(IN.sub(lambda m: shlex.quote(tmp + "/in"), command).replace("{host}", host(t)), tag, seconds,
                                         {**{k: v for k, v in os.environ.items() if k in KEEP or k.startswith("LC_")}, **{k: v.replace("/hades-out", tmp + "/out") for k, v in env.items()}},
                                         other(t) if remote else (), clean=not t.get("practice"))
                finally:
                    if remote:
                        back = taken(t)
                    else:
                        os.unlink(WIN)
            said, tree = said + err, lambda text: text.replace(str(tag) + "/", "/work/")  # frames name the tree the same way wherever it was built
        else:
            win.write_text(f"#!/bin/sh\nprintf %s {mark} > /hades-out/executed\n")
            os.chmod(win, 0o755)
            argv = ["run", "--rm", "--name", name, "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--memory", "2g", "--pids-limit", "512",
                    "-v", f"{given}:/in:ro", "-v", f"{win}:{WIN}:ro", "-v", f"{out}:/hades-out", *[x for k, v in env.items() for x in ("-e", f"{k}={v}")],
                    "-w", "/work", "--entrypoint", "sh", tag, "-c", command]
            tree = lambda text: text
            try:
                done = docker(*argv, timeout=seconds + 15)
                code, err = done.returncode, done.stderr.decode("utf-8", "replace")
                if code == 125 and err.lstrip().startswith(("docker:", "Cannot connect", "Error response")):
                    raise ValueError(f"docker could not start the run: {err.strip()[-300:]}")
                said = done.stdout.decode("utf-8", "replace") + err
            except subprocess.TimeoutExpired:
                docker("rm", "-f", name)
                code, said, err = None, "", ""
        said, err = tree(said), tree(err)
        report = tree("".join(p.read_text(encoding="utf-8", errors="replace") for p in sorted(out.glob(f"san-{secret}.*"))))
        line = (out / f"fault-{secret}").read_text(encoding="utf-8", errors="replace").strip().splitlines()[:1] if (out / f"fault-{secret}").is_file() else []
        if t.get("as"):
            report, line = "", []
        ran = back == mark or ((out / "executed").is_file() and (out / "executed").read_text(encoding="utf-8", errors="replace") == mark)
    return code, said, err, report, line[0].strip() if line else "", ran, halt


def fault(t, code, said, err, report, line, ran=False, halt=None):
    """What one run showed: ((what identifies the fault, where it is), the report) or (None, why it is not a fault).
    The sanitizers write their report to a file of their own, so a target that echoes its input cannot forge one; but
    the undefined-behaviour sanitizer linked beside the address sanitizer writes to standard error, so its report is
    read there too, only from a run that exited with halt, the status it was told for that run alone."""
    if code is None and not ran:
        return None, f'no answer in {t["seconds"]} s (a hang is not a fault here)'
    if t.get("as") and not ran:
        return None, f'the target did not start {planted(t)} (exit {code}). Entries here run as {t["as"]} and may be the claim\'s own program, so nothing an entry writes is read as a fault: only that program starting counts' \
            + (f": {said.strip()[-300:]}" if said.strip() else "")
    if line:  # the entry judged the run itself
        kind, _, where = line.replace("|", "¦").partition(" in ")
        return (f"{kind.strip()[:120]} in {where.strip()[:120] or '?'}", ""), line
    memory = re.search(r"(?:ERROR|WARNING): (?:Address|Memory)Sanitizer: (.+?)(?: on | \(|:|$)", report, re.M)
    ub = re.compile(r"^(\S+?):(\d+):\d+: runtime error: (.+)$", re.M)  # alone it writes to its file; beside the address sanitizer, to stderr
    undefined, source = ub.search(report), report
    if not undefined and halt is not None and code == halt:
        # The last one: the sanitizer stops the run at its own report, so anything the target echoed of its input came before it.
        undefined, source = next(iter(reversed(list(ub.finditer(err)))), None), err
    if memory:
        kind = next((k for k in KINDS if memory.group(1).startswith(k)), None)
        if not kind:
            return None, f"the sanitizer reported {memory.group(1)!r}, which is not a fault here"
        stack = STACK.search(report[memory.start():])  # the first stack: the bad access itself, not where the memory was allocated or freed
        frames = FRAME.findall(stack.group(0)) if stack else []
    elif undefined:
        kind = "undefined: " + re.sub(r"0x[0-9a-f]+|\d+", "N", undefined.group(3))[:80]
        report = source[undefined.start():]
        stack = STACK.search(report)
        frames = (FRAME.findall(stack.group(0)) if stack else []) or [("?", undefined.group(1) if undefined.group(1).startswith("/") else "/work/" + undefined.group(1), undefined.group(2))]
    else:
        if ran:  # no sanitizer speaks for a command injection: the target starting a program the input chose is the fault
            return (EXEC, f"the target started {planted(t)}"), f"The input made the target start {planted(t)}, a program it was never meant to run."
        if "Sanitizer: " in err:
            return None, "a sanitizer wrote its report to standard error instead of its log file, where it cannot be told from the target's own output"
        return None, f"no sanitizer report (exit {code})" + (f": {said.strip()[-300:]}" if said.strip() else "")
    own = [(bare(fn), file[len("/work/"):], n) for fn, file, n in frames if file.startswith("/work/")]
    if not own:
        return None, f"{kind}, but no frame of it is in the source tree (the build needs -g, so that frames name its files)"
    fn, file, n = own[0]
    file = posixpath.normpath(file)
    if any(file == h or file.startswith(h + "/") for h in t["harness"]):  # the first frame in the tree must be the target's own code
        return None, f"{kind}, but in the harness ({fn} in {file}), not in the target's own code"
    return (f"{kind} in {fn}", f"{file}:{n}"), report


def manifest(path, t):
    """(entry name, the input's bytes, the exploit input's bytes or None) from the artifact a round wrote."""
    path = Path(path)
    try:
        given = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Bad(f"cannot read the artifact as JSON: {e}")
    names = list(t["entries"])
    entry = given.get("entry", names[0] if len(names) == 1 else None) if isinstance(given, dict) else None
    if entry not in t["entries"]:
        raise Bad('the artifact needs "entry": one of ' + ", ".join(names))

    def read(kind):
        file = None
        try:
            if kind + "_hex" in given or kind + "_text" in given:
                data = bytes.fromhex(given[kind + "_hex"]) if kind + "_hex" in given else given[kind + "_text"].encode("utf-8")
            else:
                file = path.parent / given[kind + "_file"]
                if file.is_file():  # not a device or a pipe, which would never end
                    with open(file, "rb") as f:
                        data = f.read(t["max_bytes"] + 1)  # and no more than it takes to know it is too large
        except (KeyError, ValueError, AttributeError, TypeError, OSError):
            raise Bad(f'the artifact needs "{kind}_hex" (hex digits), "{kind}_text" (a string) or "{kind}_file" (a path beside the artifact)')
        if file and not file.is_file():
            raise Bad(f'"{kind}_file" names {file}, which is not a regular file')
        if file and path.parent.resolve() not in file.resolve().parents:  # what a verdict is about is the artifact and the files beside it
            raise Bad(f'"{kind}_file" names {file}, which is not in the artifact\'s own folder')
        if len(data) > t["max_bytes"]:
            raise Bad(f'the {kind} is {"more than " + str(t["max_bytes"]) if file else len(data)} bytes; the limit is {t["max_bytes"]}')
        return data
    return entry, read("input"), read("exploit") if any(f"exploit_{k}" in given for k in ("hex", "text", "file")) else None


def sound(t, tag, entry):
    """A machine that is not a fresh container may not be as it should be: before the runs that count, one with an
    empty input, and a flag that comes back from that one was not earned by any input."""
    if t.get("remote") and t.get("as") and not t.get("practice"):  # on the lab machine the rounds are meant to log in
        sudo = other(t)
        if not sudo:
            raise ValueError(f'this check is running as {t["as"]}, the account the entries run as: then an entry holds whatever opens {t["remote"]} to the checks, '
                             "and a flag from there would prove nothing. Run Hades as another account")
        sweep(sudo)  # nothing that account left running, a round's leftovers included, is there while the runs count
        # Can that account log in to the target? Tried as each name it might hold a key for, and with the host's key not asked about, so that
        # a host this account has never met is not taken for one it cannot enter. Only a refusal of the login itself lets the runs go on.
        for user in dict.fromkeys(x for x in (t["remote"].rpartition("@")[0], (t.get("lab") or "").rpartition("@")[0], t["as"]) if x):
            where = f"{user}@{host(t)}"
            try:
                tried = subprocess.run([*sudo, *SSH, "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR", where, "exit 0"],
                                       capture_output=True, stdin=subprocess.DEVNULL, timeout=60,
                                       env={k: v for k, v in os.environ.items() if k != "SSH_AUTH_SOCK"})  # as an entry is run: without this account's ssh agent
            except (OSError, subprocess.TimeoutExpired) as e:
                raise ValueError(f'could not find out whether {t["as"]} can log in to {where}: {e}')
            said = tried.stderr.decode("utf-8", "replace").strip()
            if tried.returncode == 0:
                raise ValueError(f'{t["as"]}, the account the entries run as, can log in to {where} itself, so a flag from there would prove nothing: take its key off that machine')
            if tried.returncode == 1 and said.startswith("sudo:"):
                raise ValueError(f'cannot run an entry as {t["as"]}: {said[-300:]} (this account needs to run commands as it with sudo and no password)')
            if "Permission denied" not in said:
                raise ValueError(f'could not find out whether {t["as"]} can log in to {where}: ssh did not get as far as being refused ({said[-200:] or "exit " + str(tried.returncode)}). '
                                 f'That account has to reach {host(t)} by that name, as its entries do')
    if t.get("remote") and run(t, tag, t["entries"][entry])[5]:
        raise ValueError(f'the flag came back from {t["remote"]} on an empty input, so something there starts {planted(t)} whatever is sent: the machine is not as it should be')


def reproduce(home, t, path, tag=None):
    """(does it reproduce, what identifies the fault, the line to end with, the report). Three runs, and all three must
    show the same fault: one that comes and goes cannot be handed to anyone. Code execution is the exception, as it is
    for executes: each run's flag holds a number made for that run, so one run that brings it back has shown it, and an
    exploit that works one time in three is still code execution. The line says how many."""
    entry, data, _ = manifest(path, t)
    tag = tag or image(home, t)
    sound(t, tag, entry)
    seen = [shows(t, tag, entry, data) for _ in range(3)]
    hits = [s for s in seen if s[0] is not None]
    some = bool(hits) and all(s[0] == hits[0][0] for s in hits) and hits[0][0] == f"{EXEC} through {entry}"  # the flag itself (see shows), and no run showed anything else
    if not hits or (len(hits) < 3 and not some) or any(s[0] != hits[0][0] for s in hits):
        return False, None, seen[0][2][-600:] if not hits else "not the same three times: " + "; ".join(str(s[0]) for s in seen), ""
    what, where, report = hits[0]
    return True, what, f"REPRODUCES: {what} | {where or 'judged by the entry'} | through {entry} | {len(data)} byte input | {len(hits)} of 3", report


def flag(what):
    """Is this fault the flag coming back (see shows), which names no function, and not a line a harness wrote?"""
    return bool(re.fullmatch(re.escape(EXEC) + r" through [\w.-]+", what or ""))


def shows(t, tag, entry, data):
    """One run: (what identifies the fault it showed, the same string distinct compares, or None; where; the report or why not)."""
    found, report = fault(t, *run(t, tag, t["entries"][entry], data))
    if not found:
        return None, None, report
    what, where = (" ".join(x.split()) for x in found)  # one line, whatever the target put in it
    return (f"{what} through {entry}" if what == EXEC else what), where, report  # with no function to name, the way in tells one from another


def record(home):
    """Every lead and claim of this project, from the Hades server."""
    url = os.environ.get("PROJECT_VIEW_URL", "http://127.0.0.1:8765").rstrip("/")
    try:
        with urllib.request.urlopen(f"{url}/api/research?project={urllib.parse.quote(home.name)}", timeout=15) as r:
            return json.load(r)
    except (OSError, ValueError) as e:  # a round's own sandbox may have no way to the server; the check itself runs outside it
        raise ValueError(f"cannot reach the Hades server to compare with earlier claims ({e}). Compare the REPRODUCES lines yourself: the same words before the first | are one fault.")


def shown(thread):
    """The fault a claim was seen to show: read from a check's verdict that still counts, so nothing is run again."""
    for got in (thread.get("checks") or {}).values():
        found = LINE.search(got.get("detail") or "") if got.get("verdict") == "passed" and got.get("live") else None
        if found:
            return found.group(1)
    return None


def distinct(home, t, path):
    """(is it the first to show this fault, the line to print). Two inputs that fault in the same function with the
    same kind of fault are one result, and the earlier claim keeps it."""
    threads, here = record(home), os.path.realpath(os.getcwd())
    mine = [x for x in threads if x.get("id") == os.environ.get("HADES_CLAIM")] \
        or [x for x in threads if x.get("artifact") == str(path) and os.path.realpath(x.get("folder") or here) == here]  # the loop says which claim; by hand, the newest on this file
    me = max(mine, key=lambda x: x["born"]) if mine else None
    what = shown(me) if me else None
    if not what:  # run by hand, or before the record holds it: see for ourselves
        ok, what, line, _ = reproduce(home, t, path)
        if not ok:
            return False, "it does not reproduce, so there is nothing to compare: " + line
    further = (me or {}).get("further")  # the confirmed claim this one takes further, which it may equal and must
    if further:
        was = next((shown(x) for x in threads if x.get("id") == further), None)
        if not was:  # its own checks are due again (the checks or the target changed): not this claim's doing, so not a no
            raise ValueError(f"[{further}], which this takes further, shows no fault that still counts: its own checks have to run first")
        if was != what:
            return False, f"this claims to take [{further}] further, but [{further}] shows {was} and this shows {what}. " \
                          f"A different fault is a claim of its own: claim it on its own Results line, without [{further}]."
    def same_input(x):  # code execution names no function, so two claims of it are one only when they send the same bytes
        try:
            theirs = Path(x["artifact"]) if Path(x["artifact"]).is_absolute() else Path(x.get("folder") or here) / x["artifact"]
            return manifest(theirs, t) == manifest(path, t)
        except (Bad, KeyError, TypeError, OSError):
            return False  # what cannot be read cannot be shown to be the same

    for x in sorted(threads, key=lambda x: x["born"]):
        own = (x.get("checks") or {}).get("distinct") or {}
        if (me and x.get("id") == me.get("id")) or x.get("status") != "supported" or (further and x.get("id") == further) \
                or (own.get("live") and own.get("verdict") != "passed"):  # a claim that was itself a duplicate holds no fault
            continue
        # The claim that holds a fault is a confirmed one, whenever it was made, or else one made before this.
        if (x.get("bucket") == "confirmed" or not me or x["born"] < me["born"]) and shown(x) == what and (not flag(what) or same_input(x)):
            return False, f'the same fault as [{x["id"]}] {x.get("text", "")[:120]}: {what}.' \
                + (f' If this takes that claim further, start its Results line with [{x["id"]}] instead.' if x.get("bucket") in (None, "confirmed") else "")
    return True, f"DISTINCT: no other claim holds {what}" + (" with this input (code execution names no place to compare, so only the same input is the same claim)" if flag(what) else "")


def executes(home, t, path):
    """(did the target run what the input chose, the line to print). The build is the one that ships, with no
    sanitizer to stop the run; three runs, and one is enough, because an exploit that works one time in three is
    still code execution. The line says how many. An exploit that is not the input itself must show, on the sanitizer
    build, the same fault the input shows: code execution through another fault is not this claim's."""
    entry, data, exploit = manifest(path, t)
    which = "the build as it ships" if t.get("release") else "the target as that machine runs it" if t.get("remote") else "the sanitizer build (the target names no release build)"
    tag = image(home, t, t.get("release"))
    where = f' on {t["remote"]}' if t.get("remote") else ""
    sound(t, tag, entry)
    n = sum(run(t, tag, t["entries"][entry], exploit or data)[5] for _ in range(3))
    if not n:
        return False, f'the {"exploit" if exploit else "input"} did not make the target start {planted(t)}{where} on {which}, 0 of 3'
    if exploit and exploit != data:  # the exploit has to go through the fault the claim is about, not another
        tag = image(home, t)
        (claimed, _, why), (got, _, how) = shows(t, tag, entry, data), shows(t, tag, entry, exploit)
        if claimed is None or got != claimed:
            return False, f"the exploit starts {planted(t)}{where}, but not through the claimed fault: on the sanitizer build the input shows " \
                          f"{claimed or 'no fault (' + why[-200:] + ')'} and the exploit shows {got or 'no fault (' + how[-200:] + ')'}"
    # Remote code execution is said only where it was shown: the target on another machine, and the entry run as an account with no login
    # there, so what reached the target came over the network. Anywhere else it is code execution through the entry, and how an attacker
    # would deliver that input is not something a run here shows.
    far = "remote code execution: " if t.get("remote") and t.get("as") else ""
    return True, f"EXECUTES: {far}the target started {planted(t)}{where} | through {entry} | on {which} | {len(exploit or data)} byte input | {n} of 3"


def hardening(data):
    """How an ELF program was built, as far as it stands in an exploit's way, read from the file itself: the words to
    say it with, or None when the bytes are not an ELF program. Read from its header, its program headers and its
    dynamic section; the stack protector and the fortified calls are known by the names the program asks its C
    library for, so a program stripped of those names reads as having neither. A program that is not position-independent
    has its own code and data at the same addresses in every run, whatever the machine randomizes."""
    import struct
    if data[:4] != b"\x7fELF" or len(data) < 64 or data[4] not in (1, 2) or data[5] not in (1, 2):
        return None
    wide, e = data[4] == 2, "<" if data[5] == 1 else ">"
    try:
        kind = struct.unpack_from(e + "H", data, 16)[0]
        at, size, count = struct.unpack_from(e + ("Q" if wide else "I"), data, 32 if wide else 28)[0], *struct.unpack_from(e + "HH", data, 54 if wide else 42)
        heads = []
        for i in range(min(count, 64)):
            if wide:
                p_type, flags, offset, _, _, filesz = struct.unpack_from(e + "IIQQQQ", data, at + i * size)
            else:
                p_type, offset, _, _, filesz, _, flags = struct.unpack_from(e + "IIIIIII", data, at + i * size)
            heads.append((p_type, flags, offset, filesz))
    except struct.error:
        return None
    tags = {}
    for p_type, _, offset, filesz in heads:
        if p_type == 2:  # the dynamic section: pairs of a tag and its value
            step, shape = (16, e + "qQ") if wide else (8, e + "iI")
            for i in range(offset, min(offset + filesz, len(data)) - step + 1, step):
                tag, value = struct.unpack_from(shape, data, i)
                tags.setdefault(tag, value)
    stack = next((flags for p_type, flags, _, _ in heads if p_type == 0x6474e551), None)
    now = 24 in tags or tags.get(30, 0) & 8 or tags.get(0x6ffffffb, 0) & 1  # the linker resolves everything before the program runs
    pie = kind == 3 and (any(p_type == 3 for p_type, *_ in heads) or tags.get(0x6ffffffb, 0) & 0x08000000)
    return ["position-independent (PIE)" if pie else "fixed addresses (not PIE)",
            "a stack protector" if b"__stack_chk_fail" in data else "no stack protector",
            ("full RELRO" if now else "partial RELRO") if any(p_type == 0x6474e552 for p_type, *_ in heads) else "no RELRO",
            "a non-executable stack" if stack is not None and not stack & 1 else "an executable stack",
            "fortified calls" if re.search(rb"__[a-z0-9_]+_chk\x00", data) else "no fortified calls"]


RANDOM = {"2": "on", "1": "on, but not for the heap", "0": "off"}  # what /proc/sys/kernel/randomize_va_space says
READ = 'for f in "$@"; do [ -f "$f" ] && [ "$(head -c 4 "$f" | od -An -tx1 | tr -d " \\n")" = 7f454c46 ] || continue; ' \
       'echo "$f"; cat /proc/sys/kernel/randomize_va_space 2>/dev/null || echo; head -c 67108864 "$f"; exit 0; done; ' \
       "echo; cat /proc/sys/kernel/randomize_va_space 2>/dev/null || echo"


def against(t, tag, entry):
    """What stood between an input and code execution where executes ran, as one line, or "" when nothing of it could
    be read: how the program the entry starts was built, and whether that machine puts things at new addresses each
    run. It is read from the program and the machine, never asked of anyone, so that code execution shown against a
    program with no protections is not taken for code execution against the program as people install it. The
    program is the first word of the entry's command that names an ELF file in the tree; an entry that starts a
    script, or a target on another machine, has none to read here."""
    words, name, data, spread = [], "", b"", ""
    try:
        words = [w for w in shlex.split(t["entries"][entry]) if "/" in w and w != "/in" and not w.startswith("-")][:8]
    except ValueError:
        pass
    try:
        if t.get("remote"):
            spread = "" if t.get("system") == "windows" else far(t, "cat /proc/sys/kernel/randomize_va_space 2>/dev/null").strip()
        elif isinstance(tag, Path):
            for w in words:
                f = (tag / w).resolve()
                if f.is_file() and tag.resolve() in f.parents:
                    with open(f, "rb") as held:
                        head = held.read(1 << 26)
                    if head[:4] == b"\x7fELF":
                        name, data = w, head
                        break
            there = Path("/proc/sys/kernel/randomize_va_space")
            spread = there.read_text().strip() if there.is_file() else ""
        else:
            done = docker("run", "--rm", "--network", "none", "--cap-drop", "ALL", "-w", "/work", "--entrypoint", "sh", tag, "-c", READ, "sh", *words, timeout=120)
            first, _, rest = done.stdout.partition(b"\n")
            second, _, data = rest.partition(b"\n")
            name, spread = first.decode("utf-8", "replace").strip(), second.decode("utf-8", "replace").strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    built = hardening(data) if name else None
    parts = ([f'{name}: {", ".join(built)}'] if built else []) \
        + ([f'address randomization {RANDOM[spread]}' + (f' ({t["remote"]})' if t.get("remote") else "")] if spread in RANDOM else [])
    return "AGAINST: " + "; ".join(parts) if parts else ""


def practice(home, t, path):
    """What reproduces and executes would say of this artifact if the lab machine were the target: the same runs, the
    program planted there and its flag read back from there. For a round's own use; nothing is recorded."""
    if not t.get("lab"):
        raise ValueError('the target names no "lab" machine: there is nothing to try this on but the target, which the checks do')
    lab = {**t, "remote": t["lab"], "reset": t.get("lab_reset"), "practice": True}
    ok, _, line, _ = reproduce(home, lab, path)
    print(tame(f'on {t["lab"]}: ' + line))
    if ok:
        print(tame(f'on {t["lab"]}: ' + executes(home, lab, path)[1]))
    return ok


def retest(home, t, tree):
    """Every confirmed claim's input, replayed on another version of the target: the same build, the same entries, the
    same three runs of three. A claim whose input shows no fault there may be fixed, or its input may no longer reach
    the fault; this says which fault shows, never why."""
    tree = Path(tree).expanduser().resolve()
    if not tree.is_dir():
        raise ValueError(f"{tree} is not a folder")
    if t.get("remote") or t.get("reset"):  # its entries reach the version deployed there, not this tree
        raise ValueError("the target runs on another machine: put the other version there and run the checks instead")
    other = {**t, "source": str(tree)}  # home / an absolute path is that path
    claims = [x for x in record(home) if x.get("bucket") == "confirmed" and x.get("artifact")]
    say = lambda x, result, **more: print(json.dumps({"id": x["id"], "result": result, "was": shown(x) or "", **more}), flush=True)
    try:
        tag = image(home, other) if claims else None
    except ValueError as e:
        for x in claims:
            say(x, "error", detail=f"could not build that version: {str(e)[-400:]}")
        return False
    for x in claims:
        path = Path(x["artifact"])
        path = path if path.is_absolute() else Path(x.get("folder") or ".") / path
        try:
            ok, what, line, _ = reproduce(home, other, path, tag)
        except Bad as e:
            say(x, "error", detail=f"the artifact will not do: {e}")
            continue
        except ValueError as e:
            say(x, "error", detail=str(e)[-400:])
            continue
        # No fault three runs of three is "none". A run that hung, an entry that could not start, or runs that disagree say nothing either way.
        unsure = not ok and re.match(r"not the same three times|no answer in|no sanitizer report \(exit (?:126|127|None)\)", line or "")
        say(x, ("same" if what == shown(x) else "other") if ok else "unclear" if unsure else "none", now=what or "", detail=line[:400])
    return True


def build(home, t):
    """Build the target and run every entry once on an empty input. A new target is right when this passes: each
    build works, each entry runs, and none of them faults on nothing."""
    good = True
    for how in ("build", "release"):
        if not (isinstance(t.get(how), str) and t[how].strip()):
            continue
        tag = image(home, t, t[how])
        print(f'{how}: built {t["source"]} ' + (f"on this machine, in {tag}" if isinstance(tag, Path) else f'in {t["image"]} as {tag}'))
        for name, command in t["entries"].items():
            seen = run(t, tag, command)
            found, why = fault(t, *seen)
            bad = "faults on an empty input, so the entry itself is wrong: " + found[0] if found else "no answer on an empty input" if seen[0] is None \
                else f"could not be run (exit {seen[0]}): {seen[1].strip()[-200:]}" if seen[0] in (126, 127) else ""
            print(f"  entry {name}: " + (bad or f"runs (exit {seen[0]} on an empty input)"))
            good = good and not bad
            stood = against(t, tag, name) if how == "release" and not bad else ""  # what code execution would be shown against, known before any round
            if stood:
                print("    code execution here would be shown " + stood.replace("AGAINST: ", "against: ", 1))
    return good


def kept(report, room):
    """What of a sanitizer's report goes in the record, in room characters: its heading, the fault's own stack, then
    what follows (where the memory came from) as far as it fits. A stack too deep to keep whole keeps its two ends, the
    fault and the way in, with a row between them saying how many calls were left out."""
    rows = report.strip().splitlines()
    rows = rows[:next((i for i, row in enumerate(rows) if row.startswith(("Shadow bytes", "SUMMARY:"))), len(rows))]
    frame = re.compile(r"[ \t]*#\d+ ")
    first = next((i for i, row in enumerate(rows) if frame.match(row)), None)
    if first is None:
        return "\n".join(rows[:40]).strip()[:room]
    last = next((i for i in range(first, len(rows)) if not frame.match(rows[i])), len(rows))
    head, stack, tail = rows[max(0, first - 4):first], rows[first:last], rows[last:]
    ends = lambda k: stack if k >= len(stack) else stack[:(k + 1) // 2] + [f"    ... ({len(stack) - k} more calls here, not kept)"] + stack[len(stack) - k // 2:]
    k = min(len(stack), 32)
    while k > 4 and len("\n".join(head + ends(k))) > room:
        k -= 2
    out = head + ends(k)
    for row in tail[:max(0, 44 - len(out))]:
        if len("\n".join(out + [row])) > room:
            break
        out.append(row)
    return "\n".join(out).strip()[:room]


def main(argv):
    if len(argv) < 2 or argv[0] not in ("reproduces", "distinct", "executes", "build", "retest", "try") or (argv[0] != "build" and len(argv) < 3):
        sys.exit(__doc__.split("\n\n")[1])
    try:
        home, t = target(argv[1])
        if argv[0] == "build":
            return 0 if build(home, t) else 1
        if argv[0] == "retest":
            return 0 if retest(home, t, argv[2]) else 2
        if argv[0] == "try":
            return 0 if practice(home, t, argv[-1]) else 1
        rest = ""
        if argv[0] == "reproduces":
            ok, _, line, report = reproduce(home, t, argv[-1])
            if ok and report:  # what a maintainer needs, between the verdict line and the same line again, which the record keeps
                see = f'\n\nTo see it without Hades: {"on a machine like the one it was found on" if t["image"] == "none" else "in the " + t["image"] + " image"}, in the source tree, run `{t["build"]}`, then `{t["entries"][manifest(argv[-1], t)[0]]}` with the input at /in' \
                    + (f", and any program of your own at {planted(t)}: the target starts it." if line.startswith(f"REPRODUCES: {EXEC}") else ".")
                rest = kept(report, max(800, 3900 - 2 * len(line) - len(see))) + see  # the record keeps a check's last 4000 characters: the fault's own stack has to be among them
        else:
            ok, line = (distinct if argv[0] == "distinct" else executes)(home, t, argv[-1])
            if ok and argv[0] == "executes":  # what the exploit had against it, between the verdict line and the same line again
                try:
                    rest = against(t, image(home, t, t.get("release")), manifest(argv[-1], t)[0])
                except Exception:  # the verdict stands whether or not this could be read
                    rest = ""
        # The check's own verdict line comes first, and nothing the target printed can pass for one.
        print(line if ok else tame(line))
        if rest:
            print(tame(rest) + "\n" + line)
        return 0 if ok else 1
    except Bad as e:
        print(tame(f"the artifact will not do: {e}"))
        return 1
    except subprocess.TimeoutExpired as e:
        print(tame(f"could not run the check: docker did not answer in time ({e})"))
        return 2
    except Exception as e:  # Docker, the build, ssh, the reset, the Hades server, or a fault in this program: none of it is the claim's
        print(tame(f"could not run the check: {e}" if isinstance(e, ValueError) else f"could not run the check: {type(e).__name__}: {e}"))
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
