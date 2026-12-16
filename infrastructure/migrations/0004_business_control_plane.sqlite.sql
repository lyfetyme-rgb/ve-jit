-- 0004: commercial control plane tables (leads, subscriptions, billing webhook
-- log, persistent tenant users, invites, password resets, email outbox).
-- Mirrors backend/app/business/models.py.
-- Engine: SQLite (edge default). Managed PostgreSQL creates the same tables
-- through Base.metadata.create_all at API startup.
--
-- Idempotent: every statement uses IF NOT EXISTS so an existing install that
-- already created the tables at startup simply records this migration.

CREATE TABLE IF NOT EXISTS business_leads (
    id INTEGER PRIMARY KEY,
    company TEXT NOT NULL,
    contact_name TEXT NOT NULL,
    email TEXT NOT NULL,
    phone TEXT,
    stores INTEGER NOT NULL DEFAULT 1,
    vertical TEXT,
    message TEXT,
    source TEXT NOT NULL DEFAULT 'website',
    status TEXT NOT NULL DEFAULT 'NEW',
    notes TEXT,
    consent BOOLEAN NOT NULL DEFAULT 0,
    created_at TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_business_leads_email ON business_leads (email);
CREATE INDEX IF NOT EXISTS ix_business_leads_status ON business_leads (status);

CREATE TABLE IF NOT EXISTS business_subscriptions (
    id INTEGER PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    plan_code TEXT NOT NULL DEFAULT 'internal',
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    billing_email TEXT,
    currency TEXT NOT NULL DEFAULT 'USD',
    quantity INTEGER NOT NULL DEFAULT 1,
    store_limit INTEGER NOT NULL DEFAULT 1,
    base_price FLOAT NOT NULL DEFAULT 0,
    price_per_store FLOAT NOT NULL DEFAULT 0,
    external_customer_id TEXT,
    external_subscription_id TEXT,
    trial_ends_at TEXT,
    current_period_end TEXT,
    cancel_at_period_end BOOLEAN NOT NULL DEFAULT 0,
    created_at TEXT,
    updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_business_subscriptions_tenant_id
    ON business_subscriptions (tenant_id);
CREATE INDEX IF NOT EXISTS ix_business_subscriptions_status ON business_subscriptions (status);
CREATE INDEX IF NOT EXISTS ix_business_subscriptions_external_customer_id
    ON business_subscriptions (external_customer_id);
CREATE INDEX IF NOT EXISTS ix_business_subscriptions_external_subscription_id
    ON business_subscriptions (external_subscription_id);

CREATE TABLE IF NOT EXISTS business_billing_events (
    id INTEGER PRIMARY KEY,
    provider TEXT NOT NULL DEFAULT 'stripe',
    event_id TEXT NOT NULL,
    event_type TEXT,
    status TEXT NOT NULL DEFAULT 'PROCESSING',
    payload TEXT,
    error TEXT,
    created_at TEXT,
    processed_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_business_billing_events_event_id
    ON business_billing_events (event_id);

CREATE TABLE IF NOT EXISTS business_users (
    id INTEGER PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    email TEXT NOT NULL,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    password_hash TEXT,
    status TEXT NOT NULL DEFAULT 'INVITED',
    stores TEXT,
    token_version INTEGER NOT NULL DEFAULT 1,
    last_login_at TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_business_users_email ON business_users (email);
CREATE INDEX IF NOT EXISTS ix_business_users_tenant_id ON business_users (tenant_id);
CREATE INDEX IF NOT EXISTS ix_business_users_status ON business_users (status);

CREATE TABLE IF NOT EXISTS business_user_invites (
    id INTEGER PRIMARY KEY,
    token_hash TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    email TEXT NOT NULL,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    stores TEXT,
    invited_by TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    accepted_at TEXT,
    created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_business_user_invites_token_hash
    ON business_user_invites (token_hash);
CREATE INDEX IF NOT EXISTS ix_business_user_invites_tenant_id
    ON business_user_invites (tenant_id);
CREATE INDEX IF NOT EXISTS ix_business_user_invites_email ON business_user_invites (email);

CREATE TABLE IF NOT EXISTS business_password_resets (
    id INTEGER PRIMARY KEY,
    token_hash TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_business_password_resets_token_hash
    ON business_password_resets (token_hash);
CREATE INDEX IF NOT EXISTS ix_business_password_resets_user_id
    ON business_password_resets (user_id);

CREATE TABLE IF NOT EXISTS business_email_outbox (
    id INTEGER PRIMARY KEY,
    to_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    text_body TEXT NOT NULL,
    html_body TEXT,
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'QUEUED',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT,
    sent_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_business_email_outbox_to_email ON business_email_outbox (to_email);
CREATE INDEX IF NOT EXISTS ix_business_email_outbox_kind ON business_email_outbox (kind);
CREATE INDEX IF NOT EXISTS ix_business_email_outbox_status ON business_email_outbox (status);
