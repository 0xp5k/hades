#!/usr/bin/env python3
"""What a coordinator runs to hand work to subagents. Its brief gives the full command, with the round's address in it.

  sub.py ADDRESS start [--lead ID] [--minutes N] TASK_FILE ...   start one subagent for each file ("-" reads the task from standard input)
  sub.py ADDRESS wait [--seconds N] [NAME ...]                   the replies that have come in since the last wait, and who is still running
  sub.py ADDRESS stop NAME ...                                   end these

The loop that started the round is at ADDRESS, on this machine. It starts each subagent as it starts a round (the same
harness, fresh, in the round's folder), counts it against the launch's spend limit, and ends it when the round ends.
"""
import json
import sys
import urllib.error
import urllib.request


def ask(address, body, timeout):
    request = urllib.request.Request(address, json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        # the loop is on this machine: a proxy set for the round's other traffic has nothing to do with it
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=timeout) as reply:
            said = json.loads(reply.read().decode("utf-8"))
    except (OSError, ValueError) as error:
        sys.exit(f"The loop did not answer ({error}). Subagents can be started only while your own round is running.")
    if said.get("error"):
        sys.exit(said["error"])
    return said


def option(args, name, kind):
    """Take --name VALUE out of args, wherever it is."""
    if name not in args:
        return None
    at = args.index(name)
    try:
        value = kind(args[at + 1])
    except (IndexError, ValueError):
        sys.exit(f"{name} takes a {'number' if kind is float else 'value'}")
    del args[at:at + 2]
    return value


def main():
    args = sys.argv[1:]
    if len(args) < 2 or args[1] not in ("start", "wait", "stop"):
        sys.exit(__doc__.strip())
    address, verb, rest = args[0], args[1], args[2:]
    if verb == "start":
        lead, minutes = option(rest, "--lead", str), option(rest, "--minutes", float)
        if not rest:
            sys.exit("start takes one file for each subagent, holding its task")
        for name in rest:
            try:
                task = sys.stdin.read() if name == "-" else open(name, encoding="utf-8", errors="replace").read()
            except OSError as error:
                sys.exit(f"{name} could not be read: {error}")
            said = ask(address, {"do": "start", "task": task, "lead": lead or "", "minutes": minutes or 0}, 30)
            print(f'{said["id"]} started' + ("" if name == "-" else f" on {name}"), flush=True)
    elif verb == "wait":
        seconds = option(rest, "--seconds", float)
        seconds = 100 if seconds is None else seconds
        said = ask(address, {"do": "wait", "seconds": seconds, "ids": rest}, seconds + 30)
        for done in said["finished"]:
            how = "exit 0" if done["outcome"] == "0" else done["outcome"]
            print(f'== {done["id"]} finished ({done["minutes"]:g} min, {how}) ==\n{done["reply"] or "(it replied nothing)"}\n')
        waiting = ", ".join(f'{r["id"]} ({r["minutes"]:g} min)' if r["state"] == "running" else f'{r["id"]} (waiting its turn)' for r in said["running"])
        if said.get("minutes_left") is not None:
            print(f'The round has {max(0, said["minutes_left"]):g} minutes left.')
        print(f"Still running: {waiting}. Call wait again." if waiting else "None is running." if said["finished"] else "None is running, and every reply has been given: name one to see its reply again.")
    else:
        said = ask(address, {"do": "stop", "ids": rest}, 60)
        print("Stopped: " + ", ".join(said["stopped"]) if said["stopped"] else "None of these was running.")


if __name__ == "__main__":
    main()
