-- 0003: shelf-life rules, dated inventory lots, lot movements and waste
-- enrichment. Mirrors backend/app/planes/models.py and db/models.py.
-- Engine: SQLite (edge default).
--
-- The new WasteRecord columns are added at app startup by
-- app.db.database.ensure_version_columns() because SQLite has no
-- ADD COLUMN IF NOT EXISTS. New tables are created here for operators who
-- migrate an existing edge database before starting the app.

CREATE TABLE IF NOT EXISTS shelf_life_rules (
    id INTEGER PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    store_id TEXT,
    sku TEXT,
    category TEXT,
    shelf_life_days INTEGER NOT NULL,
    min_remaining_at_receipt_days INTEGER NOT NULL DEFAULT 0,
    min_remaining_at_sale_days INTEGER NOT NULL DEFAULT 0,
    markdown_after_days INTEGER NOT NULL DEFAULT 2,
    track_lots BOOLEAN NOT NULL DEFAULT 1,
    active BOOLEAN NOT NULL DEFAULT 1,
    created_at TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_shelf_life_rules_tenant_id ON shelf_life_rules (tenant_id);
CREATE INDEX IF NOT EXISTS ix_shelf_life_rules_store_id ON shelf_life_rules (store_id);
CREATE INDEX IF NOT EXISTS ix_shelf_life_rules_sku ON shelf_life_rules (sku);
CREATE INDEX IF NOT EXISTS ix_shelf_life_rules_category ON shelf_life_rules (category);

CREATE TABLE IF NOT EXISTS inventory_lots (
    id INTEGER PRIMARY KEY,
    tenant_id TEXT,
    store_id TEXT NOT NULL,
    sku TEXT NOT NULL,
    lot_code TEXT NOT NULL,
    quantity_received INTEGER NOT NULL DEFAULT 0,
    quantity_remaining INTEGER NOT NULL DEFAULT 0,
    unit_cost FLOAT NOT NULL DEFAULT 0,
    received_at TEXT NOT NULL,
    expiration_date DATE,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    source_ref TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_inventory_lot_code
    ON inventory_lots (tenant_id, store_id, sku, lot_code);
CREATE INDEX IF NOT EXISTS ix_inventory_lots_tenant_id ON inventory_lots (tenant_id);
CREATE INDEX IF NOT EXISTS ix_inventory_lots_store_id ON inventory_lots (store_id);
CREATE INDEX IF NOT EXISTS ix_inventory_lots_sku ON inventory_lots (sku);
CREATE INDEX IF NOT EXISTS ix_inventory_lots_expiration_date ON inventory_lots (expiration_date);
CREATE INDEX IF NOT EXISTS ix_inventory_lots_status ON inventory_lots (status);

CREATE TABLE IF NOT EXISTS lot_movements (
    id INTEGER PRIMARY KEY,
    tenant_id TEXT,
    store_id TEXT NOT NULL,
    sku TEXT NOT NULL,
    lot_id INTEGER NOT NULL,
    lot_code TEXT NOT NULL,
    delta INTEGER NOT NULL,
    reason TEXT NOT NULL,
    ref TEXT,
    actor TEXT NOT NULL,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_lot_movements_tenant_id ON lot_movements (tenant_id);
CREATE INDEX IF NOT EXISTS ix_lot_movements_store_id ON lot_movements (store_id);
CREATE INDEX IF NOT EXISTS ix_lot_movements_sku ON lot_movements (sku);
CREATE INDEX IF NOT EXISTS ix_lot_movements_lot_id ON lot_movements (lot_id);
CREATE INDEX IF NOT EXISTS ix_lot_movements_reason ON lot_movements (reason);
CREATE INDEX IF NOT EXISTS ix_lot_movements_ref ON lot_movements (ref);
