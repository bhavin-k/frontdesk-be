ALTER TABLE frontdesk.call_attempts
    ADD COLUMN IF NOT EXISTS trace jsonb NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE frontdesk.screening_items
    ADD COLUMN IF NOT EXISTS grade_awards jsonb NOT NULL DEFAULT '[]'::jsonb;
