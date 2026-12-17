ALTER TABLE frontdesk.job_openings
    ADD COLUMN IF NOT EXISTS screening_information_fields text[] NOT NULL DEFAULT '{}';

ALTER TABLE frontdesk.screenings
    ADD COLUMN IF NOT EXISTS information_pending text[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS information_answers jsonb NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS information_prepared boolean NOT NULL DEFAULT true;
