#!/usr/bin/env python3
"""A recipe that hands each round to an agent Hades cannot start as a command.

Hades runs a recipe once a round with the brief on standard input and reads the round's handoff from what it prints.
This program is such a recipe. It puts the brief in a spool folder and waits; whoever drives the benchmark (an assistant
with subagents, a person, another scheduler) gives the brief to an agent, and writes what the agent ended with to the
reply file. This program then prints it and ends, and the loop goes on as after any other round.

  spool/<n>.brief   the brief, whole
  spool/<n>.cwd     the folder the round works in
  spool/<n>.reply   written by the driver when the agent has ended: its closing handoff

The spool is BENCH_SPOOL (default ~/.hades/bench-spool). Write the reply to a temporary name and rename it, so a
half-written one is never read. `bridge.py next` prints the oldest brief that has no reply (waiting up to BENCH_WAIT
seconds, default 540, for one to arrive) and `bridge.py reply <n> <file>` answers it.

When a round is a coordinator, its subagents are runs of this same recipe, so their briefs arrive while the round's
own agent is still working. Several agents can then wait side by side: `bridge.py take <n>` is `next` for one of
them. It marks the brief it prints as taken (spool/<m>.taken), so no two agents get the same one, and prints `done`
once brief <n>, the coordinator's own, has its reply.
"""
import os
import sys
import time
from pathlib import Path

SPOOL = Path(os.environ.get("BENCH_SPOOL") or Path.home() / ".hades" / "bench-spool").expanduser()


def pending():
    return sorted((p for p in SPOOL.glob("*.brief") if not p.with_suffix(".reply").exists()), key=lambda p: int(p.stem))


def main(argv):
    SPOOL.mkdir(parents=True, exist_ok=True)
    if argv[:1] == ["next"]:
        deadline = time.time() + float(os.environ.get("BENCH_WAIT", "540"))
        while not pending() and time.time() < deadline:
            time.sleep(2)
        for p in pending()[:1]:
            print(f"{p.stem}\t{p}\t{p.with_suffix('.cwd').read_text().strip()}")
        return 0
    if argv[:1] == ["take"] and len(argv) == 2:
        own = SPOOL / f"{int(argv[1])}.reply"
        deadline = time.time() + float(os.environ.get("BENCH_WAIT", "540"))
        while time.time() < deadline:
            if own.exists():
                print("done")
                return 0
            for p in pending():
                if p.stem == own.stem:  # the coordinator's own brief is not a task
                    continue
                try:
                    open(p.with_suffix(".taken"), "x").close()
                except FileExistsError:
                    continue
                print(f"{p.stem}\t{p}\t{p.with_suffix('.cwd').read_text().strip()}")
                return 0
            time.sleep(2)
        print("none yet")
        return 0
    if argv[:1] == ["reply"] and len(argv) == 3:
        target = SPOOL / f"{int(argv[1])}.reply"
        part = target.with_suffix(".part")
        part.write_text(Path(argv[2]).read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
        part.rename(target)
        print(f"reply {int(argv[1])} sent")
        return 0
    if argv:
        sys.exit(__doc__.strip())
    brief = sys.stdin.read()
    while True:  # a number nobody else took: loops side by side share the spool
        n = max([int(p.stem) for p in SPOOL.glob("*.brief")] + [0]) + 1
        try:
            with open(SPOOL / f"{n}.brief", "x", encoding="utf-8") as f:
                f.write(brief)
            break
        except FileExistsError:
            continue
    (SPOOL / f"{n}.cwd").write_text(os.getcwd() + "\n", encoding="utf-8")
    reply = SPOOL / f"{n}.reply"
    while not reply.exists():  # the loop's own time limit ends this if nobody answers
        time.sleep(1)
    sys.stdout.write(reply.read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
