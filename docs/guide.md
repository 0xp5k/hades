# Hades guide

Hades looks for vulnerabilities in a target you give it. It is four things.

- **A loop.** Each round starts an agent (Claude Code, Codex, any command) with no memory, hands it a brief, and saves
  the handoff it ends with.
- **A record.** One append-only log per project. Everything else is derived from it.
- **Checks.** Programs that replay a claimed fault against the target, in a container, before it counts. The round that
  made a result never judges it, and neither does another model.
- **A window.** The same facts as a page for you and as plain text for an assistant.

Nothing in it waits for you. The loop picks its own next piece of work, and where only you could decide it takes the
cautious option and writes down what it assumed. You start it from the page and read the page. To steer it or have it
explained, talk to an assistant (Claude, Codex) and point it at `GET /api/status?project=X`; `AGENTS.md` is its manual.

## Start it

    git clone https://github.com/0xp5k/hades && cd hades
    python3 scripts/hades.py

That checks the install (eight steps, a few seconds, no model), starts the server and opens http://127.0.0.1:8765. The
first time, it asks once whether the page's Start button may run an agent on this machine; yes writes `launchers.json`
with a recipe for each of Claude Code, Codex and OhMyPi it finds. Press Copy for Claude, tell your assistant what to
attack (it sets up the target), and press Start loop. The checks need Docker, unless the machine Hades runs on is
itself a throwaway VM and the target says so.

    python3 scripts/hades.py check   # only the check; exits 0 if everything works
    python3 server.py                # the server on its own

The server listens on this machine only, and everything that can reach it is trusted, except that a check's verdict is
taken only with the key in the work folder (see below). Run it where you would run the agents themselves.

Each loop works in a folder of its own outside the checkout: `~/.hades/work/<project>/<agent>/`, or under the folder
the `HADES_WORK` environment variable names. Outside, so that an agent does not find Hades's own `AGENTS.md` and
`CLAUDE.md` on its way up and read them as instructions. A server that finds an older install's `agent-work/` folder,
and no project yet in the work folder, moves it there once when it starts.

## The words

- **Target**: the source tree under attack, the command that builds it with sanitizers, and its **entries**: the
  commands through which untrusted input reaches it.
- **Lead**: a place to look, not yet settled. **Queued**: a lead in the queue. **Out of rounds**: a lead whose rounds
  are spent and that is still open.
- **Claim**: what a round says it found. **Ruled out**: examined, and nothing there.
- **Check**: a test a claim must pass; required unless it is an extra check. **Confirmed**: a claim that passed every
  required check. **Being checked**: a check is due. **Did not pass**: a required check said no, or could not run.
  **Not checked**: the next check is a command and the claim named nothing to run it on, or the project has no checks.
- **Extra check**: a check that is not required. It runs only on what is confirmed and never stops a claim.
- **Round**: one run of the agent. **Handoff**: the block it ends with.
- **Assumption**: something a round decided in your place.

These are the only words the brief, the digest, the page and this guide use for them.

## One round

1. The loop stops if it has reached its rounds, its hours or its spend limit, or a file named `STOP` is in its folder. It also stops after a round of its own that found nothing new and left no leads, when nothing is queued or being checked: another round would start from the same nothing.
   It waits while the project is paused.
2. It fetches the brief. The round chooses where to go. The first lead in the queue is offered as a place to start,
   and the other queued leads are listed as ones it may take instead. Only a lead the person put first is one the
   round is told to start on. A round is counted against the offered lead only if its handoff names that lead; a
   round that went elsewhere leaves it queued with its rounds unspent.
3. It runs the agent's command with the brief on standard input (`{brief_file}` and `{brief}` in an argument are
   replaced with a file holding it and with the text). Nothing is sent to a round after its brief.
4. It saves the round's output from its last `Handoff:` marker on as that round's **note**. The record is made from it.
5. It runs every check that is due on what the round claimed, then goes again.

Every round is asked to end with:

    Handoff: <what you did and what you observed>
    Results: <one line per result claimed>
    Ruled out: <one line per approach tested and seen to fail, with what showed it>
    Assumed: <anything only the person could have decided, and the cautious choice made instead>
    Leads: <one line per new place worth looking, each with its quickest test and [score: 1-4]>
    Next: <the single most useful next step>

Each `Results:` line becomes a claim; when the project has checks, the brief asks for it to end `[check: artifact]`,
naming what the checks run on. Each `Ruled out:` line is recorded so the ground is not covered twice; something that
turned out to be already known goes there too, with the reference. Each `Leads:` line becomes a lead. Each `Assumed:`
line stays in force until you overrule it. A line that starts with an id in brackets, like `[k12]`, settles that lead
or claim in place. Headings, bold labels, numbered lists and colour all parse. A round with no Handoff marker records
nothing, and the log says so.

## The brief

The brief says what counts and what is known. It does not say how to work: in the real runs the useful results came
from the agent's own ideas, so a test fails if the brief grows. It holds, in order:

- your direction, if you set one;
- the round's own last handoff, when that was about the same thing;
- the target, goal and rules;
- the checks, with the commands a round may run itself;
- what you decided, and assumptions in force;
- the latest handoff from another loop, when one is running beside it;
- what is confirmed; what is already known; claims that did not pass a check, with what the check said;
- titles of the other claims, the queue, leads out of rounds, and the newest ruled-out approaches;
- last, this round's lead.

The loop adds where the round is working, the time limit if there is one, and the handoff format. The How this works
page shows the whole of it, as a round would be sent it now.

## Leads

- **Where they come from.** Setting a target queues one for each of the target's own source files of at least 50
  lines, largest first and at most 100, each worth one round: a sweep, so no file goes unlooked at because a ranking
  thought little of it. Tests, documentation, examples, bundled code (folders such as `tests`, `docs`, `fuzz`,
  `vendor`, `third_party`, `build`, `tools`, `scripts`), hidden folders and the harness are left out. After that, a
  `Leads:` line in any handoff, or `POST /api/leads` with a list.
- **Score.** 1 to 5: how many rounds a lead is worth; 3 if nobody said; a round's own lead is capped at 4. A round
  spends one when it starts on the lead. When they are spent the lead is **out of rounds** and leaves the queue.
- **Order.** Leads you marked first, then the highest score, then the oldest. So a lead a round found evidence for
  goes ahead of the rest of the sweep.
- **A claim that did not pass a check is not queued.** It is listed in every brief with what the check said, and any round may
  repair it and claim it again by its id. Marking it gives it a round of its own.

## The target and its checks

A result has to be replayed by a program before it counts. A model that could not refute a claim has not shown that
the fault happens, so a project has checks only once it has a target, and until then every result stays a claim.

`POST /api/target` (or the same keys on `POST /api/new`) sets one:

    {"project": "md4c",
     "source": "/full/path/to/the/checkout",
     "build": "make CC=gcc CFLAGS='-g -O1 -fsanitize=address,undefined -fno-sanitize-recover=undefined'",
     "entries": {"md2html": "./md2html/md2html /in"},
     "release": "make CC=gcc CFLAGS='-O2 -fPIE -fstack-protector-strong -D_FORTIFY_SOURCE=2' LDFLAGS='-pie -Wl,-z,relro,-z,now'",
     "image": "gcc:14", "harness": [],
     "upstream": "github.com/mity/md4c", "about": "md4c 0.5.2, a Markdown parser"}

- **source** is copied into the project as `src/` (without `.git`). That copy is what the checks build, and it is
  locked: change it and every verdict is asked for again. The kit's own programs are part of what a verdict is
  bound to as well, so a changed `kit/vr.py` asks for them again too. Each loop starts in a copy of its own.
- **build** runs once in the tree, in the `image` container (default `gcc:14`), with no network. Build with `-g` and
  the sanitizers you want to speak: address, undefined behaviour, memory.
- **entries** are how untrusted bytes reach the target: each is a command run in the built tree with the input at
  `/in`. A result has to come in through one of them, so they are the project's threat model. Write the documented,
  default ways the target is used (its command-line tool, or a small harness that calls the public API the way the
  documentation says), and a fault that needs an unusual configuration cannot be claimed at all.
- **image** may be `"none"`: the tree is copied to a folder of its own on this machine, built there and run there, with
  no container. That is for when the machine Hades runs on is itself thrown away afterwards (a VM), and for an entry
  that has to reach another machine, which a container with no network cannot. Nothing then stands between what the
  target does with an input and the machine, so it is never the default.
- **remote**, with `"image": "none"`, is the machine the target runs on when that is not this one, as ssh reaches it
  (`user@vm`). The entries stay here and send the input there. **reset**, also with `"image": "none"`, is a command run
  here before every run a check makes, to put the target back: reverting a snapshot, restarting a service.
  **system** is `"windows"` when that machine runs Windows (it needs OpenSSH and PowerShell); the program is then
  `C:\Users\Public\hades-win.cmd`.
- **harness** names files in the tree that are not the target's own code (`./tool.c` and `tool.c` are the same; one
  that is not in the tree is refused). A fault whose first frame is there is not the target's. **upstream** is where its issues and history are.
- **release** is the build as it ships: no sanitizers. `executes` runs on it, because a sanitizer stops an exploit at
  its first bad write. Without it `executes` runs on the sanitizer build and says so. Build it the way the target is
  distributed: the `gcc` container images harden nothing by default (fixed addresses, no stack protector, no fortified
  calls), which is softer than any packaged copy, so name the flags a distribution uses. The check of a new target
  prints what code execution would be shown against, for each entry, and every `executes` that passes prints it again.

It gives the project these checks, in the `checks` list of `project.json`, and writes `target.json`:

| Check | Kind | What it decides |
|---|---|---|
| `reproduces` | command | The input makes the target fault in its own code, or start a program it was never meant to run, the same three runs of three, in a fresh container with no network and no privileges. A hang, a leak and running out of memory are not faults |
| `distinct` | command | No other claim already holds the same fault: the same kind, in the same function |
| `not reported` | refuter, extra check, only with `upstream` | A fresh round searched the tracker and history on the internet and could cite no earlier report. A claim is confirmed without it, since a machine may have no internet |
| `executes` | command, extra check | On the build as it ships, the exploit input makes the target start the program the check planted: code execution. An exploit that is not the input itself must show the same fault as the input on the sanitizer build |

An artifact is a JSON file the round writes: `{"entry": "md2html", "input_hex": "..."}`, with `input_text` or
`input_file` in place of `input_hex`, and optionally `exploit_hex` (or `exploit_text`, `exploit_file`): a second input
through the same entry, for the build as it ships. Only those bytes cross into the container. Nothing a round wrote
runs on your machine.

After setting a target, run the check the call returns:

    python3 kit/vr.py build projects/md4c

It builds the tree both ways and runs every entry once on an empty input. A target is right when each build works,
every entry runs and none faults on nothing.

**A target no sanitizer speaks for** (a logic flaw: a path that leaves its root, a check that is skipped) can still
have a program decide. Make the entry a script, in the tree and named in `harness`, that runs the target on the input
and writes one line, `<kind> in <where>`, to the file named by `$HADES_FAULT` when the property it guards is broken.
A target that runs on another machine (a service on a second VM) is the same case: with `"image": "none"` the script
sends the input there and judges the answer, and `reset` puts that machine back as it was before every run.

**A target with no source.** Give the folder that holds the programs as `source`, leave `build` out and set
`"crashes": true`. The target dying of SIGSEGV, SIGBUS, SIGILL or SIGFPE is then a fault, and so is an abort where the C
library says it found the heap or the stack corrupted; an assertion, a plain `abort()` and an exit status alone are not.
The check makes the run once more, followed by `kit/where.py` (ptrace, so Linux, and `python3` where the target runs),
and the fault's place is the file and offset the process died at, such as `tool+0x11d0`: address randomization does not
move it, so `distinct` can compare it. When the run died in a library, or at an address in no file, the place is the
first of the tree's own code found on the stack, and the check says which. Each program in the tree is queued as a lead.

**File write, file read, and who ran it.** Three optional keys ask the checks for steps short of, or beyond, plain code
execution, each shown by something only the target could have done. `written` names a file that is taken away before
every run: there afterwards, it is a file write. `secret` names a file every run puts words of its own in: a run whose
output holds them is a file read. `privilege` (`"root"` or a user id) makes the planted program count only when that
account started it, read from who owns the file it leaves. They work in a container, on this machine and on a `remote`
Linux machine, and with `as`.

**A reproduced fault, or code execution.** In every run a check makes, a small program exists at `/tmp/hades-win`. It
leaves a mark that holds a number made for that run, so no input can leave the mark itself: the target has to start
the program. A run in which it did has executed what the input chose. On the sanitizer build that is a fault like any
other, which is how a command injection, which no sanitizer reports, is confirmed. `executes` asks for it on the
build as it ships, where memory corruption has to be turned into control without a sanitizer stopping it. It runs
three times and one is enough; its line says how many. It is an extra check: a result that is confirmed and does
not pass it is a reproduced fault nobody has taken to code execution, and confirmed results that pass it come first.

**A flag on another machine.** When the target has a `remote`, the program is planted on that machine over ssh before
each run and the flag it leaves is read back the same way. Until the flag comes back from that machine, nothing has
been executed on it, however the exploit looks from here. One run with an empty input comes first: a flag that comes
back from that one was not earned, and the check stops and says the machine is not as it should be.

**Chains.** A round sees every confirmed claim in its brief, with its artifact, and is free to use one as a step
toward another. To take a confirmed claim further (a fault turned into code execution, a better exploit for it) it starts a Results
line with that claim's id and names the new artifact. That records a new claim, which names the one it takes further
(`further`), has to pass every check itself, and must show the same fault as the one it takes further (a different
fault is a claim of its own); meanwhile the confirmed claim is untouched, so a weak attempt costs
it nothing. Once the new claim is confirmed, the one it takes further is shown as dropped, "taken further as" the new
one; that is read from the verdicts, so if the new claim's verdicts stop counting, the older claim is confirmed again. The
same artifact named again changes nothing. One artifact is one input through one entry, so a chain that takes
several messages needs an entry that sends them in order.

**What Hades leaves to you.** The fix, and the report upstream. `GET /api/report` writes a confirmed result up from
the record: the input, the sanitizer's report, how to see it without Hades, and what each check said.

### Checks of your own

The checks are the `checks` list in `project.json`, read fresh every time (a project made before the list was renamed
has it as `gates`, which is still read). No API writes a single check, so a round cannot change one through the server.
Add to what the target gave, or write the whole list for a project with no source tree:

    "artifact": "the path of a file holding the request that triggers the fault",
    "lock": ["scope.md", "replay.py"],
    "checks": [
      {"name": "reproduces", "command": "python3 {project}/replay.py"},
      {"name": "not reported", "recipe": "codex", "refute": "Find an earlier report of this fault. Cite what you opened."},
      {"name": "on the release build", "command": "python3 {project}/replay.py --release", "required": false}
    ]

- **A command.** Run with the claim's artifact as its last argument (or where you write `{artifact}`). `{project}` is
  the project's folder, `{kit}` is Hades's `kit/` folder and `{python}` is the Python Hades runs under. Exit code 0
  passes; 2 says the check could not run (the machine or the setup, not the claim); any other code says no. One that
  exits 2, cannot start or runs out of time (`timeout_min`, default 10) is run again, three times in all. On Windows a
  `.cmd` or `.bat` check is refused.
- **A refuter.** A fresh round given only the claim (its line and what the round wrote under it), its artifact, your instruction and the verdict lines to end with. It ends `Verdict: refuted`,
  `Verdict: known` (already reported: the claim does not pass, for good) or `Verdict: stands`. It may name a `"recipe"`
  from `launchers.json` to run on a different agent: another model's check, or one with web access.
- **At least one required check must be a command.** A list of refuters alone is no checks at all.
- **An extra check** is a command or refuter with `"required": false`. It runs only on claims the required checks
  have confirmed, and whatever it says the claim stays confirmed. Confirmed results are ordered by how many
  extra checks each also passed, then by what the fault was as the check printed it (the planted program started, a write,
  a read, anything else: `weight`, 4 to 1); Hades asks no model how much a result matters.

**Which run when.** Every due check runs after each research round, so the next brief carries the verdicts. A refuter
is a whole round of a model, so make a check a command whenever a program can decide it, and among checks of the same
cost put the one that rejects most first.

**What verdicts are bound to.** Each verdict is stamped with its own check and the files `lock` names, every one of
them. Reword a check and its verdicts are stale; change a locked file and all are. A verdict counts only for the
artifact the claim names now, as it was when it was claimed: the server keeps a short hash of the file, and of the
`input_file` or `exploit_file` it names inside the round's folder, so the same name holding something else is another
artifact. A report says so when the file on disk no longer matches what was checked.

**Who records a verdict.** Only the loop that ran the check. It sends the key the server made in the work folder's
`.hades/key` (readable by your user only), and a verdict without it, or without the fingerprint it ran under, is
refused. The loop gives the key neither to the agent nor to a check, but the file is two folders above every round's
working folder: it stops a stray request, nothing more.

A check sees the artifact name as the agent wrote it, so treat it as untrusted, and run what a round produced in a
container, as the kit does.

## Running it

Loop settings live in `project.json` under `loop` and are set from Settings or `POST /api/project`:

| Setting | Values | Default |
|---|---|---|
| `recipe` | a name from `launchers.json` | the only one, if there is one |
| `model` | a model name for the recipe's command | the recipe's own |
| `rounds` | 0 (until stopped) to 500 | 4 |
| `timeout_min` | minutes per round, 0 (no limit) to 1440 | 0 |
| `subagents` | 0 to 8: how many subagents a round, as coordinator, may have running at a time; 0 for rounds that work alone | 4 (0 when `workers` is above 1) |
| `workers` | 1 to 4 loops side by side, each working alone | 1 |
| `spend` | the most model rounds one launch may use: research rounds, subagents and checking together; 0 for no limit | 0 |
| `second_look` | a lead one round rules out stays queued for one more round, which is not shown the first one's reasons, and is closed only if that round rules it out too. One more round on every lead that is ruled out; holds from the next handoff | false |
| `continuous` | the loop goes on until it is stopped, paused or out of `spend`, whatever `rounds` says and however little the last round found; a round that cannot start is tried again after a wait that doubles up to an hour | false |
| `keep_background` | leave what the agent started running between rounds: its processes, and containers that mount its folder. Off, both are stopped when a round ends; on, when the loop ends | false |

**One coordinator, with subagents.** A launch starts one loop, and each of its rounds is a coordinator. It is sent
the same brief as before (the queue, the claims, what the checks said) and one thing more: a command that hands a
task to a subagent.

```sh
python3 <sub.py> <the round's address> start --lead k12 task.md   # one subagent for each file; prints s1, s2, ...
python3 <sub.py> <the round's address> wait                       # the replies that have come in, and who is still running
python3 <sub.py> <the round's address> stop s2
```

A subagent is a fresh run of the same recipe, in the coordinator's folder, with no memory. It is told the target, the
goal, the rules and the checks, then the task the coordinator wrote, and nothing else; its files go under
`sub/round-<n>/<name>/`. Its reply goes back to the coordinator and nowhere else: nothing is recorded from it, and a
subagent cannot start subagents. The record is still made from one handoff a round, the coordinator's, and the checks
still run on that handoff's Results lines after the round. That is the point of the shape: one agent holds the whole
picture, decides how the work divides, reads every reply, and is the only writer of the record, where loops side by
side each saw one lead and wrote their own.

- At most `subagents` run at a time; the rest wait their turn, and a round may start 24 in all.
- Each subagent is a model round: it counts against `spend`, and none starts once the limit is reached.
- A subagent started with `--lead` has a round counted against that lead, as a round offered it would.
- Subagents end when the coordinator's reply ends, or at the round's time limit.
- On a target that is not in containers (`"image": "none"`) one runs at a time, because there is one target and one flag.
- The command works from any agent that has a shell. The Terminal shows each subagent's tool calls under its name.

**Loops side by side, the way Hades ran before.** Set `"subagents": 0` and `workers` above 1, and a launch starts
that many loops of the recipe (`<recipe>-1`, `<recipe>-2`). They share the record and nothing else: each has its own
folder, is given a different lead, works alone, and runs the checks on its own claims. A project saved with `workers`
above 1 and no `subagents` runs this way without being changed. The two do not mix: a coordinator is the only loop on
its project. To compare them, run each on a fresh project with the same target and the same `spend`.

**Adding and removing loops while it runs.** Beside loops that work alone (not beside a coordinator), Add a loop on Terminal, or `POST /api/launch {"project", "add": true}`,
starts one more loop beside those running and leaves them as they are, up to four on a project. It runs under the
same settings unless you send others, and `"recipe"` there starts a different agent beside the first, which is how to
put a second model on the same record. `POST /api/stop {"project", "agent": "<name>"}` stops one and leaves the rest.

**One spend limit.** The server counts the model rounds a launch has used and every loop asks before each one, so the
limit holds however many loops there are and whenever they joined. It can be passed by the rounds already under way
when it is reached. Hades has no clock: to run more at night, have an assistant or a scheduler send the launch then.

A recipe in `launchers.json` has `command` (the argument list run each round), and optionally `label`, `models`,
and any loop setting (`rounds`, `timeout_min` and the rest) as its default. Tools and permissions are whatever the command says. A direct `claude -p` command is shown
as it works; any other program's output is shown as it prints.

To run the loop yourself, from the folder the agent should work in (with the same `HADES_WORK` as the server, if you
set one, so it finds the key for its verdicts):

    python3 /path/to/hades/scripts/loop.py my-project --agent claude-1 -- claude -p

## The page

A sidebar holds the project picker and four views. **Findings**, the default: a count of what is confirmed, what
runs code (confirmed and passed `executes`), what is being checked, what did not pass and what is queued; then every
claim and lead in one table with its standing, its fault (the kind, and the function and whether it reads or writes
when known), where it points (the first `file:line` it cites), the project's checks with each one's verdict, its
rounds and its age. Press a row to open what the round wrote, each check's output, the artifact and the history. A
ruled-out lead shows what its ruling rests on, read from the round's own words: the most inputs it says it ran,
"source read", or "stated". **Terminal**, for telling at a glance whether the loops are working, stuck or spending:
Loops (one row per running loop with what it is working on, its round, how long the round has run against its time
limit, when it last printed anything, and its state; Settings, Add a loop, Start and Stop; what has been spent),
Activity (what the record says happened, newest first: claims, check verdicts, rulings, leads queued, assumptions,
rounds started and finished), Rounds (one row per round with its lead, duration, cost and outcome: claim, ruled out,
nothing new, failed or timed out; press one to read its handoff) and Output (the loop's output as it happens, folded
away until you open it). **Discussion**: the message board,
notes between you, your assistant and other agents; send one at the bottom. **Miscellaneous**: the write-ups, see
below. At the foot of the sidebar: **Project** (the goal, the target and its entries, the rules, the direction, and
what rounds assumed), **How this works** (the brief a round would be sent now and what each check runs), Copy for
Claude, and the switch between dark and light (the page follows the system until you use it). Everything else is
done through an assistant.

**When the record gets long.** The table shows fifty rows at a time, with Show more and Show all. The standing tabs
and the counts narrow it; search narrows it further, and so do the filters beside the search box: Fault (the kind,
read from the `reproduces` check's output or else the round's text), Access (read or write), Component (the file a
row points at, or for a target of several libraries the library it names) and Entry. A filter shows only when the
rows have two or more values for it. The tab, the search and the filters are kept in the address
(`#/<project>/research?standing=confirmed&fault=heap-buffer-overflow&q=title`), so a view can be linked, and Copy
view copies it as one line for your assistant. The brief and the digest cut their lists short too, and say how many
they left out.

**Digging into one claim.** Details shows each check's last line, with the rest of its output one press away, and
Show the file shows the claim's artifact as it is on disk (text up to 64 kB, and only from the project's own working
folders in the work folder).

**Handing a result to someone else.** Copy as report, on a confirmed claim, copies it written up in Markdown: what
a program saw (the fault, its place, the way in, what the bad access was, and whether it reached code execution and
against which protections), then the round's own words under a heading that says no check tested them, the input,
the command that shows it again, and what each check said. The server assembles it from the record, so no model
spends a round on it, and this machine's paths are taken out. A reproduced fault is not called a vulnerability there:
that is for the target's maintainers to say.

**Since you last looked.** When you come back to Findings it says what changed while you were away: how many more
are confirmed, did not pass, are being checked, ruled out or queued, and how many rounds ran. The earlier counts are kept in your browser only.

**Run details** (the i beside Output, and in each opened round) shows the command and the exact text given to the agent for a round.

**Write-ups** holds explanations your assistant wrote for you: how the target works, what a result means. Ask for
one in plain words. Each is a Markdown file in `projects/<id>/writeups/`, so it can be shared, edited and kept like any
document. A write-up is not part of the record: no round reads it and no check tests it.

## The API

| Call | What it does |
|---|---|
| `GET /api/messages?project=X` | The latest 20 board messages, newest first |
| `POST /api/messages` | Post a board message with `project`, `agent`, and `text` |
| `GET  /api/status?project=X` | Plain text: where the project stands and what can be done. Read this first |
| `GET  /api/brief?project=X&agent=NAME` | The brief one round would get |
| `GET  /api/research?project=X` | Every lead and claim with where it stands |
| `GET  /api/events?project=X&after=N` | The log, 5,000 events at a time |
| `GET  /api/project?project=X`, `/api/projects` | Config; every project with its running loops and recipes |
| `GET  /api/checks?project=X&agent=NAME` | The checks now due: what the loop should run next |
| `GET  /api/writeup?project=X&name=N` | One write-up, with its text |
| `GET  /api/artifact?project=X&id=K` | The file a claim names as its artifact, for reading |
| `GET  /api/report?project=X&id=K` | One confirmed result written up in Markdown, from the record |
| `POST /api/leads` | Queue leads: `{"project", "leads": ["text", {"text", "score", "next"}]}` |
| `POST /api/events` | An `activity`, a `note`, a `question`, or `research` |
| `POST /api/project` | Set `goal`, `rules`, `direction`, `paused` or `loop` (the target only through `/api/target`) |
| `POST /api/new` | Create a project: `{"project", "goal"}`, and with `source`, `build` and `entries` its target too |
| `POST /api/target` | Give a project its target and the kit's checks: `{"project", "source", "build", "entries"}` |
| `POST /api/launch`, `/api/stop` | Start and stop the project's loops; `"add": true` starts one more, `"agent"` stops one |

`/api/research` returns each thread with `status` (`open` a lead, `supported` a claim, `contradicted` ruled out,
`superseded` dropped), its `checks` verdicts (each with `live`: whether it still counts), and where it stands: `bucket`
(`confirmed`, `not_passed`, `checking`, `not_checked`, `ruled_out`, `queued`, `out_of_rounds`, `dropped`), `state`
(`confirmed`, `checking`, `not_checked`, `failed` or `error`; empty for what is not a claim), `at` (the check it is
at), `standing`, `lead` (whether it is a lead to work), `beyond` (the extra checks a confirmed claim also passed),
`place` in the queue, `working` (the agent on it now), `digest` (the short hash of its artifact when claimed),
`further` (the confirmed claim it takes further) and `taken_further` (on a confirmed claim shown as dropped: the claim
that took it further).

Writes must be JSON from this machine; a request from another site is refused. A read that names a project that does
not exist is answered 404.

## Windows

Run `py -3 scripts\hades.py`. The loop starts in its own process group and Stop ends its whole tree. A bare program
name in a recipe is looked up on PATH first, so `claude.cmd` shims start without a shell.

## Files

| File | What it is |
|---|---|
| `scripts/hades.py` | The front door: checks the install, then starts the server |
| `server.py` | The record, the brief, the checks' bookkeeping, launching |
| `scripts/loop.py` | Runs an agent in rounds and runs the checks |
| `kit/vr.py` | The checks a target gets: replay in a container, distinct, executes |
| `index.html` | The page |
| `launchers.json`, `projects/` | Your recipes and your records. Not in version control |
| `~/.hades/work/` (or `HADES_WORK`) | The folders loops work in, one per project and loop, and `.hades/` with the verdict key, run details, and each loop's terminal log and process id (`.hades/loops/<project>/<loop>/`), which are kept out of the folder the agent works in. Outside the checkout |

## Known limits

- The checks guard against a claim that is wrong, not against a round that attacks the checks. A round runs as the
  same user on the same machine as Hades, so it could reach the record, the builds, the planted program and the
  verdict key, and edit a check or a locked file. The key only stops a stray request. To close that, run the agent in a
  sandbox that cannot reach Hades's folders (a recipe's own sandbox flag, set so the agent can neither read nor write them), or
  run Hades in a throwaway VM with the target on another. For a result that matters, run the checks yourself.
- A verdict is about what the artifact held when it was claimed: a verdict that arrives after the file changed is
  recorded as could not run. A file changed and changed back while a check is running on it is not noticed.
- An entry has to pass the target's exit status through (`exec` it, or end with it): the undefined-behaviour
  sanitizer's report is believed only with the exit status the check chose for that run, so a wrapper that hides it
  hides the fault.
- When the input is itself a program (an interpreter, a VM), it can read the environment and write files, and so
  write the fault line or a sanitizer report itself. Give such a target an entry that turns file and environment
  access off, or count only what `executes` shows.
- `executes` checks that the exploit trips the claimed fault first on the sanitizer build. An exploit that trips the
  claimed fault and then reaches code execution through a second fault still passes, and one whose bytes trip an
  earlier, harmless report is refused.
- The flag shows that something on the target's machine read the planted program and wrote its flag file. A target bug that can
  both read and write files of the attacker's choosing can do that without starting the program, and passes `executes` all the same.
- A refuter is a model judging a model. A claim it lets through has only failed to be killed, which is why one never
  confirms anything without a command before it.
- `reproduces` shows that an input faults the target through an entry you declared. Whether that entry is how the
  target is really used, and how much the fault matters, are yours to judge.
- `executes` shows code execution where the target ran, a container or the `remote` machine, with the mitigations
  that build and that system have, and its `AGAINST:` line says which: how the program the entry starts was built and
  whether addresses were randomized, read from the program and the machine. It reads the program the entry names, not
  a library that program loads, and for a `remote` only the machine's setting. It says nothing about another system's. With a `remote`, the rounds and the checks
  use the same ssh access, so a round could log in and change that machine; `reset` from a snapshot is what undoes
  it, and a machine that died from an input is not yet read as a fault. To keep an exploit that is a program from logging in, give the
  target `as` (entries run as an account with no key to it), run the agent as that account too, and give the rounds a `lab` machine of
  their own. With `as`, only the flag counts, and that account's processes are ended around every run. The login the check tries
  before its runs catches a setup mistake (a key that account holds by default, a lab cloned with the target's keys); it cannot find
  a key the account hides. The target's address is not a secret from a round: `target.json` holds it and an entry is handed it.
  Hades's API on this machine is still open to a round, and a round run as Hades's own account can read everything
  that account can, the verdict key included: the digest's "Rounds run as" line says which account a round is. Code
  execution with no sanitizer report names no function, so two claims of it are one only when their inputs are the same bytes: two
  inputs for one flaw both count, and telling them apart is yours.
- A target with `"image": "none"` is one machine with one `/tmp/hades-win`, so it takes one loop at a time. On the `remote` machine the
  account the checks log in with has to be able to write that file, and the target has to see the same `/tmp` (not a private one, as
  systemd's `PrivateTmp` gives a service; for such a target, `program` names another path for it). A flag written by another account stays in `/tmp` until `reset` clears it; it is never
  mistaken for a later run's, because each run's flag is its own.
- On another machine nothing reads a sanitizer's report, so a fault there is whatever the entry script reports. The
  no-container mode on the machine Hades runs on needs a POSIX shell: on a Windows host use containers.
- A fault with no sanitizer (`crashes`) is placed by one instruction's offset in a file: two bad accesses a few instructions apart
  in one function are two claims, and every fault that dies in the same library call from the same caller is one. A place read off
  the stack is a hint, not an unwound frame. Nothing says whether the access was a read or a write, so such a fault weighs 1 until it
  is taken further. A target that echoes its input to standard error and then aborts can make an abort read as corrupted memory.
- `written` and `secret` show that the target made or gave back one file. A target with a documented way to do that passes without
  any flaw, as one with a documented way to run a program passes the flag: the paths and the entries are yours to choose. A file the
  checks' account cannot take away from the other machine stops the check until `reset` clears it.
- Two faults in one function with the same kind of fault count as one, and one root cause reached through two
  functions counts as two. Each built target is kept as a container image named `hades-kit-<project>`; old ones are
  yours to remove.
- Spend is counted in model rounds, not tokens or money, and only for loops started from the page or the API. The
  limit belongs to the server that started them: loops that outlive a server restart run without it.
- If `project.json` stops being valid JSON the loop holds and says why. That is the one thing it waits for.
