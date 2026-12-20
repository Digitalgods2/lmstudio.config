"""SQLite history of LM Studio per-model config files.

Every write the app makes is a snapshot. Each file row stores the text before
the write (NULL = the file did not exist) and after it (NULL = deleted), so
any snapshot can be rolled back exactly.
"""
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
"""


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
