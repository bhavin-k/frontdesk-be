-- A candidate who asks for another time is not redialled and gets a rebooking email.
ALTER TABLE frontdesk.call_attempts DROP CONSTRAINT IF EXISTS call_attempts_outcome_check;
ALTER TABLE frontdesk.call_attempts ADD CONSTRAINT call_attempts_outcome_check CHECK (outcome IN (
    'completed', 'no_answer', 'busy', 'voicemail', 'callback_requested', 'disconnected',
    'declined', 'wrong_person', 'human_requested', 'consent_withdrawn', 'timeout', 'failed'
));

-- Calls that cannot be placed go to a recruiter with an HR alert. The standalone voice
-- database has no HR inbox, so the grant applies only where the table exists.
DO $$
BEGIN
    IF to_regclass('frontdesk.hr_alerts') IS NOT NULL THEN
        GRANT INSERT ON frontdesk.hr_alerts TO frontdesk_voice;
    END IF;
END
$$;
