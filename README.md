<picture><source media="(prefers-color-scheme: dark)" srcset="logo-dark.png"><img src="logo.png" width="72" alt="Hades logo"></picture>

# Hades

Hades runs an agent (Claude Code, Codex, any command) round after round against a target, looking for vulnerabilities. A result counts only after a program has replayed it: the input, against the target built with sanitizers, in a container, three runs of three. You start it and read the page; an assistant reads the same facts as text and steers it for you.

## Why

A loop that keeps an agent hunting for bugs is easy to build, and everyone has one. What it produces is the problem: far more claims than anyone can check, and the checking lands on maintainers.

- **curl** closed its bug bounty in January 2026 after the share of submissions that were real vulnerabilities fell below 5 percent.
- **GitHub's pilot** on six projects started from 9,791 raw findings. After triage and a researcher checking each by hand, 99 reports went out, each with a proof of concept and a suggested fix, and 55 were fixed within weeks ([GitHub](https://github.blog/open-source/maintainers/maintainers-dont-need-more-ai-bug-reports-they-need-fixes/)).
- **Anthropic's reference harness** found that an adversarial reviewer roughly halved the findings that could not be exploited, and that requiring a working proof of concept brought them near zero ([Anthropic](https://claude.com/blog/using-llms-to-secure-source-code)).

The loop is the same everywhere. What separates a finding someone acts on from one they close is whether a program replayed it, and how far it was shown to go.

Hades is that pairing: a simple loop, and checks on top of it. The check is the backboard. The model takes the shot, and the check sends back an answer it did not write itself, which goes into the next round's brief. Nothing is trained: the model stays as it is, and the place it works gets better. The round decides where to look and how. Hades only keeps the record and decides what counts.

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
- **Side-by-side rounds and a spend limit.** Up to four loops at once, each on its own lead. Add or stop one while the others keep running, under one cap on the total model rounds a launch may use.
- **Any agent.** Claude Code, Codex and OhMyPi have each run rounds; a recipe is one command in `launchers.json`.

It runs the same way on Windows, macOS and Linux. Your project records stay on your machine; the agents work in `~/.hades/work` (or the folder `HADES_WORK` names), outside the checkout.

[Guide](docs/guide.md) · [For the assistant](AGENTS.md)
