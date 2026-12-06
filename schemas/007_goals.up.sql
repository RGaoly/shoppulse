CREATE TABLE merchant_goals (
    version_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL,
    store_id TEXT NOT NULL REFERENCES stores(store_id) ON DELETE CASCADE,
    owner_id TEXT NOT NULL,
    session_id TEXT,
    snapshot_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'confirmed', 'revoked')),
    payload TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    UNIQUE (goal_id, version)
);
CREATE INDEX merchant_goal_store ON merchant_goals(store_id, goal_id, version);
