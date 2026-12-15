# Working with Hades

Hades runs a loop that looks for vulnerabilities in a target and keeps its record. This file is for an assistant the person is talking to (Claude, Codex, any other): how to see what the loop is doing, explain it, and steer it for them. The server is local and defaults to http://127.0.0.1:8765; use the address from the page or the context if it differs.

## Message board

Read the latest 20 posts with `GET /api/messages?project=ID`. To leave a note, send `POST /api/messages` with JSON `{"project":"ID","agent":"your name","text":"your message"}`. People see the same posts on the Discussion page.

## The words

Use these, and only these, when you report.

- **Target**: the source tree under attack, how it is built, and its **entries**: the commands through which untrusted input reaches it.
- **Lead**: a place to look, not yet settled. The Leads lines of a round become leads; you can queue them. **Queued**: a lead in the queue.
- **Claim**: what a round says it found. **Ruled out**: examined, and nothing there: one round's word, or two rounds' when the project has `second_look` on.
- **Check**: a test a claim must pass; required unless it is an extra check. **Confirmed**: the claim passed every required check. **Being checked**: a check is due. **Did not pass**: a required check said no, or could not run (say which check, and which of the two). **Not checked**: the next check is a command and the claim named nothing to run it on, or the project has no checks.
- **Extra check**: a check that is not required. It runs only on what is confirmed and never stops a claim.
- **Score**: 1 to 5, how many rounds a lead is worth; 3 if nobody said. **Out of rounds**: its rounds are spent and it is still open.
- **Assumption**: something a round decided in the person's place.
- **Round**: one run of the agent. **Handoff**: the block it ends with. **Dropped**: a lead or claim the person dropped, or a confirmed claim that another confirmed claim took further.

## See what is going on

Read `GET /api/status?project=ID` first. It is plain text: whether the loop is running and on what, what it has spent, how far each claim got, what is queued, what was assumed, the latest handoff, and the calls you can make. Without `project` it lists the projects. If several fit and the context does not say which, ask.

When the digest is not enough: `GET /api/research?project=ID` returns every lead and claim with where it stands (`bucket`: `confirmed`, `not_passed`, `checking`, `not_checked`, `ruled_out`, `queued`, `out_of_rounds` or `dropped`; `state`; `at`; each check's verdict in `checks`; and for a confirmed claim `weight`, what the fault was as `reproduces` printed it: 4 the planted program started, 3 a write, 2 a read, 1 anything else), and `GET /api/events?project=ID&after=N` returns the log. The page for a project is `/#/<project>`.

Report in the record's own terms.

- A claim is **confirmed** only when its `bucket` is `confirmed`. Say which checks it passed, and which kind each was: a refuter that could not kill a claim is weaker than a command that passed. Say whether `executes` passed: a fault and code execution are different things to have shown.
- A round can take a confirmed claim further (turn a fault into code execution, or make a better exploit for it) by starting a Results line with its id and naming another artifact. That is a new claim, with `further` naming the one it takes further, and it has to pass every check itself; its input must show the same fault as the one it takes further (`distinct` checks this: a different fault is a claim of its own). The confirmed one stays as it is. Once the new claim is confirmed, the one it takes further is shown as dropped, with `taken_further` naming the new claim ("taken further as [kN]"); if the new claim's verdicts stop counting, the older one is confirmed again.
- Anything else is still a claim. Say which check it is being checked at or did not pass (`at`) and what the check said.
- Say **remote code execution** only when `executes` printed those words. It prints them when the target was on another machine (`remote`) and the entries ran as an account with no login there (`as`), so that what reached the target came over the network. Anywhere else `executes` shows code execution through an entry: the input made the target start a program. Whether an attacker could deliver that input from afar is then the person's to judge from what the entry is, and you say it that way.
- What the flag shows in either case is that the target started one program at a known path, as whatever account the target runs as. It does not show that code of the attacker's own was brought onto the machine.
- Nothing else in Hades checks a result. Do not call a claim true because a round said so.
- A confirmed claim that has not passed `executes` is a fault a program reproduced through an entry. Call it that. Whether it is a vulnerability is for the target's maintainers to say under their own threat model: when curl's maintainer judged 45 machine-written reports that each came with a reproducer (November 2026), 5 were vulnerabilities and 36 were plain bugs. Say what the access was (`access` on a path in `/api/surface`: a write of so many bytes, a read, a crash at an address in the zero page), because that is the first thing a maintainer weighs.
- When `executes` passed, say what it was shown against. Its output has an `AGAINST:` line (`against` on the path in `/api/surface`, and in the digest): how the program the entry starts was built (position-independent or at fixed addresses, a stack protector, RELRO, a non-executable stack, fortified calls) and whether that machine randomizes addresses, read by the check from the program and the machine. Code execution against a program with fixed addresses and no stack protector is weaker evidence than against the program as distributions build it; never drop that line when you pass a result on.
- To hand a confirmed claim to someone outside the project, `GET /api/report?project=ID&id=K` returns it written up in Markdown from the record: use that as the base of an issue or a message instead of composing one from memory. Its heading and first paragraph are what the checks printed (the fault, its place, the way in, the access, how far it went). The round's own words come after, under "What the round said": no check tested those, so do not lift a sentence from there into a summary as if one had.

## Explain, when the person asks

When the person asks to understand something (how the target works, what the code looks like, what a result means, why a check said no), answer them, and save the explanation as a write-up so they can read it on the page and share it.

- A write-up is a Markdown file in `projects/<id>/writeups/` next to `server.py` (the digest gives the full path and lists the ones that exist). The file name is lower-case words joined by dashes and ends in `.md`; its first heading is its title.
- Revise the file that already covers the subject before adding another. One subject per file.
- Write it for someone who has not seen the project: start from what the thing is, show the real code or input you are describing with its file and line, and say plainly what is confirmed, what is only a claim, and what you did not check.
- A write-up is your explanation, not the record. No round reads it and no check tests it, so never put a result in a write-up that the record does not hold.

Its page link is `/#/<project>/writeups/<file name without .md>`. Give the person that link in your reply.

## Steer, when the person asks

The loop never waits for any of this. Everything is JSON POSTed to the server.

| To | Send |
|---|---|
| Queue leads | `/api/leads` `{"project", "leads": ["text", {"text", "score", "next"}]}` |
| Put a lead first, with its rounds to spend again | `/api/events` `{"project", "type": "research", "id", "priority": true, "source": "you"}` |
| Say how many rounds a lead is worth | the same, with `"score": 4` |
| Drop a lead or claim, rule it out, or reopen it | the same, with `"status": "superseded"`, `"contradicted"` or `"open"` |
| Overrule an assumption | `/api/events` `{"project", "type": "question", "id", "answer": "...", "source": "you"}` |
| Tell every round something | `/api/project` `{"project", "direction": "..."}` (`""` removes it) |
| Change the goal or rules | `/api/project` `{"project", "goal": "..."}` |
| Hold the loop before its next round, or release it | `/api/project` `{"project", "paused": true}` |

Use the person's own words for a direction or an answer, and tell them what is now set. Keep a direction to what the rounds should work on, not how: the brief is short on purpose.

## Set up a target

A result counts only after a program has replayed it, so a project has no checks, and can confirm nothing, until it has a target. When the person names what to attack, set it up for them: read how the target is built and how it is used, then send `POST /api/target` (or the same keys with `POST /api/new` to create the project too).

```json
{"project": "md4c",
 "source": "/full/path/to/the/checkout",
 "build": "make CC=gcc CFLAGS='-g -O1 -fsanitize=address,undefined -fno-sanitize-recover=undefined'",
 "entries": {"md2html": "./md2html/md2html /in"},
 "release": "make CC=gcc CFLAGS='-O2 -fPIE -fstack-protector-strong -D_FORTIFY_SOURCE=2' LDFLAGS='-pie -Wl,-z,relro,-z,now'",
 "image": "gcc:14", "harness": [],
 "upstream": "github.com/mity/md4c", "about": "md4c 0.5.2, a Markdown parser"}
```

- `source` is copied into the project and locked. `build` runs once in that tree, inside the `image` container, with no network: build with `-g` and the sanitizers that should speak.
- `entries` are the project's threat model: each is a command run in the built tree with the untrusted input at `/in`, and a result has to come in through one. Write only the documented, default ways the target is used: its own command-line tool, or a small harness that calls the public API as the documentation says. Name harness files you added in `harness` (each must be a file or folder in the tree); a fault in one is not the target's. An entry must pass the target's exit status through, and with `"image": "none"` it gets only a minimal environment (PATH, HOME, the locale, TMPDIR).
- One run of an entry gets 20 seconds and an input of at most 1 MiB unless you say otherwise: `"seconds"` (up to 3600) and `"max_bytes"`. The rounds are told both. Raise `seconds` for a target where a real exploit needs time, such as one that has to try many times or talk to a service at length: an exploit that works but runs past the limit does not pass.
- `release` is the build as it ships, with no sanitizers: `executes` runs on it, because a sanitizer stops an exploit at its first bad write. Build it the way the people who distribute the target do. A compiler image may harden nothing by default (the `gcc` images build a program at fixed addresses, with no stack protector and no fortified calls, which no distribution ships), so name the flags: `-O2 -fPIE -pie -fstack-protector-strong -D_FORTIFY_SOURCE=2 -Wl,-z,relro,-z,now` is close to what Debian, Ubuntu and Fedora build their packages with. The `check` command prints, for each entry, what code execution would be shown against; read that line to the person, and fix the build if it is softer than the real program. `upstream` is where the target's issues and history are. Leave either out if there is none.
- `"image": "none"` builds and runs the target on this machine with no container. Use it only when the person says the machine Hades runs on is itself disposable (a VM), or when an entry has to reach another machine, which a container with no network cannot. Say that you set it.
- When the target runs on another machine (a service or a whole system on a second VM), set `"image": "none"`, make each entry a script that sends the input there, and name that machine in `remote` as ssh reaches it. Code execution is then shown on that machine: the program is planted there before each run and its flag read back over ssh, so nothing counts until the flag comes back from it. Give `reset` too, a command run here before every run that puts that machine back (reverting a snapshot, restarting the service) and returns only once ssh answers again: without it a run meets whatever the last one left, and say so to the person. The account in `remote` has to be able to write `/tmp/hades-win` there, and the target has to see the same `/tmp` that account does: a service given a private one (systemd's `PrivateTmp`) can never start the program. For such a target give `program`, another full path for it (`/opt/hades/win`), in a folder that both that account and the target's own account can write.
- An exploit often has to talk to the target (read a leak, then write), which fixed bytes cannot do. So an entry may run its input as a program: `"attack": "python3 /in {host} 8080"`, where `{host}` is the machine's name. Such a target needs `"as"`: an account on the machine Hades runs on that holds no key to the target and that Hades's own account can run commands as with `sudo -n`. It cannot be the account Hades itself runs as. With `as` set:
  - Every entry is run as that account, and the only result that counts is code execution: the flag coming back. Nothing an entry writes is read as a fault (no fault line, no sanitizer report), because the entry may be the claim's own program.
  - Everything that account is running is ended before a check's runs and after each one, so keep it for this and nothing else.
  - Before any run counts the check tries to log in to the target as that account (as the target's user, the lab's user and its own name). The check runs only if every login was refused; if one works, or ssh could not get as far as being refused, it does not run. This catches a mistake in the setup, such as a lab machine cloned from the target with the same keys. It cannot find a key the account hides, so what holds is that no key that account can read opens the target.
  - For the flag to hold against the round too, run the agent as that account as well (a recipe whose command starts `sudo -n -u <account> --`, and a work folder that account can write): it then cannot read the checks' ssh key or the verdict key.
- When there is a second machine set up like the target for trying things on, name it in `lab` (as ssh reaches it, with `lab_reset` to put it back) and give the agent's account a key to it. The rounds are then told about the lab machine and not the target (the address is left out of what they are told, not hidden: `target.json` holds it, and an entry is handed `{host}` when a check runs): they may log in to it, debug on it and break it, and `vr.py try <project> <artifact>` (the brief gives the full command) runs an artifact against it exactly as the checks will against the target. The checks never use the lab machine.
- A Windows machine is set up the same way, with `"system": "windows"` beside `remote` (it needs OpenSSH and PowerShell). The program is then `C:\Users\Public\hades-win.cmd`. Nothing reads a sanitizer's report from another machine, so the entry script decides what a fault is there: it runs the target on the input (over the network, or with `scp` and `ssh`), and writes the `$HADES_FAULT` line when it sees one, such as an exit status that is an access violation.
- A target with no source (a program, a firmware image's files, a vendor's library) is set up from the folder that holds it: leave `build` out and set `"crashes": true`. The target dying of a fault signal is then a fault (SIGSEGV, SIGBUS, SIGILL, SIGFPE, or an abort where the C library says it found the heap or the stack corrupted; never an assertion or an exit status alone), and its place is the file and offset it died at, such as `tool+0x11d0`. That place is read by following the run with `kit/where.py`, which needs `python3` where the target runs (in the image) and Linux; without it the fault has no place, and the check says so. Each program in the tree is queued as a lead. Such a fault has no sanitizer's word on what the access was: report it as a crash at that place, and say whether the check printed that the address was in the zero page or that the instruction pointer was in no file. `crashes` is not for a target on another machine: there an entry script judges.
- Three more things a target can ask the checks to show, each by something only the target could have done. `"written": "/tmp/hades-made"`: a file each run takes away first; one that is there afterwards is a **file write**. `"secret": "/tmp/hades-kept"`: a file each run puts its own words in; a run whose output holds them is a **file read**. `"privilege": "root"` (or a user id): the planted program counts only when that account started it, read from who owns the file it leaves; use it when the entry already runs the input as a low account on the target, so that only a step up counts. All three work on a `remote` Linux machine as well as here, and with `as`. Choose paths the target has no documented way to read or write, and say which you set. They are claims like any other (`file write through <entry>`, `file read through <entry>`), ordered after code execution: `weight` 3 and 2.
- If no sanitizer speaks for the fault the person is after (a path that leaves its root, a check that is skipped), make the entry a script in the tree, named in `harness`, that writes one line `<kind> in <where>` to the file named by `$HADES_FAULT` when the property is broken. A target that runs on another machine is set up the same way: the script sends the input there and judges what comes back.

Once a claim is confirmed, Hades queues one more lead by itself, worth two rounds: the mistake behind that claim, made again elsewhere in the target. One confirmed fault is the best evidence of where the next is; drop the lead if the person does not want it.

The call queues a lead for each of the target's own source files of at least 50 lines (or, when the tree has no source files, for each program in it, worth two rounds; source files are known by extension: C, C++, Rust, Go, Java, Python, JavaScript and the like; not in a folder such as `tests`, `docs`, `examples`, `fuzz`, `vendor`, `third_party`, `build`, `tools` or `scripts`, nor a hidden one, nor a harness file), largest first, at most 100 of them, each worth one round, and returns a `check` command. What you learned setting it up is worth more than that sweep, so queue it too (`/api/leads`, score 3 or 4): each past security fix in the target's history (the commit, what it fixed, and whether the same mistake could remain beside it), and each place an entry hands untrusted input to code that parses it. Run that `check` command: it builds the target both ways and runs every entry on an empty input. Change the build and the entries (not the source) until it passes, and show the person the entries you wrote, because they decide what counts as a finding. Setting a target again replaces it and asks for every verdict again.

## Attack surface

The Attack surface page (`/#/<project>/surface`) is a map read from left to right, and `GET /api/surface?project=ID` returns what it draws. All of it comes from the record. Nobody declares it, no round writes it, and no check reads it.

- **Ways in** (`entries`): the target's entries, each with its command.
- **What the input passed through** (`paths`): one path for each claim whose fault `reproduces` saw. `steps` are the calls between the entry and the fault, outermost first: the frames of the sanitizer's report that are in the target's tree, a harness file's among them (marked `harness`). A `{"gap": n}` step is where n calls are missing: the check keeps both ends of a very deep stack and leaves the middle out. A fault judged by the entry, and code execution with no report, have no steps.
- **Fault**: what `reproduces` printed (`fault`, `where`, `runs`), with the claim's id and where it stands (`bucket`).
- **Code execution**: what `executes` said about that claim (`executes`), or nothing if it has not run.

Above the map is **What can count here** (`counts`), which is known before any round because it is worked out from the target alone: the kinds of fault the build's sanitizers report (`counts.counts`, read from the build line), what cannot count however real (`counts.not`, each with why: a sanitizer the build does not have, a wrong answer no entry script judges, a hang, anything the entries cannot reach), and where `executes` asks for code execution (`counts.execution`). The digest gives the same in its "can count" and "cannot count" lines. Read it to the person before a run, and when the map is empty: nothing found among the kinds that can count says nothing about the kinds that cannot. A sanitizer that a build script turns on without the build line naming it is not seen there. It describes the checks; no check reads it and no round is told it.

The map shows what a program saw, so it is not everything an input can reach: code no fault was reproduced in is not on it. A claim that no check has reproduced is not drawn either (`unplaced` lists those), nor is one that a check of the project's own reproduced without printing where the fault was (`unread`). When you describe the map, say that.

Under the map are the target's own source files (`files`), sized by lines and coloured by how far the record got there: untouched, queued, worked, claimed or confirmed. **Worked** means rounds were spent on a lead that names the file. It says where the effort went, never that the code is sound, so report it that way. A file is **confirmed** only when a confirmed claim's fault reproduced in it. A claim no check has placed shows as **claimed** on a file its own text names: that is a round's word. A name is matched only when it reads as a place (at least three characters, and not a plain short word).

## Retest

`POST /api/retest {"project", "source": "/full/path/to/another/version", "label": "v0.5.3"}` replays every confirmed claim on another version of the target's tree, built and run the way the checks build and run it. Each claim gets one result:
- **same**: the same fault.
- **other**: a different fault.
- **none**: no fault, 3 runs of 3. Either it is fixed there, or the input no longer reaches it. The retest does not say which.
- **unclear**: the runs hung, the entry could not start, or the runs disagreed. This says nothing either way.
- **error**: it could not run.

It runs in the background. The result shows on each claim, in the digest and in `/api/projects`, and it never changes a claim's standing. A retest run against an earlier target is marked stale, and its results are not shown on the claims. A target that runs on another machine (`remote`) cannot be retested here, because its entries reach the deployed version. Hades fetches nothing: check out or unpack the other version yourself, and give its path.

## Checks

A target gives the project these, in the `checks` list of `projects/<id>/project.json` next to `server.py` (a project made before the rename has it as `gates`, which is still read):

- **reproduces** (command): the input makes the target fault in its own code, the same in three runs of three, in a fresh container with no network. A hang, a leak and running out of memory are not faults. Code execution with no sanitizer report (the flag coming back) counts from one run of three, with no run showing anything else, and the line says how many.
- **distinct** (command): no other claim already holds the same kind of fault in the same function (a confirmed one, or one made before it). Code execution with no sanitizer report names no function, so two claims of it are one only when their inputs are the same bytes. A claim that takes another further must show that one's fault.
- **not reported** (refuter, extra check, only when `upstream` is set): a fresh round searched the internet for an earlier report and could cite none. It is an extra check because a machine may have no internet: a claim is confirmed without it, and it says so when it could not run. Leave `upstream` out and the project has no such check.
- **executes** (command, extra check): the artifact's exploit input (or the input itself) makes the target, built as it ships, start the program at `/tmp/hades-win`, which the check plants for each run. An exploit that is not the input itself must show, on the sanitizer build, the same fault as the input. That is code execution, shown and not argued. When it passes it also prints an `AGAINST:` line: what the program was built with and whether addresses were randomized where it ran. A claim that is confirmed but does not pass it is a reproduced fault that has not been taken to code execution; report the two apart.

Hades stops at the evidence. Writing a fix and reporting upstream are the person's; `GET /api/report` gives them the write-up to start from.

To add a check of the person's own, or to check a project that has no source tree, edit the `checks` list in that file and put each check's script in the project folder. There is no API for this. The file is read fresh every time.

```json
"artifact": "the path of a file holding the request that triggers the fault",
"lock": ["scope.md", "replay.py"],
"checks": [
  {"name": "reproduces", "command": "python3 {project}/replay.py"},
  {"name": "not reported", "recipe": "codex", "refute": "Look for an earlier report of this exact fault. Cite what you opened."},
  {"name": "on the release build", "command": "python3 {project}/replay.py --release", "required": false}
]
```

- A **command** check is run with the claim's artifact as its last argument, in the folder the claim's round worked in; exit code 0 passes, and 2 says the check could not run (trouble with the machine or the setup, not the claim), so it is run again; any other code says no. `{project}` is the project's folder, `{kit}` is Hades's `kit` folder and `{python}` is this machine's Python.
- A **refuter** (`refute`) is a fresh round that sees only the claim. It can name a `recipe` from `launchers.json` to run on another agent.
- At least one required check must be a command. A list of refuters alone counts as no checks: a model that could not refute a claim has not shown that the fault happens.
- An **extra check** is a command or refuter written with `"required": false`: another check beyond what every claim must pass. It runs only on confirmed claims, and the claim stays confirmed whatever it says. When the person wants a stronger test that only some claims will meet, add it this way instead of making it a required check. Confirmed claims are ordered by how many extra checks each also passed, then by `weight`. Report what each extra check said about a confirmed claim.
- Each refuter costs a whole model round per claim. Make a check a command whenever a program can decide it, and among checks of the same cost put the one that rejects most first.
- `lock` names files in the project folder that define the question. Change one and every verdict stops counting; reword a check and its own verdicts do. A verdict also counts only for the artifact as it was claimed: the server keeps a short hash of the file (and of the `input_file` or `exploit_file` it names in the round's folder), so the same name holding something else is another artifact.
- Only the loop records a verdict: it sends the key the server keeps in the work folder's `.hades/key`, and a verdict without it is refused. That stops a stray request, not an agent set on reading the file.
- A command check runs on this machine. Anything a round produced that it has to run goes in a container, as the kit's checks do.
- Test a check on something that should pass and something that should not, and show the person what you wrote. Never loosen or remove a check unless they ask.

## Run

Each loop works in a folder of its own, `<work folder>/<project>/<agent>/`, where the work folder is `HADES_WORK` (default `~/.hades/work`): outside this install, so a round does not find this file or `CLAUDE.md`. Claims' artifacts are there.

A round is an agent with a shell that reads, builds and runs the target's tree, so what is in the tree can steer it: a build script, a file a tool loads, text addressed to the agent. What it can then reach is whatever its account can. The digest's "Rounds run as" line says which account that is, read from the recipe. As Hades's own account a round can read this person's files and keys, use the network, call this API and read the key verdicts are recorded with; nothing in Hades stops it. Before starting a loop on a tree the person did not write or does not trust, tell them that line, and offer the two things that hold: a recipe whose command starts `sudo -n -u <account> --` (an account with no rights to this install, to `<work folder>/.hades` or to the target machine), or Hades on a machine that is thrown away. The checks do not depend on this: they replay only the artifact's bytes, in a container or on the target machine.

`POST /api/launch {"project": "<id>"}` starts the loop with the saved settings and `POST /api/stop {"project": "<id>"}` stops it. Starting a loop spends the person's model usage, so say what you are about to start and wait for a yes.

A launch starts one loop, and each of its rounds is a **coordinator**: it gets the brief, may hand tasks to **subagents** (fresh runs of the same recipe, each on one task the coordinator wrote, `subagents` of them at a time, 4 unless set), reads their replies, and alone writes the handoff. Nothing a subagent says is recorded or checked until the coordinator puts it on its own Results, Ruled out or Leads lines; the checks run on those as before. Each subagent is a model round and counts against `spend`. On a target with `"image": "none"` they run one at a time. When you report, say rounds and subagents apart (the digest's Spent line does), and do not call something a subagent replied a claim: it is one only once the coordinator's handoff made it one.

The way Hades ran before is still there: with `"subagents": 0` a round works alone, and `workers` 2 to 4 starts that many loops side by side, each on its own lead. A project saved with `workers` above 1 and no `subagents` runs that way unchanged. The two do not mix (`workers` above 1 with `subagents` above 0 is refused, and nothing is added beside a coordinator). To compare them for the person, run each on its own project with the same target and the same `spend`.

While loops that work alone are running, `POST /api/launch {"project": "<id>", "add": true}` starts one more beside them without stopping any (up to four on a project); add `"recipe"` to start a different agent on the same record. `POST /api/stop {"project": "<id>", "agent": "<name>"}` stops one. An added loop is offered the next free lead as a place to start and counts against the same spend limit. A target with `"image": "none"` takes one loop at a time, and a second is refused: there is one target and one flag there, so a round trying its exploit while a check runs could pass another claim's check.

To change how it runs, read `GET /api/project?project=<id>`, change the keys asked for, and send the whole `loop` object back with `POST /api/project {"project", "loop": {...}}`. The keys: `recipe`, `model`, `rounds` (0 = until stopped, or until a round finds nothing new, leaves no leads and nothing is queued), `timeout_min` (0 = no limit), `subagents` (0 to 8: how many subagents a round, as coordinator, may run at a time; 0 = rounds work alone), `workers` (1 to 4 loops side by side, each on its own lead and working alone), `spend` (the most model rounds one launch may use, research rounds, subagents and checking together; 0 = no limit), `keep_background`, `second_look` and `continuous`. Hades has no clock: to start a run at a set time, schedule the launch call yourself.

`continuous` (off unless set) is for a loop left running day and night. The loop then goes on round after round until it is stopped, paused or out of `spend`: `rounds` is not counted, and a round that found nothing and left no leads does not end it. Every round is told that the loop goes on, so it can leave the next one a place to start in its notes. A round that cannot start, or that ends within a minute with no handoff (an agent out of usage or logged out), is tried again after a wait that doubles up to an hour, so the loop outlasts a usage limit. Each such try still counts as a model round against `spend`. Nothing but `spend` bounds what a continuous loop costs, so say that when you turn it on, and set one unless the person says not to.

`POST /api/new {"project", "goal"}` creates a project; with `source`, `build` and `entries` it sets up the target in the same call. A project id that does not exist is refused everywhere else.

`second_look` (off unless set) is for a ruled-out lead. A round rules a lead out on its own word, and one round's word is weak: the same question put to a model twice has come back "impossible" once and with a working input once. With `"second_look": true`, the first Ruled out line on a lead does not close it. The reason is kept on the lead (`doubt` in `/api/research`) and left out of the next brief, the lead stays queued with one round more than its score, and that round, which goes to another loop when one is running, either finds something or rules it out too; only then is it closed, with both reasons. It costs one round more on every lead that is ruled out, which on a sweep of the files is close to twice the rounds, so say that when you turn it on. It holds from the next handoff, with no new launch; a lead the person rules out is closed at once either way. Suggest it when the queue is mostly file leads on a target that is hard to find anything in, or when two different models are running side by side.

Recipes live in `launchers.json` next to `server.py` (start from `launchers.example.json`): each has `command`, the argument list run each round with the brief on standard input (or `{brief_file}` / `{brief}` in an argument), and optionally `label`, `models`, and any loop setting (`rounds`, `timeout_min` and the rest) as its default. The file is read at every launch.
