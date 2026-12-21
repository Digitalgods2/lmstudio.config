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
