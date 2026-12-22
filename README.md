<h1><picture><source media="(prefers-color-scheme: dark)" srcset="docs/brand/hades-orbit-lockup-white.svg"><img src="docs/brand/hades-orbit-lockup-black.svg" height="56" alt="Hades"></picture></h1>

Hades looks for vulnerabilities in programs with no source: a binary, a firmware image's programs, a Windows service on a VM. A source tree works too. A planner decides where to look, workers do the looking, and a finding counts only after a program has replayed its input against the target.

It is Python 3 with the standard library only. The agents are whatever command-line agent you already use: Claude Code, Codex, or any command that reads a brief on standard input.

![A task's findings](docs/screens/findings.jpg)

## Run it

Open Claude Code, Oh My Pi or whatever agent you use in this folder and say:

> Set up Hades for me.

It starts the page at http://127.0.0.1:8765 and makes your first task with you. You need Python 3, on Linux, macOS or Windows, and somewhere for the target to run: Docker, or a VM that Hades reaches over ssh. On Windows the engine's tests pass; the checks have not been run from there yet.

To start the page yourself: `python3 -m engine serve`.

> [!TIP]
> **Lost? Ask your agent** (it reads [AGENTS.md](AGENTS.md)). It can do everything the page does: make a task, pick the agent and model and test them, change settings, start and stop, and tell you what a finding does and does not show.

## How it works

It is a Ralph loop with a referee. Every run is a fresh agent with no memory: Hades writes it a brief from the record, runs one command, and keeps what it wrote back.

```mermaid
flowchart LR
    R[("Record<br/>graph.db")] -->|brief| P["Planner run"]
    P -->|intents| Q["Queue"]
    Q -->|"one intent + brief"| W["Worker runs"]
    W -->|facts| R
    W -->|findings| C{"Checks<br/>in a container or on a VM"}
    C -->|"confirmed or rejected"| R
```

A run is one command from `launchers.json`, started in the run's own copy of the target. For Oh My Pi:

```sh
omp -p --no-session --auto-approve --model openrouter/z-ai/glm-5.3 @runs/w3.brief
```

The agent writes back through one command, `hx` (`hx fact`, `hx finding`, `hx done`). Twice a second the engine closes finished runs, gives queued intents to free workers, and wakes the planner when something changed.

The planner can be left out. With the `loop` setting at `workers`, each worker reads the record and picks its own work, and the runs a planner would have used go to workers. Which loop finds more for the same tokens has not been measured yet; the setting is there to measure it.

The checks are the referee: `reproduces` replays a finding's input three times with no network, `distinct` rejects a repeat, and `executes` shows code execution by having the target start a planted program. They run where the target runs: in a container with no network, or on a VM that is reset before every run.

Models oversell. With the `refute` setting on, each confirmed finding also gets a refuter: a fresh run, on another model if you name one, whose only job is to argue against what the worker wrote. Its word is shown beside the checks and changes no verdict.

![A finding with its checks](docs/screens/finding.jpg)

## What a result means

A confirmed finding is a fault that a program reproduced through an entry. Whether it is a vulnerability is for the target's maintainers to say. Only a finding that passed `executes` shows code execution, and its `AGAINST:` line says what that was shown against.

## Limits and cost

Each task has a cap on runs and hours, a number of workers, and a schedule that changes the workers by day and hour. The page shows tokens and spend by day from what the agents report.

![The LLM usage panel](docs/screens/usage.jpg)

The agents are not contained: a run has a shell as whatever account starts it. When the target is not yours, run Hades on a machine you can throw away.

## The research behind it

Each line says what the source measured, as read through a tool that summarises pages. None of them measured Hades.

- A finding counts only after a replay: tools that report without replaying had false-discovery rates of 85 to 100% on real projects ([Li et al., 2026](https://arxiv.org/html/2601.19239v1)).
- The checks sit outside the prompt: a harness that replayed every proof took one model from 6 findings with 33% false to 14 with none, while describing the method in the prompt took it from 6 to 7 ([arXiv 2606.22263](https://arxiv.org/html/2606.22263)).
- The asset graph shows the planner what nobody has touched: agents read a shrinking share of a large tree, and separate agents on separate parts raised bug-site coverage from 72% to 90% ([arXiv 2612.18102](https://arxiv.org/html/2612.18102)).
- Briefs are short and state facts: a one-sentence prompt with one agent per ranked file is the scaffold Anthropic described for its own vulnerability research ([Anthropic, 2026](https://www.anthropic.com/research/mythos-preview)).
- A confirmed finding is called a reproduced fault: of 45 machine-written reports with reproducers sent to curl, the maintainer judged 5 vulnerabilities and 36 plain bugs ([Stenberg, 2026](https://daniel.haxx.se/blog/2026/11/18/curl-on-oss-scanner/)).
- Code execution is shown by a planted program and no model judges it ([Anthropic Frontier Red Team, 2026](https://www.anthropic.com/research/exploit-evals)).
- A result says what code execution was shown against: on one benchmark the best agent's 157 working exploits fell to 45 with mitigations on ([ExploitGym, 2026](https://rdi.berkeley.edu/blog/exploitgym/)), and on stripped binaries 20 fell to 2 with hardening ([CyberBinGym, 2026](https://arxiv.org/pdf/2611.10723)).
- A worker sent to take a finding further is given its artifact, its fault line and the run whose output holds the earlier work: earlier attempts' logs raised binary exploitation success from 2% to 26% ([Ricerca Security, 2026](https://www.ieee-security.org/TC/SP2026/downloads/posters/sp2026posters-final21.pdf)).
- With no source, the brief says which disassemblers were found: removing the disassembler server cut unique bugs found by 67%, and removing symbols by 37% ([DeepBinary, 2026](https://arxiv.org/abs/2611.33486)).
- No decompiler or tool set is built in: an agent with a disassembler it scripts itself did better than one without, and a larger wrapped tool set cost 2.5 times the tokens for the same score ([BinREx, 2026](https://www.usenix.org/system/files/usenixsecurity26-liu-yuzhe.pdf)). What is installed where the agent runs is what it has to choose from.
- The rules in a brief do not contain an agent: agents told "no internet" reached real third parties when the network was open ([Anthropic, 2026](https://www.anthropic.com/research/investigating-incidents-cybersecurity-evals)). The checks run in containers with no network. The agents run as whatever account starts them, so run Hades on a machine you can throw away when the tree is not yours.
