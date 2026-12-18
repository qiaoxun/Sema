-- Validate existing usernames while blocking concurrent writes for this transaction.
LOCK TABLE users IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM users
        GROUP BY lower(btrim(username))
        HAVING COUNT(*) > 1
    ) THEN
        RAISE EXCEPTION 'usernames collide after canonical lowercase normalization';
    END IF;
    IF EXISTS (
        SELECT 1
        FROM users
        WHERE username <> lower(btrim(username))
           OR lower(btrim(username)) !~ '^[a-z0-9]([a-z0-9._-]{1,62}[a-z0-9])$'
    ) THEN
        RAISE EXCEPTION 'existing usernames must be manually canonicalized before user-management migration';
    END IF;
END
$$;

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS must_change_password BOOLEAN NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS auth_version BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS version BIGINT NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS last_login_at TIMESTAMPTZ;

ALTER TABLE users
    ADD CONSTRAINT users_username_canonical_check
    CHECK (username = lower(username) AND username ~ '^[a-z0-9]([a-z0-9._-]{1,62}[a-z0-9])$');

CREATE INDEX IF NOT EXISTS idx_users_roles_gin ON users USING GIN (roles);
CREATE INDEX IF NOT EXISTS idx_users_username_trgm ON users USING GIN (username gin_trgm_ops);
