BEGIN;
ALTER TABLE frontdesk.users ADD COLUMN IF NOT EXISTS google_subject text UNIQUE;
ALTER TABLE frontdesk.tenant_members DROP CONSTRAINT IF EXISTS tenant_members_role_check;
ALTER TABLE frontdesk.tenant_members ADD CONSTRAINT tenant_members_role_check
    CHECK (role IN ('admin', 'manager', 'recruiter', 'viewer'));

CREATE TABLE IF NOT EXISTS frontdesk.auth_sessions (
    id uuid PRIMARY KEY,
    created_at timestamptz NOT NULL,
    user_id uuid NOT NULL REFERENCES frontdesk.users(id),
    token_hash varchar(64) NOT NULL UNIQUE,
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz
);
CREATE INDEX IF NOT EXISTS ix_auth_sessions_user ON frontdesk.auth_sessions(user_id, expires_at);

CREATE TABLE IF NOT EXISTS frontdesk.login_attempts (
    id uuid PRIMARY KEY,
    created_at timestamptz NOT NULL,
    identity_hash varchar(64) NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_login_attempts_identity
    ON frontdesk.login_attempts(identity_hash, created_at);

DROP TABLE IF EXISTS frontdesk.better_auth_accounts, frontdesk.better_auth_sessions,
    frontdesk.better_auth_verifications, frontdesk.better_auth_rate_limits;

COMMIT;
