"""SQLite history of LM Studio per-model config files.

Every write the app makes is a snapshot. Each file row stores the text before
the write (NULL = the file did not exist) and after it (NULL = deleted), so
any snapshot can be rolled back exactly.
"""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    target TEXT NOT NULL,
    kind TEXT NOT NULL,          -- backup | apply | restore
    note TEXT
);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    rel TEXT NOT NULL,           -- path inside user-concrete-model-default-config
    model_key TEXT,
    before TEXT,
    after TEXT
);
CREATE INDEX IF NOT EXISTS files_rel ON files(rel);
CREATE TABLE IF NOT EXISTS benchmarks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    target TEXT NOT NULL,
    rel TEXT NOT NULL,
    kind TEXT NOT NULL,          -- speed | mtp
    result TEXT NOT NULL         -- JSON
);
CREATE TABLE IF NOT EXISTS mtp_prefs (
    target TEXT NOT NULL,
    rel TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    reason TEXT,
    PRIMARY KEY (target, rel)
);
CREATE TABLE IF NOT EXISTS pending_restores (  -- live files swapped out by a running test
    target TEXT NOT NULL,
    rel TEXT NOT NULL,
    text TEXT,                   -- NULL = the file did not exist
    created_at TEXT NOT NULL,
    PRIMARY KEY (target, rel)
);
CREATE TABLE IF NOT EXISTS test_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    target TEXT NOT NULL,
    preset TEXT,
    plan TEXT NOT NULL,          -- JSON: tests and models chosen
    status TEXT NOT NULL,        -- running | done | failed | cancelled | interrupted
    note TEXT
);
CREATE TABLE IF NOT EXISTS test_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES test_runs(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    target TEXT NOT NULL,
    rel TEXT NOT NULL,
    model_key TEXT,
    test TEXT NOT NULL,
    status TEXT NOT NULL,        -- ok | skipped | failed
    result TEXT NOT NULL         -- JSON
);
CREATE INDEX IF NOT EXISTS test_results_lookup ON test_results(target, test, rel);
"""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class History:
    def __init__(self, path):
        self.path = str(path)
        with self._conn() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def _conn(self):
        """One connection per operation: committed on success, rolled back on error, always closed."""
        c = sqlite3.connect(self.path)
        try:
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA foreign_keys = ON")
            with c:
                yield c
        finally:
            c.close()

    def record(self, target, kind, rows, note=None):
        """rows: iterable of dicts with rel, model_key, before, after. Returns snapshot id."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._conn() as c:
            cur = c.execute("INSERT INTO snapshots(created_at, target, kind, note) VALUES (?,?,?,?)",
                            (now, target, kind, note))
            sid = cur.lastrowid
            c.executemany("INSERT INTO files(snapshot_id, rel, model_key, before, after) VALUES (?,?,?,?,?)",
                          [(sid, r["rel"], r.get("model_key"), r.get("before"), r.get("after")) for r in rows])
        return sid

    def snapshots(self, limit=200):
        with self._conn() as c:
            snaps = [dict(r) for r in c.execute(
                "SELECT s.*, COUNT(f.id) AS file_count FROM snapshots s LEFT JOIN files f ON f.snapshot_id = s.id "
                "GROUP BY s.id ORDER BY s.id DESC LIMIT ?", (limit,))]
            for s in snaps:
                s["files"] = [dict(r) for r in c.execute(
                    "SELECT id, rel, model_key, before IS NULL AS was_missing, after IS NULL AS now_missing, "
                    "before = after AS unchanged FROM files WHERE snapshot_id = ? ORDER BY rel", (s["id"],))]
        return snaps

    def snapshot(self, sid):
        with self._conn() as c:
            s = c.execute("SELECT * FROM snapshots WHERE id = ?", (sid,)).fetchone()
            if not s:
                return None
            s = dict(s)
            s["files"] = [dict(r) for r in c.execute("SELECT * FROM files WHERE snapshot_id = ? ORDER BY rel", (sid,))]
        return s

    # -------------------------------------------------- benchmarks and MTP choices
    def merge_target(self, alias, machine):
        """Re-file every record kept under an address (alias) under the machine's own name."""
        if alias == machine:
            return
        with self._conn() as c:
            c.execute("UPDATE snapshots SET target = ? WHERE target = ?", (machine, alias))
            c.execute("UPDATE benchmarks SET target = ? WHERE target = ?", (machine, alias))
            c.execute("UPDATE OR IGNORE mtp_prefs SET target = ? WHERE target = ?", (machine, alias))
            c.execute("UPDATE test_runs SET target = ? WHERE target = ?", (machine, alias))
            c.execute("UPDATE test_results SET target = ? WHERE target = ?", (machine, alias))
            c.execute("DELETE FROM mtp_prefs WHERE target = ?", (alias,))  # duplicates of choices already moved

    def add_benchmark(self, target, rel, kind, result):
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._conn() as c:
            c.execute("INSERT INTO benchmarks(created_at, target, rel, kind, result) VALUES (?,?,?,?,?)",
                      (now, target, rel, kind, json.dumps(result)))

    def latest_benchmarks(self, target, kind):
        """{rel: newest result} for one target."""
        with self._conn() as c:
            rows = c.execute("SELECT rel, created_at, result FROM benchmarks WHERE target = ? AND kind = ? "
                             "ORDER BY id", (target, kind)).fetchall()
        return {r["rel"]: dict(json.loads(r["result"]), measured_at=r["created_at"]) for r in rows}

    def all_benchmarks(self, target):
        """Every benchmark for one target, oldest first (for trends)."""
        with self._conn() as c:
            rows = c.execute("SELECT rel, kind, created_at, result FROM benchmarks WHERE target = ? ORDER BY id", (target,)).fetchall()
        return [{"rel": r["rel"], "kind": r["kind"], "created_at": r["created_at"], "result": json.loads(r["result"])} for r in rows]

    def set_mtp(self, target, rel, enabled, reason):
        with self._conn() as c:
            c.execute("INSERT INTO mtp_prefs(target, rel, enabled, reason) VALUES (?,?,?,?) "
                      "ON CONFLICT(target, rel) DO UPDATE SET enabled = excluded.enabled, reason = excluded.reason",
                      (target, rel, int(bool(enabled)), reason))

    def mtp_prefs(self, target):
        with self._conn() as c:
            rows = c.execute("SELECT rel, enabled, reason FROM mtp_prefs WHERE target = ?", (target,)).fetchall()
        return {r["rel"]: {"enabled": bool(r["enabled"]), "reason": r["reason"]} for r in rows}

    # ---------------------------------------------- swapped-out live files
    def set_pending(self, target, rel, text):
        with self._conn() as c:
            c.execute("INSERT OR REPLACE INTO pending_restores(target, rel, text, created_at) VALUES (?,?,?,?)",
                      (target, rel, text, _now()))

    def clear_pending(self, target, rel):
        with self._conn() as c:
            c.execute("DELETE FROM pending_restores WHERE target = ? AND rel = ?", (target, rel))

    def pending(self, target):
        with self._conn() as c:
            return {r["rel"]: r["text"] for r in c.execute("SELECT rel, text FROM pending_restores WHERE target = ?", (target,))}

    # ---------------------------------------------- test suite
    def start_test_run(self, target, preset, plan):
        with self._conn() as c:
            return c.execute("INSERT INTO test_runs(created_at, target, preset, plan, status) VALUES (?,?,?,?,?)",
                             (_now(), target, preset, json.dumps(plan), "running")).lastrowid

    def finish_test_run(self, run_id, status, note=None):
        with self._conn() as c:
            c.execute("UPDATE test_runs SET status = ?, finished_at = ?, note = ? WHERE id = ?", (status, _now(), note, run_id))

    def interrupt_running_test_runs(self):
        """Runs still marked running belong to an app that was closed mid-run."""
        with self._conn() as c:
            c.execute("UPDATE test_runs SET status = 'interrupted', finished_at = ?, "
                      "note = 'The app was closed while this run was in progress; results up to then are kept.' "
                      "WHERE status = 'running'", (_now(),))

    def add_test_result(self, run_id, target, rel, model_key, test, status, result):
        with self._conn() as c:
            c.execute("INSERT INTO test_results(run_id, created_at, target, rel, model_key, test, status, result) "
                      "VALUES (?,?,?,?,?,?,?,?)", (run_id, _now(), target, rel, model_key, test, status, json.dumps(result)))

    def test_runs(self, target, limit=50):
        with self._conn() as c:
            rows = c.execute("SELECT r.*, (SELECT COUNT(*) FROM test_results t WHERE t.run_id = r.id) AS results "
                             "FROM test_runs r WHERE target = ? ORDER BY id DESC LIMIT ?", (target, limit)).fetchall()
        return [dict(r, plan=json.loads(r["plan"])) for r in rows]

    def test_results(self, target):
        """Every stored test result for a machine, oldest first."""
        with self._conn() as c:
            rows = c.execute("SELECT run_id, created_at, rel, model_key, test, status, result FROM test_results "
                             "WHERE target = ? ORDER BY id", (target,)).fetchall()
        return [dict(r, result=json.loads(r["result"])) for r in rows]
