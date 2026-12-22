"""The engine of one task: the loop (with a planner, or workers alone), planner wake-ups, worker runs, time limits, budgets, the workers' schedule, pause and
continuous mode.

One thread per task runs the loop. Each run of an agent is a child process in its own process group, given its
brief on standard input (or as {brief_file}), with HX_URL, HX_RUN, HX and HADES_SHARED in its environment. HADES_SHARED
(also {shared} in a recipe's command) is tasks/<id>/shared, one folder every run of the task may read and write: notes/
and db/. Nothing in the record or the checks reads it.
"""
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import briefs, schedule
from .graph import Graph

SETTLE = 2.0                 # seconds after the last change of a burst before the planner wakes
POLL = 0.5                   # seconds between turns of the loop
IDLE_MIN, IDLE_MAX = 60.0, 3600.0   # continuous: the wait before an idle wake-up, doubling
FAIL_MIN, FAIL_MAX = 10.0, 3600.0   # the wait after a run that failed to happen, doubling, per role
QUICK = 60.0                 # a run over in less than this, having written nothing, failed to happen
GRACE = 5.0                  # seconds between SIGTERM and SIGKILL
TAIL = 600                   # characters of a run's output kept as an intent's result
HX_PY = Path(__file__).resolve().with_name("hx.py")
DEFAULTS = {"loop": "planner", "workers": 3, "planner_min": 15, "worker_min": 30, "spend": 0, "hours": 0, "continuous": False, "refute": False}


OPEN = "Open: this task has no planner, and the run that takes this intent picks what to look at."
UNBOUNDED = "a loop of workers alone has nobody to say it is done: set spend or hours, or turn continuous on"


def unbounded(settings):
    """Would a loop of workers alone start runs for ever, without the person having asked for that?"""
    return (settings.get("loop") == "workers" and not settings.get("continuous")
            and not float(settings.get("spend") or 0) > 0 and not float(settings.get("hours") or 0) > 0)


def utc(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(ts))


def hx_command():
    """The full command that runs hx.py, as a shell would take it."""
    args = [sys.executable, str(HX_PY)]
    return subprocess.list2cmdline(args) if os.name == "nt" else " ".join(shlex.quote(a) for a in args)


def signal_group(proc, hard):
    """End a run's process group (on Windows its process tree)."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30)
        except (OSError, subprocess.SubprocessError):
            pass
        if proc.poll() is None:
            proc.kill()
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL if hard else signal.SIGTERM)
    except OSError:
        pass


def requeue(graph, id):
    """Put a running intent back in the queue, its try given back: the run was ended by the engine, not by itself."""
    graph.release_intent(id)


class Run:
    def __init__(self, id, role, slot, intent, proc, out, limit, sig, intents, finding=None):
        self.id, self.role, self.slot, self.intent, self.proc, self.out, self.finding = id, role, slot, intent, proc, out, finding
        self.started, self.limit, self.sig, self.intents, self.killed = time.time(), limit, sig, intents, None


class Engine(threading.Thread):
    def __init__(self, task_dir, url, command, refuter=None):
        super().__init__(daemon=True, name="engine " + Path(task_dir).name)
        self.dir = Path(task_dir).resolve()
        self.url, self.command, self.hx = url, list(command), hx_command()
        self.refuter = list(refuter or command)  # the command of a refuter run: another recipe's, when the task names one
        self.graph = Graph(self.dir / "graph.db")
        self.state = "running"
        self.runs = {}
        self._halt = threading.Event()
        self._settings = dict(DEFAULTS)
        self._numbers = {"p": 0, "w": 0, "r": 0}
        self._wait = {"planner": [0.0, 0.0], "worker": [0.0, 0.0], "refuter": [0.0, 0.0]}  # role -> [current wait, until]
        self._idle = [0.0, 0.0]
        self._paused, self.started = False, time.time()

    # the task
    def task(self):
        try:
            task = json.loads((self.dir / "task.json").read_text(encoding="utf-8"))
            self._settings = dict(DEFAULTS, **(task.get("settings") or {}))
        except (OSError, ValueError):
            task = {}
        task["settings"], task["dir"] = self._settings, str(self.dir)
        return task

    def slots(self):
        """Workers at a time: what the schedule gives now, else the setting; 1 at most when the runs and the checks
        share one target and one flag (a worker trying its exploit there could pass another finding's check)."""
        n = self.wanted()[0]
        return 1 if n > 1 and self._shared() else n

    def wanted(self):
        """(workers the settings ask for now, why): the schedule rule that holds, else the workers setting."""
        n, rule = schedule.workers(self._settings)
        return n, "the schedule, %s" % schedule.words(rule) if rule else "the workers setting"

    def _shared(self):
        """Do the runs and the checks share one target: one on this machine or another, with no lab copy for the runs?"""
        try:
            spec = json.loads((self.dir / "target.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return (spec.get("image") == "none" or bool(spec.get("remote"))) and not spec.get("lab")

    def texts(self):
        try:
            from . import target
            return target.target_text(self.dir), target.artifact_text(self.dir)
        except Exception as e:  # noqa: BLE001 - a target that cannot be read is said in the brief
            return "(the target could not be read: %s)" % e, ""

    def spent(self):
        s = self.graph.spent()
        return s.get("planner", 0) + s.get("worker", 0) + s.get("refuter", 0)

    def to_refute(self):
        """Confirmed findings that wait for a refuter: the setting is on, none has spoken, none is at it, and at most two tried."""
        if not self._settings.get("refute"):
            return []
        at = {r.finding for r in self.runs.values() if r.role == "refuter"}
        return [f for f in self.graph.nodes("finding", "confirmed")
                if not f.get("refute") and f["id"] not in at and int(f.get("refute_tries", 0)) < 2]

    def hours_end(self):
        hours = float(self._settings.get("hours") or 0)
        return self.started + hours * 3600 if hours > 0 else None

    def left(self):
        s, used = self._settings, self.spent()
        spend = int(s.get("spend") or 0)
        out = ["This task may start %d more runs (limit %d, %d started)." % (max(0, spend - used), spend, used)
               if spend > 0 else "This task has no limit on runs (%d started)." % used]
        end = self.hours_end()
        out.append("Its hours end at %s." % utc(end) if end else "It has no limit in hours.")
        if s.get("loop") == "workers":
            return " ".join(out + ["It has no planner: it runs until %s." % ("the person stops it" if unbounded(dict(s, continuous=False)) else "its runs or hours are spent")])
        out.append("It is continuous: neither a proven goal nor a planner run that dispatches nothing ends it."
                   if s.get("continuous") else "It is not continuous.")
        return " ".join(out)

    def signature(self):
        """What an agent's write changes: the version, the statuses of intents, goals and findings, the todo, assets."""
        g = self.graph
        return (g.version(), [(n["id"], n["status"]) for n in g.nodes() if n["kind"] in ("intent", "goal", "finding")],
                g.get_meta("todo"), len(g.assets()))

    def stop(self):
        self._halt.set()
        if self.is_alive() and threading.current_thread() is not self:
            self.join(GRACE + 30)

    # the loop
    def run(self):
        g = self.graph
        self.started = time.time()
        try:
            g.set_meta("started", self.started)  # the hours limit counts from this start
            self.recover()
            self.task()
            g.log("engine started: %d workers at most%s, recipe %s" % (self.slots(), " (the runs and the checks share one target)" if self.slots() < self.wanted()[0] else "", self.command[:1]))
            self._seen, self._changed, self._planned, self._beat = g.version(), 0.0, -1, 0.0
            self._slots = self.slots()
            while not self._halt.is_set() and not self.state.startswith("ended"):
                self.turn()
                self._halt.wait(POLL)
        except Exception as e:  # noqa: BLE001 - the loop's own failure is logged and ends the task
            self.state = "ended: engine error: %s" % e
            g.set_meta("ended", self.state)
            g.log(self.state)
        finally:
            self.end_all()
            if not self.state.startswith("ended"):
                self.state = "ended: stopped"
                g.set_meta("ended", self.state)
                g.log("engine stopped")

    def recover(self):
        """After a crash: runs never ended are ended, intents left running are queued, findings left checking rejected."""
        g = self.graph
        for r in g.snapshot()["runs"]:
            m = re.match(r"([pwr])(\d+)$", r["id"])
            if m:
                self._numbers[m.group(1)] = max(self._numbers[m.group(1)], int(m.group(2)))
            if r["ended"] is None:
                g.end_run(r["id"], -1)
                g.log("recovered: run %s had not ended; ended now" % r["id"], run=r["id"])
        for i in g.nodes("intent", "running"):
            requeue(g, i["id"])
            g.log("recovered: intent [%d] was left running; queued again" % i["id"])
        for f in g.nodes("finding", "checking"):
            g.add_check(f["id"], "engine", "error", "the run ended before the checks finished", True)
            g.settle_finding(f["id"], "rejected")
            g.log("recovered: finding [%d] was left checking; rejected" % f["id"])

    def turn(self):
        g, now = self.graph, time.time()
        if now - self._beat > 5:  # a cut-off run's time is counted up to here
            self._beat = now
            g.set_meta("beat", now)
        task = self.task()
        s = self._settings
        for run in list(self.runs.values()):
            if run.proc.poll() is not None:
                self.finish(run)
            elif run.killed and now > run.killed + GRACE:
                signal_group(run.proc, True)
            elif run.limit and now > run.limit and not run.killed and not any(f["by"] == run.id for f in g.nodes("finding", "checking")):
                # (a run whose finding is being checked is left until the checks answer: they have a time limit of their own)
                run.killed = now
                g.log("%s passed its time limit; ending its process group" % run.id, run=run.id)
                signal_group(run.proc, False)
        if self.state.startswith("ended"):
            return
        v = g.version()
        if v != self._seen:
            self._seen, self._changed = v, now
        goals = g.nodes("goal")
        end = self.hours_end()
        if end and now >= end:
            return self.end("the hours limit of %s is spent" % s["hours"])
        if s.get("prove") and not s.get("continuous") and goals and all(x["status"] == "proven" for x in goals):
            return self.end("the goal is proven")
        spend = int(s.get("spend") or 0)
        if spend > 0 and self.spent() >= spend:
            if not self.runs:
                self.end("the spend limit of %d runs is spent" % spend)
            return
        paused = g.get_meta("paused") in ("1", "true", "True")
        if paused != self._paused:
            g.log("paused: no new run starts" if paused else "resumed")
        self._paused, self.state = paused, "paused" if paused else "running"
        if paused:
            return
        slots = self.slots()
        if slots != self._slots:  # a schedule rule began or ended, or the person changed the setting
            over = sum(1 for r in self.runs.values() if r.role == "worker") - slots
            g.log("workers at a time: %d, was %d (%s)%s" % (slots, self._slots, self.wanted()[1],
                  "; %d running over that are left to finish" % over if over > 0 else "; no run starts" if not slots else ""))
            self._slots = slots
        if not slots:
            return
        busy = {r.slot for r in self.runs.values()}
        workers = sum(1 for r in self.runs.values() if r.role in ("worker", "refuter"))  # a refuter run takes a worker's place
        waiting = self.to_refute() if now >= self._wait["refuter"][1] else []
        for k in range(1, slots + 1):
            if workers >= slots or (spend and self.spent() >= spend):
                break
            if "w%d" % k in busy:
                continue
            if waiting:  # a confirmed finding is argued against before more work is built on it
                self._numbers["r"] += 1
                self.launch(task, "refuter", "r%d" % self._numbers["r"], "w%d" % k, None, waiting.pop(0))
                workers += 1
                continue
            if now < self._wait["worker"][1]:
                break
            if not g.nodes("intent", "queued"):
                if s.get("loop") != "workers" or unbounded(s):
                    break
                g.add_intent(OPEN, "engine", repeat=True)
            rid = "w%d" % (self._numbers["w"] + 1)
            intent = g.claim_intent(rid)
            if not intent:
                break
            self._numbers["w"] += 1
            self.launch(task, "worker", rid, "w%d" % k, intent)
            workers += 1
        if s.get("loop") == "workers":  # no planner is woken; a limit taken away under way ends the task once it is idle
            if unbounded(s) and not self.runs and not g.nodes("intent", "queued") and not self.to_refute():
                self.end(UNBOUNDED)
            return
        if any(r.role == "planner" for r in self.runs.values()) or now < self._wait["planner"][1]:
            return
        if spend and self.spent() >= spend:
            return
        changed = self._seen > self._planned
        idle = not g.nodes("intent", "queued") and not self.runs
        if not (changed or idle) or now - self._changed < SETTLE or (not changed and now < self._idle[1]):
            return
        self._numbers["p"] += 1
        self._planned = self._seen
        self.launch(task, "planner", "p%d" % self._numbers["p"], "planner", None)

    def folder(self, slot):
        path = self.dir / "work" / slot
        if not path.exists():
            src = self.dir / "src"
            if src.is_dir():
                shutil.copytree(str(src), str(path), symlinks=True)
            else:
                path.mkdir(parents=True)
        return path

    def launch(self, task, role, rid, slot, intent, finding=None):
        g, now = self.graph, time.time()
        folder = self.folder(slot)
        minutes = float(self._settings.get("planner_min" if role == "planner" else "worker_min") or 0)
        ends = [t for t in (now + minutes * 60 if minutes > 0 else None, self.hours_end()) if t]
        limit = min(ends) if ends else None
        deadline = ("%s. The run is stopped then; date -u +'%%Y-%%m-%%d %%H:%%M:%%S UTC' prints the time now in "
                    "this form." % utc(limit)) if limit else "None: this run has no time limit."
        shared = self.dir / "shared"
        for d in ("notes", "db"):  # a task made before the shared folder existed gets it here
            (shared / d).mkdir(parents=True, exist_ok=True)
        token = secrets.token_hex(16)
        sig, intents = self.signature(), len(g.nodes("intent"))
        g.start_run(rid, role, slot, token, intent["id"] if intent else None)
        if finding:
            g.set_meta("refuting:" + rid, finding["id"])
            g.refute_try(finding["id"])
        target_text, task["artifact"] = self.texts()
        task["settings"] = dict(task["settings"], workers=self.slots())  # what the brief says is what runs
        if role == "planner":
            log = g.activity(after=getattr(self, "_told", 0), limit=100000)
            since = [x["text"] for x in log if not re.match(r"p\d+ ", x["text"])] if self._numbers["p"] > 1 else []
            self._told = log[-1]["id"] if log else getattr(self, "_told", 0)
            brief = briefs.planner(task, target_text, g, self.left(), deadline, self.hx, str(folder), since, utc(now), str(shared))
        elif role == "refuter":
            brief = briefs.refuter(task, target_text, g, finding, self.left(), deadline, self.hx, str(folder), str(shared))
        else:
            brief = briefs.worker(task, target_text, g, intent, self.left(), deadline, self.hx, str(folder), str(shared))
        runs = self.dir / "runs"
        runs.mkdir(exist_ok=True)
        brief_file = runs / (rid + ".brief")
        brief_file.write_text(brief, encoding="utf-8")
        command = self.refuter if role == "refuter" else self.command
        cmd = [str(a).replace("{brief_file}", str(brief_file)) for a in command]
        by_file = cmd != [str(a) for a in command]
        cmd = [a.replace("{shared}", str(shared)) for a in cmd]
        env = dict(os.environ, HX_URL=self.url, HX_RUN=token, HX=self.hx, HADES_SHARED=str(shared))
        kw = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True})
        out = open(str(runs / (rid + ".log")), "ab")
        stdin = subprocess.DEVNULL if by_file else open(str(brief_file), "rb")
        try:
            proc = subprocess.Popen(cmd, cwd=str(folder), stdin=stdin, stdout=out, stderr=subprocess.STDOUT, env=env, **kw)
        except OSError as e:
            out.write(("the run could not start: %s\n" % e).encode())
            out.close()
            g.end_run(rid, -1)
            g.log("%s could not start: %s" % (rid, e), run=rid)
            if intent:
                requeue(g, intent["id"])
            return self.failed(role)
        finally:
            if stdin is not subprocess.DEVNULL:
                stdin.close()
        self.runs[rid] = Run(rid, role, slot, intent, proc, out, limit, sig, intents, finding["id"] if finding else None)
        g.log("%s started in %s%s%s" % (rid, slot, " on intent [%d]" % intent["id"] if intent else " to refute finding [%d]" % finding["id"] if finding else " at version %d" % self._seen,
                                         ", stopped at " + utc(limit) if limit else ""), run=rid)

    def failed(self, role):
        w = self._wait[role]
        w[0] = FAIL_MIN if not w[0] else min(2 * w[0], FAIL_MAX)
        w[1] = time.time() + w[0]
        self.graph.log("the %s run failed to happen; the next %s run waits %ds" % (role, role, w[0]))

    def tail(self, run):
        try:
            with open(str(self.dir / "runs" / (run.id + ".log")), "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 4 * TAIL))
                return f.read().decode("utf-8", "replace")[-TAIL:]
        except OSError:
            return ""

    def finish(self, run):
        g, now = self.graph, time.time()
        del self.runs[run.id]
        code = run.proc.returncode
        signal_group(run.proc, True)  # whatever the run left behind in its group
        run.out.close()
        g.end_run(run.id, code)
        wrote = self.signature() != run.sig or bool(g.get_meta("spoke:" + run.id))  # a run that called hx at all happened
        if run.role == "planner":  # what it was last shown, when it read the state again after its brief was written
            self._planned = max(self._planned, int(g.get_meta("planner_saw") or 0))
        failed = code != 0 or (now - run.started < QUICK and not wrote)
        g.log("%s ended with exit %s after %ds%s" % (run.id, code, now - run.started,
                                                     "" if wrote else ", having written nothing"), run=run.id)
        if run.role == "worker":
            node = g.node(run.intent["id"])
            if node and node["status"] == "running" and now - run.started < QUICK and not wrote:
                g.release_intent(node["id"])  # a run that did not happen (a usage limit, a lost login) costs the intent no try
                g.log("intent [%d] is queued again: %s did not happen" % (node["id"], run.id), run=run.id)
            elif node and node["status"] == "running":
                status = "failed" if failed else "done"
                g.finish_intent(node["id"], status, self.tail(run))
                g.log("intent [%d] finished %s by the engine: %s did not call hx done; now %s"
                      % (node["id"], status, run.id, g.node(node["id"])["status"]), run=run.id)
        elif run.role == "refuter":
            if now - run.started < QUICK and not wrote:
                g.refute_try(run.finding, -1)  # a run that did not happen costs the finding no try
            elif not (g.node(run.finding) or {}).get("refute"):
                g.log("%s ended without hx refute: finding [%d] has no refuter's word from it" % (run.id, run.finding), run=run.id)
        elif not failed and self._settings.get("loop") != "workers":  # (a planner left over from a changed loop ends nothing)
            dispatched = len(g.nodes("intent")) - run.intents
            if dispatched:
                self._idle = [0.0, 0.0]
            elif g.version() > self._planned:
                pass  # an intent ended, or a hint came, after this planner last read the state: the next planner run is shown it
            elif not g.nodes("intent", "queued") and not self.runs and not self.to_refute():
                if not self._settings.get("continuous"):
                    proven = all(x["status"] == "proven" for x in g.nodes("goal"))
                    return self.end("the goal is proven" if proven else "the planner found no new direction")
                i = self._idle
                i[0] = IDLE_MIN if not i[0] else min(2 * i[0], IDLE_MAX)
                i[1] = now + i[0]
                g.log("%s dispatched nothing and nothing is running; the next idle wake-up waits %ds" % (run.id, i[0]),
                      run=run.id)
        if failed:
            self.failed(run.role)
        else:
            self._wait[run.role] = [0.0, 0.0]

    def end(self, why):
        self.state = "ended: " + why
        self.graph.set_meta("ended", self.state)  # kept, so the page says how it ended after the server restarts
        self.graph.log(self.state)
        self._halt.set()

    def end_all(self):
        """End every run under way: SIGTERM to each group, then SIGKILL after the grace; their intents are queued again."""
        for run in self.runs.values():
            signal_group(run.proc, False)
        limit = time.time() + GRACE
        for run in self.runs.values():
            try:
                run.proc.wait(max(0.1, limit - time.time()))
            except subprocess.TimeoutExpired:
                signal_group(run.proc, True)
                run.proc.wait()
            signal_group(run.proc, True)
            run.out.close()
            self.graph.end_run(run.id, run.proc.returncode)
            self.graph.log("%s ended by the engine with exit %s" % (run.id, run.proc.returncode), run=run.id)
            if run.intent:
                requeue(self.graph, run.intent["id"])
            if run.finding:
                self.graph.refute_try(run.finding, -1)
        self.runs.clear()
