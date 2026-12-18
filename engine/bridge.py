#!/usr/bin/env python3
"""A recipe for an agent that is not a command: one an assistant starts as a subagent, or a person at a keyboard.

The engine runs a recipe once per run with the brief on standard input. This recipe puts the run in a spool folder
and waits; whoever drives it hands the brief to an agent and, when that agent has ended, writes its last words to the
reply file. This program then prints them and ends, and the engine goes on as after any other run.

  <spool>/<n>.brief   the brief, whole
  <spool>/<n>.env     a shell file to source before the agent's commands: HX_URL, HX_RUN, HX, HADES_SHARED, and cd to the run's folder
  <spool>/<n>.reply   written by the driver when the agent has ended (write <n>.part, then rename)

The spool is HADES_SPOOL (default ~/.hades/spool). In launchers.json (a run starts in its own folder, so give the full path): {"bridge": {"command": ["python3", "/full/path/to/hades/engine/bridge.py"]}}.
`bridge.py waiting` prints the runs that have a brief and no reply, one per line: number, brief, env, reply.
"""
import os
import shlex
import sys
import time
from pathlib import Path

SPOOL = Path(os.environ.get("HADES_SPOOL") or Path.home() / ".hades" / "spool").expanduser()


def main(argv):
    SPOOL.mkdir(parents=True, exist_ok=True)
    if argv[:1] == ["waiting"]:
        for p in sorted(SPOOL.glob("*.brief"), key=lambda p: int(p.stem)):
            if not p.with_suffix(".reply").exists():
                print("%s\t%s\t%s\t%s" % (p.stem, p, p.with_suffix(".env"), p.with_suffix(".reply")))
        return 0
    if argv:
        sys.exit(__doc__.strip())
    brief = sys.stdin.read()
    while True:  # a number no other run took
        n = max([int(p.stem) for p in SPOOL.glob("*.brief")] + [0]) + 1
        try:
            with open(str(SPOOL / ("%d.brief" % n)), "x", encoding="utf-8") as f:
                f.write(brief)
            break
        except FileExistsError:
            continue
    keys = ("HX_URL", "HX_RUN", "HX", "HADES_SHARED")
    (SPOOL / ("%d.env" % n)).write_text("".join("export %s=%s\n" % (k, shlex.quote(os.environ.get(k, ""))) for k in keys)
                                        + "cd %s\n" % shlex.quote(os.getcwd()), encoding="utf-8")
    reply = SPOOL / ("%d.reply" % n)
    while not reply.exists():  # the run's own time limit ends this if nobody answers
        time.sleep(1)
    sys.stdout.write(reply.read_text(encoding="utf-8", errors="replace"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
