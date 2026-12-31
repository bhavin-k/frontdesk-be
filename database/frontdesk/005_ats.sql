-- CVs without verified contact details can be scored before a recruiter resolves identity.
ALTER TABLE frontdesk.candidates ALTER COLUMN email DROP NOT NULL;

-- Re-adding a constraint locks and scans its table on every bootstrap, so this replaces one only
-- when its definition differs. Definitions are in PostgreSQL's normalized form; any other form
-- still works but is replaced on every run.
CREATE OR REPLACE FUNCTION pg_temp.ensure_constraint(
    target regclass, constraint_name text, definition text
) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_constraint WHERE conrelid = target AND conname = constraint_name
            AND pg_get_constraintdef(oid) = definition
    ) THEN
        EXECUTE format('ALTER TABLE %s DROP CONSTRAINT IF EXISTS %I, ADD CONSTRAINT %I %s',
            target, constraint_name, constraint_name, definition);
    END IF;
END
$$;

SELECT pg_temp.ensure_constraint('frontdesk.applications', 'applications_stage_check',
    $d$CHECK ((stage = ANY (ARRAY['review'::text, 'shortlisted'::text, 'screening'::text, 'screened'::text, 'interview'::text, 'rejected'::text, 'withdrawn'::text, 'archived'::text])))$d$);

ALTER TABLE frontdesk.call_transcript_turns ADD COLUMN IF NOT EXISTS playback_words jsonb;
SELECT pg_temp.ensure_constraint('frontdesk.workflow_jobs', 'workflow_jobs_job_type_check',
    $d$CHECK ((job_type = ANY (ARRAY['process_email'::text, 'send_email'::text, 'intake_follow_up'::text, 'index_jd'::text, 'match_cv'::text, 'match_new_jd'::text, 'booking_reminder'::text, 'screening_follow_up'::text, 'dial_attempt'::text, 'reconcile_call'::text, 'grade_screening'::text, 'align_transcript'::text])))$d$);
GRANT SELECT ON frontdesk.screenings, frontdesk.screening_bookings, frontdesk.call_attempts,
    frontdesk.call_transcript_turns, frontdesk.screening_items TO frontdesk_recruitment;
GRANT UPDATE (playback_words) ON frontdesk.call_transcript_turns TO frontdesk_recruitment;

ALTER TABLE frontdesk.job_openings ADD COLUMN IF NOT EXISTS screening_question_set_id uuid;
SELECT pg_temp.ensure_constraint('frontdesk.job_openings', 'job_openings_screening_question_set',
    'FOREIGN KEY (tenant_id, screening_question_set_id) REFERENCES frontdesk.question_sets(tenant_id, id)');
GRANT SELECT, INSERT ON frontdesk.questions, frontdesk.question_sets,
    frontdesk.question_set_items TO frontdesk_recruitment;
GRANT UPDATE (published_at) ON frontdesk.question_sets TO frontdesk_recruitment;
GRANT SELECT, INSERT, UPDATE ON frontdesk.mailbox_connections, frontdesk.email_threads,
    frontdesk.email_messages, frontdesk.screenings, frontdesk.screening_bookings,
    frontdesk.call_attempts TO frontdesk_recruitment;
GRANT INSERT ON frontdesk.screening_items TO frontdesk_recruitment;
