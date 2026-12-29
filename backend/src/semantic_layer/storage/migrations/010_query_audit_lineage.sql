-- Persist structured execution lineage snapshots on query audit logs
ALTER TABLE query_audit_logs
    ADD COLUMN IF NOT EXISTS lineage_json JSONB;

CREATE INDEX IF NOT EXISTS idx_audit_tenant_query_id
    ON query_audit_logs (tenant_id, query_id, created_at DESC);
