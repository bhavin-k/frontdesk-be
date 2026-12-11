-- Run in the existing local database as the schema owner.
-- Set the restricted login password interactively with \password frontdesk_recruitment.
BEGIN;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'frontdesk_recruitment') THEN
        CREATE ROLE frontdesk_recruitment LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
    ELSIF EXISTS (
        SELECT 1 FROM pg_roles WHERE rolname = 'frontdesk_recruitment'
        AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'frontdesk_recruitment must be a restricted role';
    END IF;
END
$$;
GRANT USAGE ON SCHEMA frontdesk TO frontdesk_recruitment;
GRANT SELECT, INSERT ON frontdesk.users, frontdesk.tenants,
    frontdesk.tenant_members, frontdesk.audit_events TO frontdesk_recruitment;
GRANT SELECT, INSERT, UPDATE ON frontdesk.candidates, frontdesk.assets,
    frontdesk.resume_revisions, frontdesk.job_openings, frontdesk.job_revisions,
    frontdesk.cv_matches, frontdesk.applications, frontdesk.workflow_jobs TO frontdesk_recruitment;
COMMIT;
