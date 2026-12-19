-- Global platform system settings overrides (persisted over SL_* env defaults).
CREATE TABLE IF NOT EXISTS system_settings (
    id                INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    overrides         JSONB NOT NULL DEFAULT '{}'::jsonb,
    encrypted_secrets JSONB NOT NULL DEFAULT '{}'::jsonb,
    version           BIGINT NOT NULL DEFAULT 1,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by        TEXT
);

INSERT INTO system_settings (id, overrides, encrypted_secrets, version, updated_by)
VALUES (1, '{}'::jsonb, '{}'::jsonb, 1, 'bootstrap')
ON CONFLICT (id) DO NOTHING;
