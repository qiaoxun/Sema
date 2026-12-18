-- Shared password-login throttling across backend workers. Keys are HMACed by the application.
CREATE TABLE IF NOT EXISTS login_rate_limits (
    bucket_key  TEXT PRIMARY KEY,
    tokens      DOUBLE PRECISION NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_login_rate_limits_updated
    ON login_rate_limits (updated_at);
