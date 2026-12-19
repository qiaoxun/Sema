-- Revocable, agent-scoped MCP JWT token metadata (raw JWTs are never persisted)
CREATE TABLE IF NOT EXISTS mcp_tokens (
    id              UUID PRIMARY KEY,
    name            TEXT NOT NULL,
    tenant_id       TEXT NOT NULL,
    subject         TEXT NOT NULL,
    roles           JSONB NOT NULL DEFAULT '[]'::jsonb,
    org_scopes      JSONB NOT NULL DEFAULT '[]'::jsonb,
    token_prefix    TEXT NOT NULL,
    expires_at      TIMESTAMPTZ,
    created_by      TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at      TIMESTAMPTZ,
    revoked_by      TEXT,
    last_used_at    TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_mcp_tokens_tenant_created
    ON mcp_tokens (tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_mcp_tokens_created
    ON mcp_tokens (created_at DESC);
