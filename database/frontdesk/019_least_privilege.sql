-- The recruitment role reads only the identity columns its queries use and never writes the
-- sign-in tables: the auth role creates users, workspaces and memberships. Re-runnable, and it
-- runs after 003 on every bootstrap, so it also narrows the grants 003 gives.
BEGIN;
REVOKE ALL ON frontdesk.users, frontdesk.tenants, frontdesk.tenant_members
    FROM frontdesk_recruitment;
GRANT SELECT (id, name, email) ON frontdesk.users TO frontdesk_recruitment;
GRANT SELECT (id, name, timezone, status, settings, candidate_retention_days)
    ON frontdesk.tenants TO frontdesk_recruitment;
GRANT SELECT (tenant_id, id, user_id, role, active, created_at)
    ON frontdesk.tenant_members TO frontdesk_recruitment;
COMMIT;
