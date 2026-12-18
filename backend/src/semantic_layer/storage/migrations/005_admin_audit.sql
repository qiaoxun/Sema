-- Immutable, tenant-scoped account administration history.
CREATE TABLE IF NOT EXISTS admin_audit_events (
    event_id         UUID NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    tenant_id        TEXT NOT NULL,
    actor_tenant_id  TEXT NOT NULL,
    actor_user_id    TEXT NOT NULL,
    target_user_id   UUID,
    target_username  TEXT NOT NULL,
    action           TEXT NOT NULL,
    before_state     JSONB,
    after_state      JSONB,
    reason           TEXT,
    trace_id         TEXT NOT NULL,
    outcome          TEXT NOT NULL CHECK (outcome IN ('success', 'failure')),
    PRIMARY KEY (event_id, created_at)
) PARTITION BY RANGE (created_at);

CREATE INDEX IF NOT EXISTS idx_admin_audit_tenant_time
    ON admin_audit_events (tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_admin_audit_target_time
    ON admin_audit_events (target_user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_admin_audit_actor_time
    ON admin_audit_events (actor_user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_admin_audit_created_at
    ON admin_audit_events (created_at DESC);

CREATE OR REPLACE FUNCTION reject_admin_audit_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'admin_audit_events is immutable';
END;
$$;

CREATE TRIGGER admin_audit_events_immutable
BEFORE UPDATE OR DELETE ON admin_audit_events
FOR EACH ROW EXECUTE FUNCTION reject_admin_audit_mutation();
