-- CVs without verified contact details can be scored before a recruiter resolves identity.
ALTER TABLE frontdesk.candidates ALTER COLUMN email DROP NOT NULL;

ALTER TABLE frontdesk.applications DROP CONSTRAINT IF EXISTS applications_stage_check;
ALTER TABLE frontdesk.applications ADD CONSTRAINT applications_stage_check CHECK (stage IN (
    'review', 'shortlisted', 'screening', 'screened', 'interview', 'rejected', 'withdrawn', 'archived'
));

ALTER TABLE frontdesk.call_transcript_turns ADD COLUMN IF NOT EXISTS playback_words jsonb;
ALTER TABLE frontdesk.workflow_jobs DROP CONSTRAINT IF EXISTS workflow_jobs_job_type_check;
ALTER TABLE frontdesk.workflow_jobs ADD CONSTRAINT workflow_jobs_job_type_check CHECK (job_type IN (
    'process_email', 'send_email', 'intake_follow_up', 'index_jd', 'match_cv', 'match_new_jd',
    'booking_reminder', 'screening_follow_up', 'dial_attempt', 'reconcile_call', 'grade_screening',
    'align_transcript'
));
GRANT SELECT ON frontdesk.screenings, frontdesk.screening_bookings, frontdesk.call_attempts,
    frontdesk.call_transcript_turns, frontdesk.screening_items TO frontdesk_recruitment;
GRANT UPDATE (playback_words) ON frontdesk.call_transcript_turns TO frontdesk_recruitment;

ALTER TABLE frontdesk.job_openings ADD COLUMN IF NOT EXISTS screening_question_set_id uuid;
ALTER TABLE frontdesk.job_openings DROP CONSTRAINT IF EXISTS job_openings_screening_question_set;
ALTER TABLE frontdesk.job_openings ADD CONSTRAINT job_openings_screening_question_set
    FOREIGN KEY (tenant_id, screening_question_set_id) REFERENCES frontdesk.question_sets (tenant_id,id);
GRANT SELECT, INSERT ON frontdesk.questions, frontdesk.question_sets,
    frontdesk.question_set_items TO frontdesk_recruitment;
GRANT UPDATE (published_at) ON frontdesk.question_sets TO frontdesk_recruitment;
GRANT SELECT, INSERT, UPDATE ON frontdesk.mailbox_connections, frontdesk.email_threads,
    frontdesk.email_messages, frontdesk.screenings, frontdesk.screening_bookings,
    frontdesk.call_attempts TO frontdesk_recruitment;
GRANT INSERT ON frontdesk.screening_items TO frontdesk_recruitment;
