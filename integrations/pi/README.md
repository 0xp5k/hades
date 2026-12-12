# Hades in Pi, oh-my-pi and Pi Desktop

`hades.ts` is an extension for the [Pi](https://pi.dev) and [oh-my-pi](https://github.com/can1357/oh-my-pi) (OMP) coding agents. Loaded into a chat session, it gives the assistant there the Hades server as tools, so you can watch and steer a project from the chat. [Pi Desktop](https://github.com/FaqFirebase/pi-desktop) runs either engine, so the same file makes it a desktop window onto Hades.

It is a prototype. The record stays in the Hades server, and a result still counts only after the project's checks have replayed it.

## What it adds

| | |
|---|---|
| `hades_status` | The plain-text digest of a project, or the list of projects |
| `hades_get` | Any other read: `/api/research`, `/api/surface`, `/api/report`, `/api/events` |
| `hades_post` | Any change: queue leads, set a direction, hold the loop, start or stop it |
| `/hades <project>` | The digest, shown in the chat without a model turn |
| Status bar | `Hades: running on md4c · 2 confirmed`, refreshed every 15 seconds |

Starting a loop (`/api/launch`) spends model usage, so the extension asks you in a dialog before it sends that call. The tools reach `/api/` paths on the Hades server and nothing else.

## Use it

Start Hades (`python3 scripts/hades.py`), then load the extension in one of these ways:

```sh
pi  -e /full/path/to/hades/integrations/pi/hades.ts      # one session
omp -e /full/path/to/hades/integrations/pi/hades.ts

cp integrations/pi/hades.ts ~/.pi/agent/extensions/       # every Pi session
cp integrations/pi/hades.ts ~/.omp/agent/extensions/      # every OMP session
```

Pi Desktop starts the engine you chose in its settings, and that engine loads the extensions in its own folder, so the copy is all it needs. In Pi Desktop the status line shows in the status bar, the launch question shows as a dialog, and the Browser view (right-edge rail) can show the Hades page at `http://127.0.0.1:8765` beside the chat.

`HADES_URL` names the server if it is not at `http://127.0.0.1:8765`. `HADES_PROJECT` names the project to assume when a call names none.

## What was tested

- Under Pi 1.10.0 and OMP 19.5.1 in RPC mode (the mode Pi Desktop uses): the extension loads, `/hades` is listed and shows the digest, and the status line is sent.
- `node integrations/pi/check.mjs <project>` runs every tool against a live server with a stand-in for the engine (it queues one lead, so use a scratch project).

Not tested: a model calling the tools in a real turn, and the extension inside the Pi Desktop window itself.
