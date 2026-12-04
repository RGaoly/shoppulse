CREATE TABLE merchant_parameter_drafts (
    draft_id TEXT PRIMARY KEY,
    store_id TEXT NOT NULL REFERENCES stores(store_id) ON DELETE CASCADE,
    owner_id TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX merchant_draft_scope ON merchant_parameter_drafts(store_id, owner_id);
