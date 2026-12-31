-- Answers the grader could not assess hold a screening for HR review instead of scoring zero.
ALTER TABLE frontdesk.screenings DROP CONSTRAINT IF EXISTS screenings_grading_status_check;
ALTER TABLE frontdesk.screenings ADD CONSTRAINT screenings_grading_status_check
    CHECK (grading_status IN ('pending', 'ready', 'needs_review', 'failed'));

-- A candidate who declines before the screening or withdraws consent keeps no transcript.
GRANT DELETE ON frontdesk.call_transcript_turns TO frontdesk_voice;
