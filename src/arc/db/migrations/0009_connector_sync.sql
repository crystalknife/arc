-- Where each connector is in its source, and when it reads again.
ALTER TABLE connector_configs
    -- Opaque text from the provider adapter. NULL: read from the beginning.
    ADD COLUMN sync_cursor TEXT,
    -- Set while everything is read from the beginning; what was not seen since then is gone at the source.
    ADD COLUMN read_started_at TIMESTAMPTZ,
    ADD COLUMN last_full_read_at TIMESTAMPTZ,
    ADD COLUMN sync_minutes INTEGER NOT NULL DEFAULT 60 CHECK (sync_minutes IN (0, 15, 60, 1440)),
    ADD COLUMN next_sync_at TIMESTAMPTZ NOT NULL DEFAULT now() + INTERVAL '1 hour',
    ADD COLUMN failed_syncs INTEGER NOT NULL DEFAULT 0,
    -- An error category. The schedule waits until a person connects the provider again.
    ADD COLUMN stopped_reason VARCHAR(100);

CREATE INDEX connector_configs_due ON connector_configs (next_sync_at) WHERE sync_minutes > 0;

-- Which records a connector brought in, so they can be removed with it, and which could not be stored.
CREATE TABLE connector_records (
    connector_id VARCHAR(255) NOT NULL REFERENCES connector_configs(id) ON DELETE CASCADE,
    tenant_id VARCHAR(255) NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL,
    seen_at TIMESTAMPTZ NOT NULL,
    -- Failures in a row; 0 means the record is stored.
    failures INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (connector_id, source_id)
);
CREATE INDEX connector_records_source ON connector_records (tenant_id, source_id);
SELECT arc_enable_tenant_rls('connector_records');

-- The provider refused to refresh the access: a person has to connect again.
ALTER TABLE connector_credentials ADD COLUMN needs_reconnect BOOLEAN NOT NULL DEFAULT FALSE;

-- A sign-in at a provider that somebody started and has not finished.
CREATE TABLE connector_oauth_states (
    state_hash VARCHAR(64) PRIMARY KEY,
    tenant_id VARCHAR(255) NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    provider VARCHAR(50) NOT NULL,
    scope VARCHAR(20) NOT NULL,
    user_id VARCHAR(255) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    session_hash VARCHAR(64) NOT NULL,
    encrypted_verifier BYTEA NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX connector_oauth_states_tenant ON connector_oauth_states (tenant_id);
SELECT arc_enable_tenant_rls('connector_oauth_states');
