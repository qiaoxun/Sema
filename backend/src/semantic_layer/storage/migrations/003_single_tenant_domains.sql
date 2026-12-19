-- Enforce strict single-tenant ownership on domains and strip legacy allowed_tenants
UPDATE domains
SET tenant_id = 'default'
WHERE tenant_id IS NULL OR btrim(tenant_id) = '';

ALTER TABLE domains
    ALTER COLUMN tenant_id SET DEFAULT 'default',
    ALTER COLUMN tenant_id SET NOT NULL;

CREATE INDEX IF NOT EXISTS idx_domains_tenant ON domains (tenant_id);

UPDATE model_versions
SET
    compiled_ir = compiled_ir - 'allowed_tenants',
    yaml_bundle = COALESCE(
        (
            SELECT jsonb_object_agg(
                kv.key,
                regexp_replace(
                    kv.value,
                    E'(?:^|\\r?\\n)allowed_tenants:[^\\r\\n]*(?:\\r?\\n[ \\t]+-[^\\r\\n]*)*',
                    '',
                    'g'
                )
            )
            FROM jsonb_each_text(yaml_bundle) AS kv(key, value)
        ),
        '{}'::jsonb
    )
WHERE compiled_ir ? 'allowed_tenants'
   OR yaml_bundle::text ~ 'allowed_tenants:';
