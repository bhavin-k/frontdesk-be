-- Administrators invite people by email. Members are administrators or recruiters.
BEGIN;

-- Only when the role check differs, so a re-run does not lock and scan the table.
DO $$
BEGIN
    IF EXISTS (
        SELECT FROM pg_constraint
        WHERE conrelid = 'frontdesk.tenant_members'::regclass
            AND conname = 'tenant_members_role_check'
            AND pg_get_constraintdef(oid) LIKE '%viewer%'
    ) THEN
        ALTER TABLE frontdesk.tenant_members DROP CONSTRAINT tenant_members_role_check;
        -- A read-only member must not gain edit rights, so an administrator invites them again.
        UPDATE frontdesk.tenant_members SET active = false WHERE role = 'viewer';
        UPDATE frontdesk.tenant_members SET role = 'recruiter' WHERE role IN ('manager', 'viewer');
        ALTER TABLE frontdesk.tenant_members ADD CONSTRAINT tenant_members_role_check
            CHECK (role IN ('admin', 'recruiter'));
    END IF;
END
$$;

-- An invite is claimed by signing in with its verified email, so it holds no secret. Joined and
-- cancelled invites stay as history, and inviting the same address again reopens its row.
CREATE TABLE IF NOT EXISTS frontdesk.member_invites (
    id uuid PRIMARY KEY,
    created_at timestamptz NOT NULL,
    tenant_id uuid NOT NULL REFERENCES frontdesk.tenants (id),
    email text NOT NULL,
    role text NOT NULL CHECK (role IN ('admin', 'recruiter')),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'joined', 'cancelled')),
    sent_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    UNIQUE (tenant_id, email)
);
CREATE INDEX IF NOT EXISTS ix_member_invites_email ON frontdesk.member_invites (email);
GRANT SELECT, INSERT, UPDATE ON frontdesk.member_invites TO recruitment_auth;

COMMIT;
