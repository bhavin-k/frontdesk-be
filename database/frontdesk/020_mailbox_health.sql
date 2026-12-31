BEGIN;

-- Shared Outlook mailboxes used to be told apart by having a sync cursor. Personal Outlook
-- inboxes now get one too, so the flag is stored. The backfill runs only when the column is
-- first added, before any personal inbox has a cursor.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'frontdesk' AND table_name = 'mailbox_connections'
          AND column_name = 'shared'
    ) THEN
        ALTER TABLE frontdesk.mailbox_connections
            ADD COLUMN shared boolean NOT NULL DEFAULT false;
        UPDATE frontdesk.mailbox_connections SET shared = true
        WHERE provider = 'outlook' AND provider_sync_cursor IS NOT NULL;
    END IF;
END $$;

-- A 401/403 that Composio does not confirm as an expired connection is only trusted once it
-- has lasted a while, so one temporary rejection cannot switch an inbox off.
ALTER TABLE frontdesk.mailbox_connections
    ADD COLUMN IF NOT EXISTS auth_failed_since timestamptz;

-- Links an inbox alert to its mailbox so a reconnect clears it.
ALTER TABLE frontdesk.hr_alerts ADD COLUMN IF NOT EXISTS mailbox_id uuid;
CREATE INDEX IF NOT EXISTS hr_alerts_open_mailbox ON frontdesk.hr_alerts (tenant_id, mailbox_id)
    WHERE mailbox_id IS NOT NULL AND resolved_at IS NULL;
-- Removing a member raises an alert for each inbox they connected.
GRANT SELECT (id) ON frontdesk.mailbox_connections TO recruitment_auth;

COMMIT;
