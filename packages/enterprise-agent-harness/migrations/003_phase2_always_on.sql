-- =============================================================================
-- Phase 2 Always-On Agent & Unified Structured Long-Term Memory (v0.4.0)
-- Every tenant table enforces PostgreSQL Row-Level Security (FORCE RLS).
-- =============================================================================

-- 1. Upgrade user_memories in-place (100% backward compatible with Phase 1)
ALTER TABLE user_memories
    ADD COLUMN IF NOT EXISTS memory_type VARCHAR(32) NOT NULL DEFAULT 'note',
    ADD COLUMN IF NOT EXISTS topic_key VARCHAR(128),
    ADD COLUMN IF NOT EXISTS superseded_by_id UUID REFERENCES user_memories(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_user_memories_active_topic
    ON user_memories (user_id, topic_key)
    WHERE superseded_by_id IS NULL AND topic_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_user_memories_active_type
    ON user_memories (user_id, memory_type, updated_at DESC)
    WHERE superseded_by_id IS NULL;

-- 2. Unified Event Inbox (deduplicated single-active-worker entry point)
CREATE TABLE IF NOT EXISTS agent_event_inbox (
    id                UUID PRIMARY KEY,
    user_id           VARCHAR(128) NOT NULL,
    session_id        UUID REFERENCES sessions(id) ON DELETE CASCADE,
    source            VARCHAR(32) NOT NULL,
    external_event_id VARCHAR(256) NOT NULL,
    run_mode          VARCHAR(24) NOT NULL DEFAULT 'interactive',
    timer_id          UUID,
    payload           JSONB NOT NULL DEFAULT '{}'::jsonb,
    status            VARCHAR(24) NOT NULL DEFAULT 'pending',
    error_message     TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    processed_at      TIMESTAMPTZ,
    CONSTRAINT uq_event_inbox_dedup UNIQUE (user_id, source, external_event_id)
);

CREATE INDEX IF NOT EXISTS idx_event_inbox_pending
    ON agent_event_inbox (user_id, session_id, created_at ASC)
    WHERE status = 'pending';

ALTER TABLE agent_event_inbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_event_inbox FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS rls_agent_event_inbox ON agent_event_inbox;
CREATE POLICY rls_agent_event_inbox ON agent_event_inbox
    USING (user_id = current_setting('app.current_user_id', true))
    WITH CHECK (user_id = current_setting('app.current_user_id', true));

-- 3. Timers (Cron & one-shot Follow-up with AES-256-GCM encrypted SSO token)
CREATE TABLE IF NOT EXISTS agent_timers (
    id                   UUID PRIMARY KEY,
    user_id              VARCHAR(128) NOT NULL,
    kind                 VARCHAR(24) NOT NULL,
    name                 VARCHAR(200) NOT NULL,
    prompt               TEXT NOT NULL,
    cron_expr            VARCHAR(128),
    session_policy       VARCHAR(24) NOT NULL DEFAULT 'new_session',
    session_id           UUID REFERENCES sessions(id) ON DELETE SET NULL,
    status               VARCHAR(32) NOT NULL DEFAULT 'active',
    next_run_at          TIMESTAMPTZ NOT NULL,
    last_run_at          TIMESTAMPTZ,
    token_ciphertext     BYTEA,
    token_nonce          BYTEA,
    token_key_version    VARCHAR(32),
    metadata             JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_agent_timers_due
    ON agent_timers (next_run_at ASC)
    WHERE status = 'active';

CREATE INDEX IF NOT EXISTS idx_agent_timers_user
    ON agent_timers (user_id, status, created_at DESC);

ALTER TABLE agent_timers ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_timers FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS rls_agent_timers ON agent_timers;
CREATE POLICY rls_agent_timers ON agent_timers
    USING (
        current_setting('app.system_scheduler', true) = '1'
        OR user_id = current_setting('app.current_user_id', true)
    )
    WITH CHECK (
        current_setting('app.system_scheduler', true) = '1'
        OR user_id = current_setting('app.current_user_id', true)
    );

-- 4. Outbox (Background notifications with quiet hours & idempotency)
CREATE TABLE IF NOT EXISTS agent_outbox (
    id              UUID PRIMARY KEY,
    user_id         VARCHAR(128) NOT NULL,
    session_id      UUID REFERENCES sessions(id) ON DELETE SET NULL,
    timer_id        UUID REFERENCES agent_timers(id) ON DELETE SET NULL,
    channel         VARCHAR(32) NOT NULL DEFAULT 'ui',
    priority        VARCHAR(16) NOT NULL DEFAULT 'normal',
    title           VARCHAR(256) NOT NULL,
    body            TEXT NOT NULL,
    idempotency_key VARCHAR(256) NOT NULL,
    status          VARCHAR(24) NOT NULL DEFAULT 'pending',
    quiet_until     TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    delivered_at    TIMESTAMPTZ,
    CONSTRAINT uq_agent_outbox_idemp UNIQUE (user_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_agent_outbox_user
    ON agent_outbox (user_id, status, created_at DESC);

ALTER TABLE agent_outbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_outbox FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS rls_agent_outbox ON agent_outbox;
CREATE POLICY rls_agent_outbox ON agent_outbox
    USING (user_id = current_setting('app.current_user_id', true))
    WITH CHECK (user_id = current_setting('app.current_user_id', true));

-- Grant permissions to non-superuser application role
GRANT SELECT, INSERT, UPDATE, DELETE ON agent_event_inbox, agent_timers, agent_outbox TO enterprise_chat_app;
