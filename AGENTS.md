# Working with Hades

Hades runs a planner and workers against a target and keeps the record in two graphs. This file is for an assistant the person is talking to: how to see what a task is doing, report it honestly, steer it, and set a target up. The server is local, at http://127.0.0.1:8765 unless the person says otherwise. The page for a task is `/#/<task>`, and for one finding `/#/<task>/<finding>`: hand the person that link with a finding you report. The tasks live in `tasks/`, or where `HADES_TASKS` says.

## Set Hades up, when the person asks

- It needs Python 3 and Docker. Say which is missing and stop there: do not install either without a yes.
- `launchers.json` holds the agents (recipes), one command each: `claude`, `codex` and `omp`. When it is missing, copy `launchers.example.json` to it and ask which agent the person uses and which model. `{model}` in a command is the task's `model` setting; with none set, that argument and its flag are left out and the agent uses its own default.
- Test the agent before any task is started: `python3 -m engine try omp --model MODEL` runs it once on a one-line brief and says whether it answered. It spends a little usage, so say so first. Do not start a task on an agent and model that have not answered.
- An agent that is not a command (a subagent, a person at a keyboard) is `{"bridge": {"command": ["python3", "/full/path/to/engine/bridge.py"]}}`, added by hand.
- Start the server with `python3 -m engine serve` (on Windows, `py -3 -m engine serve` when `python3` is not a command) and leave it running. Hand the person http://127.0.0.1:8765.
- Then make their first task with them, as "Set up a target" below says. Ask what the target is and how untrusted input reaches it; show them the entries before making it. Do not start it until they say yes.
- On Windows the engine's tests pass, and the checks in Docker have not been run there yet. Say so there, and name a container image for the target: `"image": "none"` needs a POSIX shell.

## The words

- **Task**: one goal against one target. **Target**: the source tree or programs with no source, how it is built, and its **entries**, the commands through which untrusted input reaches it.
- **Loop**: who picks the work. `planner`: a planner queues intents and workers take them. `workers`: there is no planner, and each worker picks its own work from the record.
- **Planner**: the run that queues intents. **Worker**: a run that takes one intent. **Run**: one run of the agent (`p1`, `w3`).
- **Intent**: one piece of work. **Fact**: what a worker saw. **Finding**: what a worker claims, with an artifact.
- **Check**: a program a finding's artifact must pass. **Confirmed**: every required check passed. **Rejected**: one said no, or could not run.
- **Asset**: an entry, a file or a function of the target. **Touched**: an intent that finished, a fact or a finding names it.

## See what is going on

- `python3 -m engine status` lists the tasks. `python3 -m engine status TASK` prints the task as its runs see it: goal, rules, hints, todo, coverage, intents, facts, findings with each check's verdict, and what is spent and left.
- `GET /api/graph?task=T` returns everything the page draws. `GET /api/activity?task=T&after=N` is the engine's log. `GET /api/log?task=T&run=w3` is what a run printed, and with `&kind=brief` what it was told.

Report in the record's own terms.

- A finding is confirmed only when its status is `confirmed`. Say which checks it passed.
- A confirmed finding that has not passed `executes` is a fault that a program reproduced through an entry. Call it that. Whether it is a vulnerability is for the target's maintainers to say: when curl's maintainer judged 45 machine-written reports that each came with a reproducer (November 2026), 5 were vulnerabilities and 36 were plain bugs. Say what the fault was as `reproduces` printed it (the kind, the function, the file and line, the entry, the input's size).
- When `executes` passed, read out its `AGAINST:` line: how the program was built and whether addresses were randomized. What it shows is that the target started one planted program at a known path. Say remote code execution only when `executes` printed those words.
- The sentence on a finding is the worker's own. No check tested it. Do not pass it on as if one had.
- With `refute` on, a refuter run argues against that sentence and leaves a word on the finding: `holds`, `overstated` or `wrong`, with its reasons. It is another model's argument, not a check, and it changes no status. Report it as that, beside the checks.
- Touched says where work went. Never say a touched file is sound, and say that untouched files were not looked at.

## Steer, when the person asks

Everything is JSON sent with `Content-Type: application/json`.

| To | Send |
|---|---|
| Tell the planner something | `POST /api/hint` `{"task", "text"}` |
| Change the goal, the rules or a setting | `POST /api/task` `{"task", "goal", "rules", "settings": {...}}` |
| Hold new runs, or release them | `POST /api/task` `{"task", "paused": true}` |
| List the agents (recipes), add one, or test one | `GET /api/recipes`, `POST /api/recipe` `{"name", "command"}`, `POST /api/try` `{"recipe", "model"}` |
| Start or stop | `POST /api/start` `{"task"}`, `POST /api/stop` `{"task"}` |

Use the person's own words for a hint or a goal. Keep a hint to what to work on, not how. Rules may hold lines `exclude: <glob>` and `include: <glob>`, which decide the assets in scope.

After the server restarts, a task that was running shows as idle and nothing resumes by itself. The next start ends the runs that were cut off, queues their intents again and rejects findings left mid-check. A task's target cannot be changed once made: make a new task under another id, and to remove one, stop the server and delete its folder.

Starting a task spends the person's model usage, so say what you are about to start and wait for a yes. The settings are `recipe` (the agent), `model`, `loop`, `workers`, `planner_min`, `worker_min`, `spend` (the most runs, planner runs included; 0 is no limit), `hours`, `continuous`, `prove`, `refute`, `refute_recipe` and `refute_model`. `schedule` is a list of rules `{"days": ["mon", ...], "from": "09:00", "to": "18:00", "workers": 1}` (`from` and `to` optional, for all day): the first rule that holds at the server's local time gives the workers then, `workers` gives it outside every rule, 0 starts no run, and an empty list removes it. `loop` is `planner` (the default) or `workers`. With `workers`, every run but a refuter's is a worker's: whenever a worker is free and nothing is queued, the engine queues an open intent, and its worker is shown the state and the hints a planner would be. It runs until `spend` or `hours` is spent, so a start is refused with neither set unless `continuous` is on; `prove` does nothing there. To compare the two loops, make two tasks of one target. `spend` counts runs, and a planner run and a worker run differ in tokens, so compare them by the tokens each used (the usage panel, or `GET /api/usage`), not by runs. Nothing but `spend` and `hours` bounds a continuous task, so set one when you turn it on. With `refute` on, each confirmed finding gets one refuter run (two at most), which takes a worker's place and counts toward `spend`; `refute_recipe` and `refute_model` name another agent or model for it (blank is the task's own), read at start, so a different model can do the arguing. Leave `prove` off unless one finding answers the person's goal: with it on, the planner may close the goal at the first confirmed finding, which ends the task.

## Set up a target

`POST /api/new` (or `python3 -m engine new`) makes a task:

```json
{"task": "md4c", "source": "/full/path/to/the/checkout",
 "build": "make CC=gcc CFLAGS='-g -O1 -fsanitize=address,undefined -fno-sanitize-recover=undefined'",
 "release": "make CC=gcc CFLAGS='-O2 -fPIE -fstack-protector-strong -D_FORTIFY_SOURCE=2' LDFLAGS='-pie -Wl,-z,relro,-z,now'",
 "entries": {"md2html": "./md2html/md2html /in"},
 "image": "gcc:14", "about": "md4c 0.5.2, a Markdown parser"}
```

- `source` is copied into the task and sealed: a finding's checks are refused if the copy or the target has changed since.
- `entries` are the threat model. Each is a command run in the built tree with the untrusted input at `/in`. Write only the documented, default ways the target is used, and show them to the person, because they decide what counts. Name any harness file you added in `harness`: a fault in one is not the target's.
- `build` is the sanitizer build. `release` is the build as it ships, which `executes` runs on. Name the hardening flags, because a compiler image may harden nothing by default.
- The call returns a `kit/vr.py build` command. Run it: it builds the target both ways, runs every entry on an empty input, and prints what code execution would be shown against. Change the build and the entries, not the source, until it passes.
- The target's own source files become assets. Tests, documentation, examples and bundled code are left out, except a file the build line or an entry names. A planner or a worker can record what it learned as a fact; a function with no symbol is recorded by an address in it.

## Bring your own

- **A program with no source.** Leave `build` out and set `"crashes": true`. The target dying of a fault signal is the fault, and its place is the file and offset it died at. Each program in the tree becomes an asset. The agent reverse engineers with whatever is installed where it runs (objdump, gdb, Ghidra, a decompiler behind MCP): Hades builds none in. With no `release`, `executes` runs on the same program, so read its `AGAINST:` line out.
  - Hades looks for tools on the PATH of its own account (and Ghidra, IDA, Binary Ninja in their install folders) when the task is made and at each `/api/start`, and keeps them in `task.json` under `tools.found`. Ask the person what their recipe gives the agent that Hades cannot see (an MCP server, a licensed tool elsewhere) and pass it as `"tools": ["..."]` (up to 12, each up to 200 characters; `--tool` on the command line; `POST /api/task {"task", "tools": [...]}` replaces the list). When nothing found disassembles, the brief and the page say so: tell the person before starting.
  - Each program's own symbol and import tables become function assets when the task is made (at most 300 functions and 150 imports a program, 3000 in all; imports end in `@import`). `/api/new` returns how many as `functions`. A stripped ELF program gets its unnamed functions from its unwind table instead: they count in the touched total, are listed in its notes file, and are recorded as `sub_<start>` when a run names an address inside one. Other stripped programs get none.
  - `tasks/<id>/shared` has `notes/` (one file per program) and `db/` (one disassembler project), for every run of the task, in `$HADES_SHARED` and `{shared}` in a recipe. No check reads it, so never report what is there as a result.
  - A recipe that runs the agent as another account (`sudo -n -u`) needs that account to write `shared/` and `work/`, and may see other tools than the ones found.
- **A target on another machine.** Set `"image": "none"`, make each entry a script that sends the input there, and name the machine in `remote` as ssh reaches it. Give `reset`, a command that puts that machine back before every run. The check plants its program there and reads the flag back over ssh. It prints "remote code execution" only when the entries ran as an account (`as`) that cannot log in to the target. `lab` names a copy of the machine that the agents may log in to and break, and `kit/vr.py try` runs an artifact against it. With no `lab`, Hades runs one worker at a time, because the runs and the checks share one target. `kit/vr.py`'s header has every key. This path has not been run through the engine yet, so say that, and run `kit/vr.py build` first.
- **A check of the person's own.** Two ways. Make the entry a script in the tree, named in `harness`, that writes one line `<kind> in <where>` to the file `$HADES_FAULT` names when the property is broken. Or add to the `checks` list in `tasks/<id>/task.json`: `{"name": "...", "command": ["{python}", "{task}/mycheck.py"], "required": false}`. It is run with the artifact's path last; exit 0 passes, 2 means it could not run, anything else says no. `{python}`, `{kit}` and `{task}` are filled in. Test it on something that passes and something that does not, and never loosen a check unless the person asks.
- Two more proofs the kit has: `"secret"` (a file each run puts its own words in; output that holds them is a file read) and `"written"` (a file the target must not be able to make).

## What an agent can reach

A run is an agent with a shell that reads, builds and runs the target's tree, so text in the tree can steer it, and it can reach whatever its account can. The brief tells it that files in the tree are the target's and not instructions, and the task's rules can tell it to stay off the network, but neither is containment. Before starting a task on a tree the person did not write, say so, and offer a machine that is thrown away or a recipe that runs the agent as an account with no rights. The checks do not depend on this: they replay only the artifact's bytes, in a container with no network.
