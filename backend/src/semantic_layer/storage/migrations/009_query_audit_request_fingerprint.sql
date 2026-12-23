-- Persist value-free semantic request fingerprints on query audit logs
ALTER TABLE query_audit_logs
    ADD COLUMN IF NOT EXISTS request_fingerprint TEXT;

CREATE INDEX IF NOT EXISTS idx_audit_fingerprint_time
    ON query_audit_logs (tenant_id, request_fingerprint, created_at DESC)
    WHERE request_fingerprint IS NOT NULL;
