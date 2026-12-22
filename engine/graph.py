"""The store of one task: both graphs, the checks, the runs and the activity log, in one SQLite file.

The program names the edges, keys the assets, dedups intents and decides coverage; agents only submit text.
"""
import fnmatch
import json
import re
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes(id INTEGER PRIMARY KEY, kind TEXT, text TEXT, status TEXT, by TEXT, ts REAL, data TEXT);
CREATE TABLE IF NOT EXISTS edges(src INTEGER, dst INTEGER, kind TEXT);
CREATE TABLE IF NOT EXISTS ranges(file TEXT, start INTEGER, size INTEGER, off INTEGER);
CREATE INDEX IF NOT EXISTS ranges_start ON ranges(file, start);
CREATE INDEX IF NOT EXISTS ranges_off ON ranges(file, off);
CREATE TABLE IF NOT EXISTS assets(id INTEGER PRIMARY KEY, kind TEXT, key TEXT UNIQUE, name TEXT, parent INTEGER, lines INTEGER, in_scope INTEGER);
CREATE TABLE IF NOT EXISTS anchors(node INTEGER, asset INTEGER, UNIQUE(node, asset));
CREATE TABLE IF NOT EXISTS checks(finding INTEGER, name TEXT, verdict TEXT, detail TEXT, required INTEGER, ts REAL);
CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, role TEXT, intent INTEGER, slot TEXT, token TEXT, started REAL, ended REAL, code INTEGER);
CREATE TABLE IF NOT EXISTS activity(id INTEGER PRIMARY KEY, ts REAL, run TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS anchors_asset ON anchors(asset);
CREATE INDEX IF NOT EXISTS edges_src ON edges(src);
CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst);
INSERT OR IGNORE INTO meta VALUES ('version', '0');
"""
REFUTES = ("holds", "overstated", "wrong")  # a refuter's word on a finding's sentence
# The edge from a parent of each kind to the node it leads to.
EDGE = {("goal", "intent"): "spawns", ("fact", "intent"): "derived_from", ("finding", "intent"): "derived_from", ("goal", "fact"): "yields",
        ("intent", "fact"): "yields", ("intent", "finding"): "proves"}
TESTED = """(SELECT 1 FROM anchors a JOIN nodes n ON n.id = a.node WHERE a.asset = assets.id
             AND ((n.kind = 'intent' AND n.status = 'done') OR n.kind IN ('fact', 'finding')))"""


def normalize(text):
    """The dedup key of an intent: lower case, single spaces, no trailing full stop."""
    return " ".join(str(text).lower().split()).rstrip(".")


def posix(path):
    """A file path as stored in an asset key."""
    path = str(path).replace("\\", "/")
    return path[2:] if path.startswith("./") else path


def in_scope(rules, kind, path):
    """1 unless the rules exclude this path; entries are always in scope."""
    if kind == "entry" or not rules:
        return 1
    include = re.findall(r"(?mi)^\s*include:\s*(\S.*?)\s*$", rules)
    exclude = re.findall(r"(?mi)^\s*exclude:\s*(\S.*?)\s*$", rules)
    if include and not any(fnmatch.fnmatch(path, g) for g in include):
        return 0
    return 0 if any(fnmatch.fnmatch(path, g) for g in exclude) else 1


class Graph:
    """Both graphs of one task. Thread-safe: one lock around one connection; every method commits."""

    def __init__(self, path):
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    # helpers, called with the lock held
    def _q(self, sql, *args):
        return self._db.execute(sql, args)

    def _bump(self):
        self._q("UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'version'")

    def _node(self, row):
        out = json.loads(row["data"] or "{}")
        out.update({k: row[k] for k in ("id", "kind", "text", "status", "by", "ts")})
        return out

    def _get(self, id, kind=None):
        row = self._q("SELECT * FROM nodes WHERE id = ?", int(id)).fetchone()
        if row is None or (kind and row["kind"] != kind):
            raise ValueError("no %s [%s]" % (kind or "node", id))
        return row

    def _insert(self, kind, text, status, by, data=None):
        return self._q("INSERT INTO nodes(kind, text, status, by, ts, data) VALUES (?, ?, ?, ?, ?, ?)",
                       kind, str(text), status, by, time.time(), json.dumps(data or {})).lastrowid

    def _set_data(self, id, **changes):
        data = json.loads(self._get(id)["data"] or "{}")
        data.update(changes)
        self._q("UPDATE nodes SET data = ? WHERE id = ?", json.dumps(data), id)

    def _link(self, src, dst):
        kinds = (self._get(src)["kind"], self._get(dst)["kind"])
        if kinds not in EDGE:
            raise ValueError("a %s cannot lead to a %s" % kinds)
        self._q("INSERT INTO edges VALUES (?, ?, ?)", int(src), int(dst), EDGE[kinds])

    def _resolve(self, ref):
        """An asset id from an id or a name: a key, an entry's or function's name, a file's path or its last parts,
        or "path:function"."""
        ref = str(ref).strip()
        if ref.isdigit():
            if self._q("SELECT 1 FROM assets WHERE id = ?", int(ref)).fetchone():
                return int(ref)
            raise ValueError("no asset [%s]" % ref)
        tail = "/" + posix(ref)
        rows = self._q("SELECT id, key FROM assets WHERE key = ? OR name = ? OR key = ? "
                       "OR (kind = 'file' AND substr(name, -length(?)) = ?)",
                       ref, posix(ref), "function:" + ref, tail, tail).fetchall()
        exact = [r["id"] for r in rows if r["key"] == ref]
        ids = exact or [r["id"] for r in rows]
        if len(ids) == 1:
            return ids[0]
        if not ids:
            named = self._ranged(ref)
            if named:
                return self._add_asset("function", named[1], file=named[0])
            raise ValueError("unknown asset %r" % ref)
        raise ValueError("asset %r is ambiguous: %s" % (ref, ", ".join(r["key"] for r in rows)))

    def _ranged(self, ref, file=None):
        """(file, sub_<start>) of the unnamed function an address is in, or None. The address is written as a tool
        writes it (0x82540, sub_82540, FUN_00082540, fcn.00082540), or as a fault's place, which is an offset in the
        file (redis-server+0x82540). An address two programs hold names neither."""
        m = re.fullmatch(r"(?:(.+)\+)?(?:sub_|FUN_|fcn\.|0x)([0-9a-fA-F]{1,16})", str(ref).strip())
        at = int(m.group(2), 16) if m else 1 << 62
        if at >= 1 << 62:
            return None
        col, file, found = "off" if m.group(1) else "start", m.group(1) or file, []
        for (f,) in self._q("SELECT DISTINCT file FROM ranges").fetchall():
            if file and f != posix(file) and not f.endswith("/" + posix(file)):
                continue
            r = self._q("SELECT start, size, %s AS at FROM ranges WHERE file = ? AND %s <= ? ORDER BY %s DESC LIMIT 1" % (col, col, col), f, at).fetchone()
            if r and at < r["at"] + r["size"]:
                found.append((f, "sub_%x" % r["start"]))
        if len(found) > 1:
            raise ValueError("%r is in %s: name the program, as PROGRAM:sub_..." % (ref, ", ".join(f for f, _ in found)))
        return found[0] if found else None

    def add_ranges(self, file, rows):
        """The unnamed functions of one program, as (start address, size in bytes, offset in the file): what turns an
        address, or a fault's place, into a function."""
        with self._lock, self._db:
            self._db.executemany("INSERT INTO ranges VALUES (?, ?, ?, ?)", [(posix(file), int(a), int(n), int(o)) for a, n, o in rows])

    def _anchor(self, node, assets):
        for a in [self._resolve(a) for a in assets]:
            self._q("INSERT OR IGNORE INTO anchors VALUES (?, ?)", node, a)

    # writes
    def add_goal(self, text, by="person"):
        with self._lock, self._db:
            row = self._q("SELECT id FROM nodes WHERE kind = 'goal' AND status = 'open'").fetchone()
            if row:
                self._q("UPDATE nodes SET text = ?, by = ? WHERE id = ?", str(text), by, row["id"])
                return row["id"]
            return self._insert("goal", text, "open", by)

    def add_hint(self, text, by="person"):
        with self._lock, self._db:
            self._bump()
            return self._insert("hint", text, "open", by)

    def add_intent(self, text, by, assets=(), parents=(), priority=3, repeat=False):
        """Queue an intent. The same words at the same assets as one queued or running are refused, unless repeat."""
        with self._lock, self._db:
            key, aimed = normalize(text), sorted(set(self._resolve(a) for a in assets))
            for row in [] if repeat else self._q("SELECT id, text FROM nodes WHERE kind = 'intent' AND status IN ('queued', 'running')").fetchall():
                theirs = [r["asset"] for r in self._q("SELECT asset FROM anchors WHERE node = ? ORDER BY asset", row["id"])]
                if normalize(row["text"]) == key and theirs == aimed:  # the same words at the same assets
                    raise ValueError("duplicate of [%d]" % row["id"])
            goal = self._q("SELECT id FROM nodes WHERE kind = 'goal' ORDER BY status = 'open' DESC, id DESC").fetchone()
            parents = [int(p) for p in parents] or ([goal["id"]] if goal else [])  # the open goal, else the latest
            for p in parents:
                if self._get(p)["kind"] not in ("goal", "fact", "finding"):
                    raise ValueError("[%d] is not a goal, a fact or a finding" % p)
            id = self._insert("intent", text, "queued", by, {"priority": max(1, min(5, int(priority))), "tries": 0})
            for p in parents:
                self._link(p, id)
            self._anchor(id, assets)
            return id

    def cancel_intent(self, id):
        with self._lock, self._db:
            return self._q("UPDATE nodes SET status = 'cancelled' WHERE id = ? AND kind = 'intent' AND status = 'queued'",
                           int(id)).rowcount == 1

    def claim_intent(self, run):
        with self._lock, self._db:
            rows = self._q("SELECT * FROM nodes WHERE kind = 'intent' AND status = 'queued' ORDER BY id").fetchall()
            if not rows:
                return None
            row = max(rows, key=lambda r: (json.loads(r["data"]).get("priority", 3), -r["id"]))
            self._q("UPDATE nodes SET status = 'running' WHERE id = ?", row["id"])
            self._set_data(row["id"], tries=json.loads(row["data"]).get("tries", 0) + 1)
            self._q("UPDATE runs SET intent = ? WHERE id = ?", row["id"], run)
            return self._node(self._get(row["id"]))

    def finish_intent(self, id, status, result=""):
        """Settle a running intent; False when it was not running. A failure with tries < 2 is queued again."""
        if status not in ("done", "failed"):
            raise ValueError("status must be done or failed")
        with self._lock, self._db:
            row = self._get(id, "intent")
            if row["status"] != "running":
                return False
            if status == "failed" and json.loads(row["data"]).get("tries", 0) < 2:
                status = "queued"
            self._q("UPDATE nodes SET status = ? WHERE id = ?", status, row["id"])
            self._set_data(row["id"], result=str(result))
            if row["by"] == "engine":  # an open intent named no asset: it was work on what its run's facts and findings name
                self._q("INSERT OR IGNORE INTO anchors SELECT e.src, a.asset FROM edges e JOIN anchors a ON a.node = e.dst WHERE e.src = ?", row["id"])
            self._bump()
            return True

    def release_intent(self, id):
        """Put a running intent back in the queue with its try given back: the run did not happen, or the engine ended it."""
        with self._lock, self._db:
            row = self._get(id, "intent")
            if row["status"] == "running":
                self._q("UPDATE nodes SET status = 'queued' WHERE id = ?", row["id"])
                self._set_data(row["id"], tries=max(0, json.loads(row["data"] or "{}").get("tries", 1) - 1))

    def add_fact(self, text, by, intent, assets=()):
        """A fact under its intent. It does not wake the planner: the intent's end does, with its facts in place."""
        with self._lock, self._db:
            id = self._insert("fact", text, None, by)
            self._link(intent, id)
            self._anchor(id, assets)
            return id

    def add_asset(self, kind, name, file=None, lines=0):
        """An asset's id, made if its key is new. A function's file is made too when unknown."""
        with self._lock, self._db:
            return self._add_asset(kind, name, file, lines)

    def _add_asset(self, kind, name, file=None, lines=0):
        parent = None
        name = "".join(c if c.isprintable() else "?" for c in str(name))  # a name is the target's text: it stays on one line
        if kind == "entry":
            key, path = "entry:" + str(name), str(name)
        elif kind == "file":
            name = path = posix(name)
            key = "file:" + path
        elif kind == "function":
            if not file:
                raise ValueError("a function needs its file")
            tail = "/" + posix(file)
            among = [r["id"] for r in self._q("SELECT id FROM assets WHERE kind = 'file' AND (name = ? OR substr(name, -length(?)) = ?)",
                                              posix(file), tail, tail)]
            if len(among) > 1:
                raise ValueError("file %r is ambiguous: give more of its path" % file)
            parent = among[0] if among else self._add_asset("file", file)
            path = self._q("SELECT name FROM assets WHERE id = ?", parent).fetchone()["name"]
            name = (self._ranged(name, path) or (path, name))[1]  # an address inside an unnamed function is that function
            key = "function:%s:%s" % (path, name)
        else:
            raise ValueError("asset kind must be entry, file or function")
        row = self._q("SELECT id FROM assets WHERE key = ?", key).fetchone()
        if row:
            return row["id"]
        scope = in_scope(self.get_meta("rules", ""), kind, path)
        return self._q("INSERT INTO assets(kind, key, name, parent, lines, in_scope) VALUES (?, ?, ?, ?, ?, ?)",
                       kind, key, str(name), parent, int(lines or 0), scope).lastrowid

    def add_finding(self, text, by, intent, artifact, folder, hash, assets=(), further=None):
        """A finding to be checked. further names a confirmed finding this one takes further (the same fault, shown to go further)."""
        with self._lock, self._db:
            if further is not None and self._get(further, "finding")["status"] != "confirmed":
                raise ValueError("[%s] is not a confirmed finding" % further)
            id = self._insert("finding", text, "checking", by, {"artifact": artifact, "folder": folder, "hash": hash,
                                                                 **({"further": int(further)} if further is not None else {})})
            self._link(intent, id)
            self._anchor(id, assets)
            return id

    def add_check(self, finding, name, verdict, detail, required):
        if verdict not in ("passed", "failed", "error"):
            raise ValueError("verdict must be passed, failed or error")
        with self._lock, self._db:
            self._get(finding, "finding")
            return self._q("INSERT INTO checks VALUES (?, ?, ?, ?, ?, ?)", int(finding), name, verdict, detail,
                           int(bool(required)), time.time()).lastrowid

    def settle_finding(self, id, status, fault=None):
        if status not in ("confirmed", "rejected"):
            raise ValueError("status must be confirmed or rejected")
        with self._lock, self._db:
            self._q("UPDATE nodes SET status = ? WHERE id = ?", status, self._get(id, "finding")["id"])
            if fault is not None:
                self._set_data(int(id), fault=fault)
            # The intent's end wakes the planner, with its findings settled. A verdict that comes after that end wakes it too.
            if self._q("SELECT 1 FROM edges e JOIN nodes n ON n.id = e.src WHERE e.dst = ? AND n.kind = 'intent' AND n.status != 'running'", int(id)).fetchone():
                self._bump()

    def add_refute(self, finding, verdict, text, by):
        """A refuter's word on a finding's sentence. It is one more model's argument: the status the checks gave stays."""
        if verdict not in REFUTES:
            raise ValueError("verdict must be one of " + ", ".join(REFUTES))
        with self._lock, self._db:
            self._set_data(self._get(finding, "finding")["id"], refute={"verdict": verdict, "text": str(text), "by": by, "ts": time.time()})
            self._bump()

    def refute_try(self, finding, step=1):
        """Count one more refuter run started on a finding (or, with -1, give back the try of one that did not happen); the count."""
        with self._lock, self._db:
            row = self._get(finding, "finding")
            n = max(0, int(json.loads(row["data"] or "{}").get("refute_tries", 0)) + step)
            self._set_data(row["id"], refute_tries=n)
            return n

    def prove_goal(self, findings, text, by):
        """Close the open goal with the findings that prove it; False when no goal is open."""
        with self._lock, self._db:
            ids = [int(f) for f in findings]
            marks = ",".join("?" * len(ids)) or "NULL"
            if not self._q("SELECT 1 FROM nodes WHERE kind = 'finding' AND status = 'confirmed' AND id IN (%s)" % marks,
                           *ids).fetchone():
                raise ValueError("no confirmed finding among %s" % ids)
            goal = self._q("SELECT id FROM nodes WHERE kind = 'goal' AND status = 'open'").fetchone()
            if not goal:
                return False
            self._q("UPDATE nodes SET status = 'proven' WHERE id = ?", goal["id"])
            self._set_data(goal["id"], proof=str(text), findings=ids, proven_by=by)
            return True

    def set_scope(self, rules_text):
        with self._lock, self._db:
            self.set_meta("rules", rules_text or "")
            for row in self._q("SELECT id, kind, name, parent FROM assets").fetchall():
                path = row["name"]
                if row["kind"] == "function":
                    path = self._q("SELECT name FROM assets WHERE id = ?", row["parent"]).fetchone()["name"]
                self._q("UPDATE assets SET in_scope = ? WHERE id = ?", in_scope(rules_text, row["kind"], path), row["id"])

    def set_meta(self, key, value):
        with self._lock, self._db:
            self._q("INSERT OR REPLACE INTO meta VALUES (?, ?)", key, None if value is None else str(value))

    def get_meta(self, key, default=None):
        with self._lock:
            row = self._q("SELECT value FROM meta WHERE key = ?", key).fetchone()
            return default if row is None else row["value"]

    def start_run(self, id, role, slot, token, intent=None):
        with self._lock, self._db:
            self._q("INSERT INTO runs(id, role, intent, slot, token, started) VALUES (?, ?, ?, ?, ?, ?)",
                    id, role, intent, slot, token, time.time())

    def end_run(self, id, code):
        with self._lock, self._db:
            self._q("UPDATE runs SET ended = ?, code = ? WHERE id = ?", time.time(), code, id)

    def log(self, text, run=None):
        with self._lock, self._db:
            return self._q("INSERT INTO activity(ts, run, text) VALUES (?, ?, ?)", time.time(), run, str(text)).lastrowid

    # reads
    def changes(self):
        """A number that moves with every write to the record."""
        with self._lock:
            return self._db.total_changes

    def version(self):
        return int(self.get_meta("version", 0))

    def run_by_token(self, token):
        with self._lock:
            row = self._q("SELECT * FROM runs WHERE token = ? AND ended IS NULL", token).fetchone()
            return dict(row) if row else None

    def node(self, id):
        with self._lock:
            try:
                out = self._node(self._get(id))
            except ValueError:
                return None
            side = "SELECT n.id, n.kind, e.kind AS edge, n.text, n.status FROM edges e JOIN nodes n ON n.id = e.%s WHERE e.%s = ? ORDER BY n.id"
            out["parents"] = [dict(r) for r in self._q(side % ("src", "dst"), out["id"])]
            out["children"] = [dict(r) for r in self._q(side % ("dst", "src"), out["id"])]
            out["assets"] = [dict(r) for r in self._q(
                "SELECT s.id, s.kind, s.key, s.name FROM anchors a JOIN assets s ON s.id = a.asset WHERE a.node = ? ORDER BY s.id",
                out["id"])]
            out["checks"] = [dict(r) for r in self._q("SELECT * FROM checks WHERE finding = ? ORDER BY rowid", out["id"])]
            return out

    def nodes(self, kind=None, status=None):
        with self._lock:
            rows = self._q("SELECT * FROM nodes WHERE (?1 IS NULL OR kind = ?1) AND (?2 IS NULL OR status = ?2) ORDER BY id",
                           kind, status)
            return [self._node(r) for r in rows]

    def assets(self, untested=False, match=None, kind=None):
        """The assets in key order; untested=True keeps the in-scope ones not yet tested; match is a substring of the key."""
        with self._lock:
            rows = self._q("SELECT *, EXISTS %s AS tested FROM assets WHERE (?1 IS NULL OR kind = ?1) ORDER BY key" % TESTED,
                           kind).fetchall()
            found = {}
            for r in self._q("SELECT a.asset, a.node FROM anchors a JOIN nodes n ON n.id = a.node "
                             "WHERE n.kind = 'finding' ORDER BY a.node"):
                found.setdefault(r["asset"], []).append(r["node"])
            work = {r["asset"]: r["n"] for r in self._q("SELECT a.asset, COUNT(*) AS n FROM anchors a JOIN nodes n ON n.id = a.node "
                                                        "WHERE n.kind = 'intent' AND n.status = 'done' GROUP BY a.asset")}
            return [dict(r, tested=bool(r["tested"]), findings=found.get(r["id"], []), work=work.get(r["id"], 0)) for r in rows
                    if not (untested and (r["tested"] or not r["in_scope"]))
                    and (not match or match.lower() in r["key"].lower())]

    def coverage(self):
        with self._lock:
            out = {k: [0, 0] for k in ("entry", "file", "function")}
            for r in self._q("SELECT kind, EXISTS %s AS tested FROM assets WHERE in_scope = 1" % TESTED):
                out[r["kind"]][0] += r["tested"]
                out[r["kind"]][1] += 1
            # Unnamed functions count whether or not a run has recorded them yet.
            for f in self._q("SELECT id, name FROM assets WHERE kind = 'file' AND in_scope = 1 AND name IN (SELECT DISTINCT file FROM ranges)").fetchall():
                out["function"][1] += self._q("SELECT COUNT(*) FROM ranges WHERE file = ?", f["name"]).fetchone()[0]
                for a in self._q("SELECT name FROM assets WHERE kind = 'function' AND in_scope = 1 AND parent = ? AND substr(name, 1, 4) = 'sub_'", f["id"]).fetchall():
                    if re.fullmatch(r"sub_[0-9a-f]{1,15}", a["name"]) and self._q("SELECT 1 FROM ranges WHERE file = ? AND start = ?", f["name"], int(a["name"][4:], 16)).fetchone():
                        out["function"][1] -= 1
            return out

    def finished_runs(self):
        """The completed portion of spent(), for the optional token report."""
        with self._lock:
            return [(r["id"], r["ended"]) for r in self._q("SELECT id, ended FROM runs WHERE ended IS NOT NULL")]

    def spent(self, live=True):
        """Runs started and their time. A run with no end counts up to now while the engine is live. With no engine
        it was cut off, and counts up to the engine's last sign of life."""
        with self._lock:
            out = {"planner": 0, "worker": 0, "seconds": 0.0}
            now, beat = time.time(), float(self.get_meta("beat") or 0)
            for r in self._q("SELECT role, started, ended FROM runs"):
                out[r["role"]] = out.get(r["role"], 0) + 1
                until = r["ended"] or (now if live and now - beat < 30 else max(beat, r["started"]))
                out["seconds"] += until - r["started"]
            return out

    def snapshot(self):
        with self._lock:
            return {"nodes": self.nodes(),
                    "edges": [dict(r) for r in self._q("SELECT * FROM edges")],
                    "assets": self.assets(),
                    "anchors": [dict(r) for r in self._q("SELECT * FROM anchors")],
                    "checks": [dict(r) for r in self._q("SELECT * FROM checks ORDER BY rowid")],
                    "runs": [dict(r) for r in self._q("SELECT id, role, intent, slot, started, ended, code FROM runs ORDER BY started")],
                    "version": self.version()}

    def anchored(self, node):
        """The keys of the assets a node names."""
        with self._lock:
            return [r["key"] for r in self._q("SELECT a.key FROM anchors x JOIN assets a ON a.id = x.asset WHERE x.node = ? ORDER BY a.id", int(node))]

    def summary(self):
        """What a list of tasks shows of one, counted without reading the record: the goal, how many intents, facts
        and findings, the runs under way, and when the log last had a line."""
        with self._lock:
            goal = self._q("SELECT text, status FROM nodes WHERE kind = 'goal' ORDER BY status = 'open' DESC, id DESC LIMIT 1").fetchone()
            n = {(r["kind"], r["status"]): r["n"] for r in self._q("SELECT kind, status, COUNT(*) AS n FROM nodes GROUP BY kind, status")}
            count = lambda kind, status=None: sum(v for (k, s), v in n.items() if k == kind and status in (None, s))
            return {"goal": goal["text"] if goal else "", "goal_status": goal["status"] if goal else None,
                    "counts": {"intents": count("intent"), "facts": count("fact"), "findings": count("finding"), "confirmed": count("finding", "confirmed"),
                               "rejected": count("finding", "rejected"), "checking": count("finding", "checking"), "running": count("intent", "running")},
                    "runs": [dict(r) for r in self._q("SELECT id, role, intent, started FROM runs WHERE ended IS NULL ORDER BY started")],
                    "last": self._q("SELECT MAX(ts) FROM activity").fetchone()[0],
                    # files with no lines are programs (a task with no source): the list names the unit as the task's page does
                    "programs": bool(self._q("SELECT COUNT(*) > 0 AND COALESCE(MAX(lines), 0) = 0 FROM assets WHERE kind = 'file'").fetchone()[0])}

    def activity(self, after=0, limit=200):
        with self._lock:
            return [dict(r) for r in self._q("SELECT * FROM activity WHERE id > ? ORDER BY id LIMIT ?", int(after), int(limit))]
