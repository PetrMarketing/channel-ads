-- New operations only: historical balances/usage are deliberately unchanged.
CREATE TABLE IF NOT EXISTS ai_token_operations (
    id UUID PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    operation_key TEXT NOT NULL UNIQUE,
    action TEXT NOT NULL,
    charged INTEGER NOT NULL CHECK (charged >= 0),
    refunded INTEGER NOT NULL DEFAULT 0 CHECK (refunded >= 0 AND refunded <= charged),
    credited INTEGER NOT NULL DEFAULT 0 CHECK (credited >= 0),
    status TEXT NOT NULL DEFAULT 'reserved' CHECK (status IN ('reserved','succeeded','refunded','credited')),
    result JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE ai_token_usage ADD COLUMN IF NOT EXISTS operation_id UUID REFERENCES ai_token_operations(id);
CREATE INDEX IF NOT EXISTS ai_token_usage_operation_idx ON ai_token_usage(operation_id);
ALTER TABLE ai_design_sessions ADD COLUMN IF NOT EXISTS token_operation_id UUID REFERENCES ai_token_operations(id);

ALTER TABLE ai_token_operations ADD COLUMN IF NOT EXISTS request_fingerprint TEXT;
ALTER TABLE ai_landings ADD COLUMN IF NOT EXISTS token_operation_id UUID REFERENCES ai_token_operations(id);

-- Durable per-item reservations. Existing content and paid results are preserved.
CREATE TABLE IF NOT EXISTS ai_content_jobs (
    id UUID PRIMARY KEY,
    session_id BIGINT NOT NULL REFERENCES ai_content_sessions(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    channel_id INTEGER NOT NULL REFERENCES channels(id),
    kind TEXT NOT NULL CHECK(kind IN ('text','images')),
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','completed')),
    payload JSONB NOT NULL,
    request_key TEXT NOT NULL UNIQUE,
    request_fingerprint TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS ai_content_one_active_job ON ai_content_jobs(session_id) WHERE status='pending';
CREATE TABLE IF NOT EXISTS ai_content_job_items (
    job_id UUID NOT NULL REFERENCES ai_content_jobs(id),
    ordinal INTEGER NOT NULL,
    operation_id UUID NOT NULL UNIQUE REFERENCES ai_token_operations(id),
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','succeeded','failed')),
    payload JSONB NOT NULL,
    result JSONB,
    PRIMARY KEY(job_id,ordinal)
);

-- Set only when a provider request actually starts; open surveys have no marker.
ALTER TABLE ai_token_operations ADD COLUMN IF NOT EXISTS recovery_locks TEXT[];
ALTER TABLE ai_token_operations ADD COLUMN IF NOT EXISTS recovery_pending TEXT[] NOT NULL DEFAULT '{}';
CREATE INDEX IF NOT EXISTS ai_token_operations_recovery_idx ON ai_token_operations(id)
    WHERE status='reserved' AND cardinality(recovery_pending)>0;
