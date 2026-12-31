BEGIN;

-- Accounts that existed before email codes were introduced keep signing in without a code.
-- Migrations re-run on every start, so this only fires on the first run, before auth_tokens exists.
DO $$
BEGIN
    IF to_regclass('frontdesk.auth_tokens') IS NULL THEN
        UPDATE frontdesk.users SET email_verified = true WHERE NOT email_verified;
    END IF;
END $$;

-- Signup email codes and password reset links. Only an HMAC (codes) or SHA-256 (reset links)
-- is stored; each is single use, expires, and a code allows a few wrong guesses.
CREATE TABLE IF NOT EXISTS frontdesk.auth_tokens (
    id uuid PRIMARY KEY,
    created_at timestamptz NOT NULL,
    kind text NOT NULL CHECK (kind IN ('signup_code', 'password_reset')),
    token_hash varchar(64) NOT NULL UNIQUE,
    user_id uuid NOT NULL REFERENCES frontdesk.users(id) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL,
    used_at timestamptz,
    attempts integer NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_auth_tokens_user ON frontdesk.auth_tokens(user_id, kind, created_at);
GRANT SELECT, INSERT, UPDATE, DELETE ON frontdesk.auth_tokens TO recruitment_auth;
-- The platform mailbox is found by address and must never be a tenant's connected inbox.
GRANT SELECT (composio_connected_account_id) ON frontdesk.mailbox_connections TO recruitment_auth;

-- Concurrent refreshes may present the previous token for a short grace window.
ALTER TABLE frontdesk.auth_sessions
    ADD COLUMN IF NOT EXISTS previous_token_hash varchar(64),
    ADD COLUMN IF NOT EXISTS rotated_at timestamptz;
CREATE INDEX IF NOT EXISTS ix_auth_sessions_previous
    ON frontdesk.auth_sessions(previous_token_hash);

-- Attempts are limited per email and client address, and signups per client address.
ALTER TABLE frontdesk.login_attempts
    ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'login',
    ADD COLUMN IF NOT EXISTS client_hash varchar(64);
CREATE INDEX IF NOT EXISTS ix_login_attempts_client
    ON frontdesk.login_attempts(client_hash, created_at);

COMMIT;
