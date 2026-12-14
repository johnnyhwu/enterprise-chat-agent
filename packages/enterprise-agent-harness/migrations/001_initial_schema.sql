-- =============================================================================
-- Enterprise Agent Platform — Migration 001: initial schema
-- Source of truth: docs/architecture_spec.md §10.1 (Schema + RLS), §5 (Session
-- Tree / Checkpoint / Pending Queue), §8 (Artifacts), §9 (defence line 3).
--
-- Tenant isolation contract:
--   Every adapter transaction MUST run
--       SELECT set_config('app.current_user_id', <auth.user_id>, true);
--   (the bind-parameter-safe equivalent of `SET LOCAL app.current_user_id = ...`)
--   before touching any table below. RLS policies compare each row's user_id
--   with current_setting('app.current_user_id', true). When the setting is
--   missing, current_setting(..., true) returns NULL and `user_id = NULL` is
--   never true, so an un-scoped connection sees ZERO rows (fail-closed).
--
--   FORCE ROW LEVEL SECURITY makes the policies apply to the table owner too,
--   so a misconfigured service account that owns the tables cannot bypass them.
-- =============================================================================

BEGIN;

-- pgvector backs the future vector MemoryPort adapter (user_memories.embedding).
CREATE EXTENSION IF NOT EXISTS vector;

-- -----------------------------------------------------------------------------
-- 1. sessions: one row per chat session; tracks the active leaf pointer.
-- -----------------------------------------------------------------------------
CREATE TABLE sessions (
    id              UUID PRIMARY KEY,
    user_id         VARCHAR(128) NOT NULL,
    title           TEXT NOT NULL DEFAULT 'New Chat',
    active_leaf_id  UUID NULL,                          -- -> session_nodes.id (FK added below)
    status          VARCHAR(32) NOT NULL DEFAULT 'idle',
    active_turn_id  UUID NULL,
    revision        BIGINT NOT NULL DEFAULT 1,          -- optimistic-lock version
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_sessions_status CHECK (status IN ('idle', 'running', 'waiting_hitl')),
    CONSTRAINT ck_sessions_user_id_nonempty CHECK (length(user_id) > 0)
);
CREATE INDEX idx_sessions_user_updated ON sessions (user_id, updated_at DESC);

-- -----------------------------------------------------------------------------
-- 2. session_nodes: append-only conversation tree (never DELETE / UPDATE).
-- -----------------------------------------------------------------------------
CREATE TABLE session_nodes (
    id              UUID PRIMARY KEY,
    session_id      UUID NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    user_id         VARCHAR(128) NOT NULL,              -- denormalised for RLS
    parent_id       UUID NULL REFERENCES session_nodes(id),
    branch_id       UUID NOT NULL,
    node_type       VARCHAR(32) NOT NULL,
    payload         JSONB NOT NULL,
    first_kept_id   UUID NULL,                          -- compaction nodes only
    token_count     INT NOT NULL DEFAULT 0,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_nodes_type CHECK (
        node_type IN ('user', 'assistant', 'tool_result', 'compaction', 'guardrail_blocked', 'hitl')
    ),
    CONSTRAINT ck_nodes_token_count CHECK (token_count >= 0),
    CONSTRAINT ck_nodes_not_self_parent CHECK (parent_id IS NULL OR parent_id <> id)
);
CREATE INDEX idx_nodes_session_parent ON session_nodes (session_id, parent_id);
CREATE INDEX idx_nodes_user_session ON session_nodes (user_id, session_id, created_at DESC);
CREATE INDEX idx_nodes_session_branch ON session_nodes (session_id, branch_id, created_at ASC);

ALTER TABLE sessions
    ADD CONSTRAINT fk_sessions_active_leaf
    FOREIGN KEY (active_leaf_id) REFERENCES session_nodes(id) DEFERRABLE INITIALLY DEFERRED;

-- Enforce append-only semantics at the database level as well.
CREATE OR REPLACE FUNCTION forbid_session_node_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'session_nodes is append-only (% is not allowed)', TG_OP
        USING ERRCODE = 'restrict_violation';
END;
$$;
CREATE TRIGGER trg_session_nodes_append_only
    BEFORE UPDATE OR DELETE ON session_nodes
    FOR EACH ROW
    WHEN (pg_trigger_depth() = 0)
    EXECUTE FUNCTION forbid_session_node_mutation();
-- NOTE: referential actions run as internal triggers (pg_trigger_depth() >= 1),
-- so `DELETE FROM sessions` (GDPR purge / retention sweeper) still cascades to
-- session_nodes, while any direct UPDATE/DELETE by application code is refused.

-- -----------------------------------------------------------------------------
-- 3. turn_checkpoints: cumulative 4-phase crash-recovery checkpoints.
-- -----------------------------------------------------------------------------
CREATE TABLE turn_checkpoints (
    turn_id         UUID PRIMARY KEY,
    session_id      UUID NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    user_id         VARCHAR(128) NOT NULL,
    phase           VARCHAR(32) NOT NULL,
    iteration       INT NOT NULL DEFAULT 0,
    state_snapshot  JSONB NOT NULL,     -- pending_tool_calls, completed_tool_results, consumed_queue_ids
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_ckpt_phase CHECK (
        phase IN ('turn_started', 'awaiting_tools', 'tools_completed', 'final_response')
    ),
    CONSTRAINT ck_ckpt_iteration CHECK (iteration >= 0)
);
CREATE INDEX idx_ckpt_user_session_updated ON turn_checkpoints (user_id, session_id, updated_at DESC);

-- -----------------------------------------------------------------------------
-- 4. pending_inputs: Antigravity-style pending queue.
-- -----------------------------------------------------------------------------
CREATE TABLE pending_inputs (
    id              UUID PRIMARY KEY,
    session_id      UUID NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    user_id         VARCHAR(128) NOT NULL,
    content         TEXT NOT NULL,
    attachment_ids  JSONB NOT NULL DEFAULT '[]'::jsonb,
    injection_mode  VARCHAR(24) NOT NULL DEFAULT 'next_iter',
    status          VARCHAR(24) NOT NULL DEFAULT 'queued',
    consumed_by_turn_id UUID NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_pending_mode CHECK (injection_mode IN ('next_iter', 'force_steer', 'after_turn')),
    CONSTRAINT ck_pending_status CHECK (status IN ('queued', 'consumed', 'cancelled')),
    CONSTRAINT ck_pending_attachments_array CHECK (jsonb_typeof(attachment_ids) = 'array')
);
CREATE INDEX idx_pending_session_status ON pending_inputs (session_id, status, created_at ASC);
CREATE INDEX idx_pending_user_session ON pending_inputs (user_id, session_id);

-- -----------------------------------------------------------------------------
-- 5. turn_events: SSE replay buffer (PostgresBusAdapter fallback for Redis Streams).
-- -----------------------------------------------------------------------------
CREATE TABLE turn_events (
    event_seq       BIGSERIAL PRIMARY KEY,
    session_id      UUID NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    user_id         VARCHAR(128) NOT NULL,
    turn_id         UUID NOT NULL,
    event_type      VARCHAR(40) NOT NULL,
    payload         JSONB NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_events_type CHECK (
        event_type IN ('thinking', 'domain_thinking', 'tool_status', 'text_delta',
                       'citation', 'hitl_prompt', 'done', 'error')
    )
);
CREATE INDEX idx_turn_events_session_seq ON turn_events (session_id, event_seq ASC);
CREATE INDEX idx_turn_events_created ON turn_events (created_at);   -- 24h TTL sweeper

-- -----------------------------------------------------------------------------
-- 6. artifacts + artifact_blobs: metadata and MinIO-outage fallback storage.
-- -----------------------------------------------------------------------------
CREATE TABLE artifacts (
    id              UUID PRIMARY KEY,
    session_id      UUID NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    user_id         VARCHAR(128) NOT NULL,
    branch_id       UUID NOT NULL,
    node_id         UUID NULL REFERENCES session_nodes(id),
    virtual_path    TEXT NOT NULL,
    storage_backend VARCHAR(16) NOT NULL,
    object_key      TEXT NULL,
    content_type    VARCHAR(128) NOT NULL,
    size_bytes      BIGINT NOT NULL,
    sha256          CHAR(64) NOT NULL,
    ingest_status   VARCHAR(24) NOT NULL DEFAULT 'ready',
    expires_at      TIMESTAMPTZ NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_artifacts_backend CHECK (storage_backend IN ('minio', 'pg_blob')),
    CONSTRAINT ck_artifacts_status CHECK (ingest_status IN ('uploading', 'processing', 'ready', 'failed')),
    CONSTRAINT ck_artifacts_size CHECK (size_bytes >= 0),
    -- Zero-trust virtual paths: absolute, no traversal segments, no NUL bytes.
    CONSTRAINT ck_artifacts_virtual_path CHECK (
        virtual_path LIKE '/%'
        AND virtual_path !~ '(^|/)\.\.(/|$)'
        AND position(chr(92) IN virtual_path) = 0
    ),
    -- MinIO keys MUST live under users/{user_id}/sessions/{session_id}/branches/{branch_id}/
    CONSTRAINT ck_artifacts_object_key_prefix CHECK (
        object_key IS NULL
        OR starts_with(object_key, 'users/' || user_id || '/sessions/' || session_id::text
                                   || '/branches/' || branch_id::text || '/')
    ),
    CONSTRAINT ck_artifacts_minio_has_key CHECK (storage_backend <> 'minio' OR object_key IS NOT NULL)
);
CREATE INDEX idx_artifacts_session_branch ON artifacts (user_id, session_id, branch_id, virtual_path);
CREATE INDEX idx_artifacts_expires ON artifacts (expires_at);

CREATE TABLE artifact_blobs (
    artifact_id     UUID PRIMARY KEY REFERENCES artifacts(id) ON DELETE CASCADE,
    user_id         VARCHAR(128) NOT NULL,
    data            BYTEA NOT NULL,
    CONSTRAINT ck_blob_size_limit CHECK (octet_length(data) <= 10485760)   -- 10 MiB cap
);

-- -----------------------------------------------------------------------------
-- 7. skills: layered skill registry (official / department / user).
-- -----------------------------------------------------------------------------
CREATE TABLE skills (
    id              UUID PRIMARY KEY,
    name            VARCHAR(128) NOT NULL,
    scope           VARCHAR(24) NOT NULL,
    owner_id        VARCHAR(128) NULL,                  -- user_id when scope = 'user'
    aaa_resource_id VARCHAR(128) NULL,
    version         VARCHAR(32) NOT NULL,
    base_skill_id   UUID NULL REFERENCES skills(id),
    base_version    VARCHAR(32) NULL,
    description     TEXT NOT NULL,
    markdown_body   TEXT NOT NULL,
    script_refs     JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_skills_scope CHECK (scope IN ('official', 'department', 'user')),
    CONSTRAINT ck_skills_owner CHECK ((scope = 'user') = (owner_id IS NOT NULL))
);
CREATE UNIQUE INDEX uq_skills_shared ON skills (scope, name, version) WHERE scope <> 'user';
CREATE UNIQUE INDEX uq_skills_user ON skills (owner_id, name, version) WHERE scope = 'user';
CREATE INDEX idx_skills_scope_name ON skills (scope, name);

-- -----------------------------------------------------------------------------
-- 8. user_memories: cross-session long-term memory (MemoryPort).
-- -----------------------------------------------------------------------------
CREATE TABLE user_memories (
    id              UUID PRIMARY KEY,
    user_id         VARCHAR(128) NOT NULL,
    category        VARCHAR(64) NOT NULL DEFAULT 'general',
    content         TEXT NOT NULL,
    embedding       vector(1536) NULL,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_user_memories_user ON user_memories (user_id, updated_at DESC);

-- -----------------------------------------------------------------------------
-- 9. turn_evidences: per-turn Source Reference evidence pool.
-- -----------------------------------------------------------------------------
CREATE TABLE turn_evidences (
    id              UUID PRIMARY KEY,
    turn_id         UUID NOT NULL,
    session_id      UUID NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    user_id         VARCHAR(128) NOT NULL,
    source_type     VARCHAR(32) NOT NULL,
    source_title    TEXT NOT NULL,
    source_locator  TEXT NOT NULL,
    excerpt         TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_evidence_source CHECK (source_type IN ('tkms', 'domain_agent', 'user_upload'))
);
CREATE INDEX idx_turn_evidences_turn ON turn_evidences (user_id, turn_id);

-- =============================================================================
-- Row-Level Security (defence line 3, spec §9)
-- =============================================================================
ALTER TABLE sessions         ENABLE ROW LEVEL SECURITY;
ALTER TABLE session_nodes    ENABLE ROW LEVEL SECURITY;
ALTER TABLE turn_checkpoints ENABLE ROW LEVEL SECURITY;
ALTER TABLE pending_inputs   ENABLE ROW LEVEL SECURITY;
ALTER TABLE turn_events      ENABLE ROW LEVEL SECURITY;
ALTER TABLE artifacts        ENABLE ROW LEVEL SECURITY;
ALTER TABLE artifact_blobs   ENABLE ROW LEVEL SECURITY;
ALTER TABLE skills           ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_memories    ENABLE ROW LEVEL SECURITY;
ALTER TABLE turn_evidences   ENABLE ROW LEVEL SECURITY;

ALTER TABLE sessions         FORCE ROW LEVEL SECURITY;
ALTER TABLE session_nodes    FORCE ROW LEVEL SECURITY;
ALTER TABLE turn_checkpoints FORCE ROW LEVEL SECURITY;
ALTER TABLE pending_inputs   FORCE ROW LEVEL SECURITY;
ALTER TABLE turn_events      FORCE ROW LEVEL SECURITY;
ALTER TABLE artifacts        FORCE ROW LEVEL SECURITY;
ALTER TABLE artifact_blobs   FORCE ROW LEVEL SECURITY;
ALTER TABLE skills           FORCE ROW LEVEL SECURITY;
ALTER TABLE user_memories    FORCE ROW LEVEL SECURITY;
ALTER TABLE turn_evidences   FORCE ROW LEVEL SECURITY;

-- USING guards reads/updates/deletes; WITH CHECK guards inserted/updated rows,
-- so a tenant can neither see nor write rows stamped with another user_id.
CREATE POLICY user_isolation_sessions ON sessions
    USING (user_id = current_setting('app.current_user_id', true))
    WITH CHECK (user_id = current_setting('app.current_user_id', true));

CREATE POLICY user_isolation_nodes ON session_nodes
    USING (user_id = current_setting('app.current_user_id', true))
    WITH CHECK (user_id = current_setting('app.current_user_id', true));

CREATE POLICY user_isolation_checkpoints ON turn_checkpoints
    USING (user_id = current_setting('app.current_user_id', true))
    WITH CHECK (user_id = current_setting('app.current_user_id', true));

CREATE POLICY user_isolation_pending ON pending_inputs
    USING (user_id = current_setting('app.current_user_id', true))
    WITH CHECK (user_id = current_setting('app.current_user_id', true));

CREATE POLICY user_isolation_events ON turn_events
    USING (user_id = current_setting('app.current_user_id', true))
    WITH CHECK (user_id = current_setting('app.current_user_id', true));

CREATE POLICY user_isolation_artifacts ON artifacts
    USING (user_id = current_setting('app.current_user_id', true))
    WITH CHECK (user_id = current_setting('app.current_user_id', true));

CREATE POLICY user_isolation_artifact_blobs ON artifact_blobs
    USING (user_id = current_setting('app.current_user_id', true))
    WITH CHECK (user_id = current_setting('app.current_user_id', true));

CREATE POLICY user_isolation_memories ON user_memories
    USING (user_id = current_setting('app.current_user_id', true))
    WITH CHECK (user_id = current_setting('app.current_user_id', true));

CREATE POLICY user_isolation_evidences ON turn_evidences
    USING (user_id = current_setting('app.current_user_id', true))
    WITH CHECK (user_id = current_setting('app.current_user_id', true));

-- Skills: official/department rows are readable by every authenticated tenant
-- (AAA filtering happens in the application layer); user-scope rows are private.
-- Tenants may only write their own user-scope skills; shared scopes are
-- published by the platform's migration/admin role, which bypasses RLS via
-- BYPASSRLS rather than through these policies.
CREATE POLICY skills_read ON skills FOR SELECT
    USING (
        current_setting('app.current_user_id', true) IS NOT NULL
        AND (scope <> 'user' OR owner_id = current_setting('app.current_user_id', true))
    );
CREATE POLICY skills_write_own ON skills FOR INSERT
    WITH CHECK (scope = 'user' AND owner_id = current_setting('app.current_user_id', true));
CREATE POLICY skills_update_own ON skills FOR UPDATE
    USING (scope = 'user' AND owner_id = current_setting('app.current_user_id', true))
    WITH CHECK (scope = 'user' AND owner_id = current_setting('app.current_user_id', true));
CREATE POLICY skills_delete_own ON skills FOR DELETE
    USING (scope = 'user' AND owner_id = current_setting('app.current_user_id', true));

COMMIT;
