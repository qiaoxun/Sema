-- Owner-private, server-persisted conversations for the built-in agent (POST /api/v1/agent/ask).
-- Every read is scoped to (tenant_id, user_id); stored tool results were redacted for that caller.
CREATE TABLE IF NOT EXISTS agent_conversations (
    id              UUID PRIMARY KEY,
    tenant_id       TEXT NOT NULL,
    user_id         TEXT NOT NULL,
    title           TEXT NOT NULL DEFAULT '',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_agent_conversations_owner_updated
    ON agent_conversations (tenant_id, user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS agent_conversation_turns (
    id                  UUID PRIMARY KEY,
    conversation_id     UUID NOT NULL REFERENCES agent_conversations(id) ON DELETE CASCADE,
    seq                 INTEGER NOT NULL,
    question            TEXT NOT NULL,
    dry_run             BOOLEAN NOT NULL DEFAULT FALSE,
    domain              TEXT,
    run_id              TEXT NOT NULL,
    trace_id            TEXT NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('completed', 'iteration_limit', 'deadline_exceeded', 'failed')),
    answer              TEXT,
    governance_status   TEXT NOT NULL CHECK (governance_status IN ('verified', 'unverified', 'mixed', 'none')),
    query_ids           JSONB NOT NULL DEFAULT '[]'::jsonb,
    tool_calls          JSONB NOT NULL DEFAULT '[]'::jsonb,
    usage               JSONB NOT NULL DEFAULT '{}'::jsonb,
    error               JSONB,
    duration_ms         INTEGER NOT NULL DEFAULT 0,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (conversation_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_agent_conversation_turns_conversation
    ON agent_conversation_turns (conversation_id, seq);
