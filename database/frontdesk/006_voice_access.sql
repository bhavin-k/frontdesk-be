DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_roles WHERE rolname = 'frontdesk_voice' AND rolcanlogin
        AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'frontdesk_voice must be a restricted login role';
    END IF;
END
$$;

GRANT USAGE ON SCHEMA frontdesk TO frontdesk_voice;
GRANT SELECT ON frontdesk.tenants, frontdesk.candidates TO frontdesk_voice;
GRANT SELECT (tenant_id, id, stage) ON frontdesk.applications TO frontdesk_voice;
GRANT UPDATE (settings) ON frontdesk.tenants TO frontdesk_voice;
GRANT SELECT, UPDATE ON frontdesk.screenings, frontdesk.screening_bookings,
    frontdesk.screening_items TO frontdesk_voice;
GRANT SELECT, INSERT, UPDATE ON frontdesk.call_attempts,
    frontdesk.workflow_jobs TO frontdesk_voice;
GRANT SELECT, INSERT ON frontdesk.call_transcript_turns, frontdesk.assets TO frontdesk_voice;
