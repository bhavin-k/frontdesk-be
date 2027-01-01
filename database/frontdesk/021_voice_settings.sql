-- Each company picks the voice, languages and models of its screening calls and can bring its own
-- speech provider account.
BEGIN;

CREATE TABLE IF NOT EXISTS frontdesk.voice_preferences (
    tenant_id uuid PRIMARY KEY REFERENCES frontdesk.tenants (id),
    provider text NOT NULL CHECK (provider IN ('sarvam', 'openai', 'cartesia')),
    model text NOT NULL,
    voice text NOT NULL,
    voice_name text NOT NULL,
    languages text[] NOT NULL
        CHECK (languages IN (ARRAY['en-IN'], ARRAY['en-IN', 'hi-IN'])),
    listening_model text NOT NULL,
    thinking_model text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS frontdesk.voice_credentials (
    tenant_id uuid NOT NULL REFERENCES frontdesk.tenants (id),
    provider text NOT NULL CHECK (provider IN ('sarvam', 'openai', 'cartesia')),
    ciphertext text NOT NULL,
    last_four text NOT NULL,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'rejected')),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, provider)
);

-- Only the voice agent reads provider keys; the recruitment API reads the voice at booking.
REVOKE ALL ON frontdesk.voice_credentials, frontdesk.voice_preferences
    FROM frontdesk_recruitment, recruitment_auth;
GRANT SELECT ON frontdesk.voice_preferences TO frontdesk_recruitment;
GRANT SELECT, INSERT, UPDATE, DELETE
    ON frontdesk.voice_preferences, frontdesk.voice_credentials TO frontdesk_voice;

-- Links a provider key alert to the voice settings page.
ALTER TABLE frontdesk.hr_alerts ADD COLUMN IF NOT EXISTS voice_provider text;

COMMIT;
