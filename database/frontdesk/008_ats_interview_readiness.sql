ALTER TABLE frontdesk.cv_matches ADD COLUMN IF NOT EXISTS depth_points numeric(5,2)
    CHECK (depth_points BETWEEN 0 AND 30);

ALTER TABLE frontdesk.question_sets ADD COLUMN IF NOT EXISTS duration_minutes smallint
    NOT NULL DEFAULT 10 CHECK (duration_minutes BETWEEN 5 AND 30);

ALTER TABLE frontdesk.applications ADD COLUMN IF NOT EXISTS automation_paused_at timestamptz;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='frontdesk_voice') THEN
        GRANT SELECT (automation_paused_at) ON frontdesk.applications TO frontdesk_voice;
    END IF;
END
$$;
