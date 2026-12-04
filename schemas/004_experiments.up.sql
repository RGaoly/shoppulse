CREATE TABLE merchant_strategies (
    strategy_id TEXT PRIMARY KEY,
    store_id TEXT NOT NULL REFERENCES stores(store_id) ON DELETE CASCADE,
    snapshot_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX merchant_strategy_store ON merchant_strategies(store_id);
CREATE TABLE merchant_experiments (
    experiment_id TEXT PRIMARY KEY,
    strategy_id TEXT NOT NULL UNIQUE REFERENCES merchant_strategies(strategy_id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK(status IN ('confirmed', 'running', 'completed', 'stopped')),
    payload TEXT NOT NULL,
    actuals TEXT,
    recorded_at TEXT NOT NULL
);
