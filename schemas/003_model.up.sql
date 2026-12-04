CREATE TABLE merchant_model_revisions (
    revision INTEGER PRIMARY KEY,
    record_id TEXT NOT NULL UNIQUE,
    store_id TEXT NOT NULL REFERENCES stores(store_id) ON DELETE CASCADE,
    parameter_key TEXT NOT NULL,
    payload TEXT NOT NULL,
    session_id TEXT REFERENCES agent_sessions(session_id) ON DELETE SET NULL,
    snapshot_id TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX merchant_model_store_revision ON merchant_model_revisions(store_id, revision);

CREATE TABLE agent_turn_evidence (
    turn_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES agent_sessions(session_id) ON DELETE CASCADE,
    snapshot_id TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
