-- The initial call and up to four callbacks share one booking budget.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_constraint
               WHERE conrelid='frontdesk.call_attempts'::regclass
                 AND conname='call_attempts_check2'
                 AND pg_get_constraintdef(oid) LIKE '%reconnect%attempt_number%<= 3%') THEN
        ALTER TABLE frontdesk.call_attempts DROP CONSTRAINT call_attempts_check2,
            ADD CONSTRAINT reconnect_attempt_limit
                CHECK (attempt_kind <> 'reconnect' OR attempt_number <= 4);
    END IF;
END $$;
