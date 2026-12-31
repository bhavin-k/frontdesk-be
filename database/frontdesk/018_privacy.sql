-- A withdrawal matched only by sender address waits for HR, because a From header can be forged.
ALTER TABLE frontdesk.hr_alerts
    ADD COLUMN IF NOT EXISTS action text CHECK (action IN ('confirm_withdrawal', 'confirm_opt_out')),
    ADD COLUMN IF NOT EXISTS screening_id uuid,
    ADD COLUMN IF NOT EXISTS resolution text CHECK (resolution IN ('confirmed', 'dismissed')),
    ADD COLUMN IF NOT EXISTS resolved_by_member_id uuid,
    ADD COLUMN IF NOT EXISTS resolved_at timestamptz;
GRANT UPDATE (resolution, resolved_by_member_id, resolved_at) ON frontdesk.hr_alerts
    TO frontdesk_recruitment;

-- Consent withdrawal and the retention purge erase call transcripts and call evidence.
ALTER TABLE frontdesk.candidates ADD COLUMN IF NOT EXISTS redacted_at timestamptz;
CREATE INDEX IF NOT EXISTS candidates_retention_due ON frontdesk.candidates (retention_expires_at)
    WHERE redacted_at IS NULL AND retention_expires_at IS NOT NULL;
GRANT DELETE ON frontdesk.call_transcript_turns TO frontdesk_recruitment;
GRANT UPDATE (evidence) ON frontdesk.screening_items TO frontdesk_recruitment;
