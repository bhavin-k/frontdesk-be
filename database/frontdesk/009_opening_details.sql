-- Openings become the single source of truth in the frontdesk schema.
-- Idempotent: the Docker bootstrap re-runs every file in order.
BEGIN;

ALTER TABLE frontdesk.job_openings
    ADD COLUMN IF NOT EXISTS details jsonb NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS questions jsonb NOT NULL DEFAULT '[]',
    ADD COLUMN IF NOT EXISTS edit_version integer NOT NULL DEFAULT 1;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'job_openings_details_object'
          AND conrelid = 'frontdesk.job_openings'::regclass
    ) THEN
        ALTER TABLE frontdesk.job_openings
            ADD CONSTRAINT job_openings_details_object CHECK (jsonb_typeof(details) = 'object'),
            ADD CONSTRAINT job_openings_questions_array CHECK (jsonb_typeof(questions) = 'array'),
            ADD CONSTRAINT job_openings_edit_version_positive CHECK (edit_version > 0);
    END IF;
END
$$;

ALTER TABLE frontdesk.job_openings DROP CONSTRAINT IF EXISTS job_openings_status_check;
ALTER TABLE frontdesk.job_openings ADD CONSTRAINT job_openings_status_check
    CHECK (status IN ('draft', 'open', 'paused', 'closed', 'archived'));

-- Carry the job details of openings imported from the legacy public schema.
DO $$
BEGIN
    IF to_regclass('public.job_openings') IS NOT NULL THEN
        UPDATE frontdesk.job_openings f
           SET details = p.details::jsonb,
               questions = p.questions::jsonb,
               edit_version = p.revision,
               created_at = p.created_at,
               deadline_at = nullif(p.details::jsonb ->> 'application_deadline', '')::timestamptz,
               status = CASE WHEN p.status = 'paused' AND f.status = 'closed'
                             THEN 'paused' ELSE f.status END
          FROM public.job_openings p
         WHERE p.tenant_id = f.tenant_id AND p.id = f.id
           AND f.details = '{}'::jsonb
           AND jsonb_typeof(p.details::jsonb) = 'object'
           AND jsonb_typeof(p.questions::jsonb) = 'array';
    END IF;
END
$$;

COMMIT;
