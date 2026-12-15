<h1><picture><source media="(prefers-color-scheme: dark)" srcset="docs/brand/hades-orbit-lockup-white.svg"><img src="docs/brand/hades-orbit-lockup-black.svg" height="56" alt="Hades"></picture></h1>

Hades runs an agent (Claude Code, Codex, any command) round after round against a target, looking for vulnerabilities. A result counts only after a program has replayed it: the input, against the target built with sanitizers, in a container, three runs of three. You start it and read the page; an assistant reads the same facts as text and steers it for you.

## Why

A loop that keeps an agent working is easy to build, and everyone has one. What it produces is the problem: far more claims than anyone can check.

- **DeepMind's Aletheia** ran on 700 open problems and flagged 212 answers as possibly correct. A team of mathematicians graded 200 of them over about three weeks: 137 were fundamentally flawed, and 13 were meaningfully correct ([2602.10177](https://arxiv.org/abs/2602.10177)).
- **DeepMind's AlphaProof Nexus** used the same kind of simple loop with a proof checker behind it. A result that reached a person had already been verified, so the person only had to confirm that the statement was the right one. The paper's conclusion: "Formal verification can serve as a filter for determining which proofs merit human review" ([2605.22763](https://arxiv.org/abs/2605.22763)).

The loop was the same in both. The verifier is what turned weeks of grading into a short list to sign off.

Hades is that pairing for any question you can write a test for: a simple loop, and checks on top of it. The check is the backboard. The model takes the shot, and the check sends back an answer it did not write itself, which goes into the next round's brief. It has the shape of a reinforcement-learning loop, but nothing is trained: the model stays as it is, and the place it works gets better. The round decides where to look and how. Hades only keeps the record and decides what counts.

## Run locally

You need Python 3, Docker (the target is built and every input replayed in a container; a target can say to do without one when Hades itself runs in a throwaway VM, and can name another VM as the place the target runs), and an agent to run: [Claude Code](https://docs.anthropic.com/en/docs/claude-code), Codex or another command-line agent.

```sh
git clone https://github.com/0xp5k/hades
cd hades
```

| Platform | Start Hades |
| --- | --- |
| Windows | `py -3 scripts\hades.py` |
| Linux or macOS | `python3 scripts/hades.py` |

1. Answer yes when it asks to allow the Start button. The page then opens.
2. Press **Copy for Claude** and paste it to your assistant (Claude Code, Codex, any agent with a shell), with the source tree you want attacked. It sets up the target: how it is built, and the entries through which untrusted input reaches it.
3. Press **Start loop**, then read the page. Nothing waits for you: each round goes where it thinks the most is to be found, and every result has to pass the project's checks before it counts.
4. To steer it or have it explained, ask your assistant. It reads `http://127.0.0.1:8765/api/status` and acts through the API.

## What you get

- **A page that only shows.** Findings (every claim and lead in one table, with each check's verdict), Terminal (the loop and the agent's output as it happens), Discussion (notes between you, your assistant and other agents), Miscellaneous (the write-ups).
- **Checks that come with the target.** `reproduces`: the input faults the target in its own code, three runs of three, in a container with no network. `distinct`: no other claim already holds the same fault. Nothing is confirmed on a model's word alone. Two extra checks then run on what is confirmed: `executes` (the input reaches code execution on the build as it ships) and, when the target has an upstream and the machine has internet, `not reported` (a fresh round searched upstream and could cite no earlier report).
- **A reproduced fault, or code execution.** The `executes` check runs an exploit input against the target built as it ships. It passes only if the target starts a program the check planted, so results that reach code execution are told apart from those that only fault, and come first. It also says what the exploit had against it: how that program was built and whether addresses were randomized. Fixing and reporting upstream are yours: Hades hands you the evidence.
- **A sweep of the target.** Every source file of the target's own code is queued as a lead, a round each; what a round finds evidence for goes ahead of the rest.
- **Write-ups.** Ask your assistant how something works and it saves the explanation as a Markdown file you can read on the page and share.
- **Extra checks.** A further check that is not required: it runs only on what is already confirmed and shows which claims also pass it. `executes` is one.
- **One coordinator, with subagents.** Each round is a coordinator: it sees the whole record, hands work to subagents (fresh agents, each on one task it wrote, four at a time unless you say otherwise), reads what they reply, and alone writes what is recorded. One cap covers every model round a launch may use, subagents included. The older way, up to four loops side by side that each work alone, is one setting away (`"subagents": 0`), so the two can be compared on the same target.
- **A loop that keeps going.** Set it to run continuously and it works round after round until you stop it or its spend limit is reached. Each round starts from the record and the notes the last one left, and a round that cannot start is tried again later.
- **A brief of facts.** A round is told what it cannot find out for itself: the target and the ways in, what a result has to pass, what is left to spend, when it ends, where it works. The goal, the rules and the direction are yours. How to work is the model's, so the same brief serves any model; a test keeps advice out of it.
- **Any agent.** Claude Code, Codex and OhMyPi have each run rounds; a recipe is one command in `launchers.json`.

It runs the same way on Windows, macOS and Linux. Your project records stay on your machine; the agents work in `~/.hades/work` (or the folder `HADES_WORK` names), outside the checkout.

[Guide](docs/guide.md) · [For the assistant](AGENTS.md)
