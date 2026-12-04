-- ShopPulse MVP 1.0 SQLite Schema (PRD v1.6 Freeze)
-- Monetary values are strictly stored in integer fen (1 CNY = 100 fen).

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS stores (
    store_id TEXT PRIMARY KEY,
    store_name TEXT NOT NULL,
    data_mode TEXT NOT NULL CHECK (data_mode IN ('sandbox', 'estimate', 'merchant')),
    snapshot_id TEXT NOT NULL,
    active_channels_json TEXT NOT NULL, -- JSON array e.g. ["offline","meituan","taobao_flash","douyin"]
    monthly_fixed_cost_fen INTEGER,     -- nullable; never defaulted to 0 when missing
    operating_days_per_month INTEGER NOT NULL DEFAULT 30 CHECK (operating_days_per_month IN (26, 30, 31)),
    planned_daily_ad_spend_fen INTEGER NOT NULL DEFAULT 0,
    baseline_break_even_orders INTEGER, -- nullable; 14-day healthy baseline or configured baseline
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sku_master (
    store_id TEXT NOT NULL,
    sku_id TEXT NOT NULL,
    sku_name TEXT NOT NULL,
    retail_price_fen INTEGER NOT NULL CHECK (retail_price_fen >= 0),
    current_bom_cost_fen INTEGER NOT NULL CHECK (current_bom_cost_fen >= 0),
    current_packaging_cost_fen INTEGER NOT NULL CHECK (current_packaging_cost_fen >= 0),
    merch_role TEXT NOT NULL DEFAULT 'core' CHECK (merch_role IN ('traffic', 'core', 'profit', 'hero')),
    availability_status TEXT NOT NULL DEFAULT 'unknown' CHECK (availability_status IN ('available', 'unavailable', 'unknown')),
    PRIMARY KEY (store_id, sku_id),
    FOREIGN KEY (store_id) REFERENCES stores(store_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS channel_sku_mapping (
    store_id TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('offline', 'meituan', 'taobao_flash', 'douyin')),
    external_sku_id TEXT NOT NULL,
    internal_sku_id TEXT NOT NULL,
    cups_per_unit INTEGER NOT NULL DEFAULT 1 CHECK (cups_per_unit >= 1),
    PRIMARY KEY (store_id, channel, external_sku_id),
    FOREIGN KEY (store_id, internal_sku_id) REFERENCES sku_master(store_id, sku_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS orders_fact (
    order_uid TEXT PRIMARY KEY,
    store_id TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('offline', 'meituan', 'taobao_flash', 'douyin')),
    external_order_id TEXT NOT NULL,
    biz_date TEXT NOT NULL, -- YYYY-MM-DD
    order_status TEXT NOT NULL CHECK (order_status IN ('completed', 'refunded', 'unredeemed_voucher')),
    voucher_sold_date TEXT,
    voucher_redeemed_date TEXT,
    consumer_paid_fen INTEGER NOT NULL DEFAULT 0,
    merchant_received_platform_subsidy_fen INTEGER NOT NULL DEFAULT 0,
    merchant_discount_fen INTEGER NOT NULL DEFAULT 0,
    refund_fen INTEGER NOT NULL DEFAULT 0,
    subsidy_clawback_fen INTEGER NOT NULL DEFAULT 0,
    platform_tech_fee_fen INTEGER NOT NULL DEFAULT 0,
    merchant_fulfillment_fee_fen INTEGER NOT NULL DEFAULT 0,
    order_level_packaging_fen INTEGER NOT NULL DEFAULT 0,
    other_order_var_cost_fen INTEGER NOT NULL DEFAULT 0,
    is_made_before_refund INTEGER NOT NULL DEFAULT 0 CHECK (is_made_before_refund IN (0, 1)),
    prep_minutes REAL,
    is_on_time INTEGER CHECK (is_on_time IN (0, 1)),
    subsidy_source TEXT NOT NULL DEFAULT 'organic' CHECK (subsidy_source IN ('organic', 'platform_funded', 'merchant_funded')),
    UNIQUE (store_id, channel, external_order_id),
    FOREIGN KEY (store_id) REFERENCES stores(store_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS order_items_fact (
    item_uid TEXT PRIMARY KEY,
    order_uid TEXT NOT NULL,
    store_id TEXT NOT NULL,
    sku_id TEXT NOT NULL,
    qty INTEGER NOT NULL CHECK (qty >= 1),
    unit_price_fen INTEGER NOT NULL CHECK (unit_price_fen >= 0),
    unit_bom_cost_fen_at_order INTEGER NOT NULL CHECK (unit_bom_cost_fen_at_order >= 0),
    unit_packaging_cost_fen_at_order INTEGER NOT NULL CHECK (unit_packaging_cost_fen_at_order >= 0),
    cost_basis TEXT NOT NULL DEFAULT 'historical_snapshot' CHECK (cost_basis IN ('historical_snapshot', 'current_cost_estimated')),
    allocated_order_fee_fen INTEGER NOT NULL DEFAULT 0 CHECK (allocated_order_fee_fen >= 0),
    FOREIGN KEY (order_uid) REFERENCES orders_fact(order_uid) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS ops_and_traffic_daily (
    store_id TEXT NOT NULL,
    biz_date TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('offline', 'meituan', 'taobao_flash', 'douyin')),
    impressions INTEGER,
    visits INTEGER,
    vouchers_sold INTEGER,
    vouchers_redeemed INTEGER,
    daily_ad_spend_fen INTEGER NOT NULL DEFAULT 0,
    bad_reviews_count INTEGER,
    bad_review_sample_size INTEGER,
    stock_status TEXT CHECK (stock_status IN ('normal', 'below_reorder', 'out_of_stock')),
    waste_rate REAL,
    campus_calendar TEXT CHECK (campus_calendar IN ('normal', 'exam_week', 'vacation')),
    weather TEXT CHECK (weather IN ('sunny', 'rainy', 'heavy_rain')),
    pedestrian_index INTEGER,
    PRIMARY KEY (store_id, biz_date, channel),
    FOREIGN KEY (store_id) REFERENCES stores(store_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS merchant_actions (
    action_id TEXT PRIMARY KEY,
    store_id TEXT NOT NULL,
    title TEXT NOT NULL,
    watch_metric TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'todo' CHECK (status IN ('todo', 'in_progress', 'done')),
    created_at TEXT NOT NULL,
    FOREIGN KEY (store_id) REFERENCES stores(store_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_orders_store_date ON orders_fact(store_id, biz_date, channel);
CREATE INDEX IF NOT EXISTS idx_items_order ON order_items_fact(order_uid);
CREATE INDEX IF NOT EXISTS idx_ops_store_date ON ops_and_traffic_daily(store_id, biz_date);

CREATE TABLE IF NOT EXISTS agent_sessions (
    session_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    store_id TEXT NOT NULL REFERENCES stores(store_id) ON DELETE CASCADE,
    data_source TEXT NOT NULL CHECK (data_source IN ('sandbox', 'estimate', 'merchant')),
    snapshot_id TEXT NOT NULL,
    turns_json TEXT NOT NULL,
    model_json TEXT NOT NULL DEFAULT '[]',
    version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS agent_business_facts (
    owner_id TEXT NOT NULL,
    store_id TEXT NOT NULL REFERENCES stores(store_id) ON DELETE CASCADE,
    data_source TEXT NOT NULL CHECK (data_source IN ('sandbox', 'estimate', 'merchant')),
    field TEXT NOT NULL,
    value_json TEXT NOT NULL,
    basis TEXT NOT NULL CHECK (basis IN ('merchant_stated', 'assumption')),
    source_session_id TEXT NOT NULL REFERENCES agent_sessions(session_id) ON DELETE CASCADE,
    source_snapshot_id TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, store_id, data_source, field, basis)
);
