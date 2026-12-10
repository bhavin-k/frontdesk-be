-- Frontdesk PostgreSQL schema for a fresh database namespace.
-- The existing application's public schema has its own migration history.
-- PostgreSQL 15+, pgvector 0.8+, btree_gist. Object bytes live in object storage.
BEGIN;

CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;
CREATE EXTENSION IF NOT EXISTS btree_gist WITH SCHEMA public;
CREATE SCHEMA frontdesk;
SET LOCAL search_path = frontdesk, public;

CREATE TABLE users (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email varchar(320) NOT NULL,
    name text NOT NULL DEFAULT '',
    email_verified boolean NOT NULL DEFAULT false,
    image text,
    password_hash text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX users_normalized_email ON users (lower(email));

CREATE TABLE better_auth_accounts (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    account_id text NOT NULL,
    provider_id text NOT NULL,
    password text,
    access_token text,
    refresh_token text,
    id_token text,
    access_token_expires_at timestamptz,
    refresh_token_expires_at timestamptz,
    scope text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (provider_id, account_id)
);
CREATE INDEX better_auth_accounts_user ON better_auth_accounts (user_id);

CREATE TABLE better_auth_sessions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    token text NOT NULL UNIQUE,
    expires_at timestamptz NOT NULL,
    ip_address text,
    user_agent text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX better_auth_sessions_user ON better_auth_sessions (user_id);

CREATE TABLE better_auth_verifications (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    identifier text NOT NULL,
    value text NOT NULL,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX better_auth_verifications_identifier
    ON better_auth_verifications (identifier);

CREATE TABLE better_auth_rate_limits (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    key text NOT NULL UNIQUE,
    count integer NOT NULL,
    last_request bigint NOT NULL
);

CREATE TABLE tenants (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name varchar(200) NOT NULL,
    slug text NOT NULL UNIQUE,
    timezone text NOT NULL DEFAULT 'Asia/Kolkata',
    website_url text,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    settings jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(settings) = 'object'),
    settings_version integer NOT NULL DEFAULT 1 CHECK (settings_version > 0),
    rejected_retention_days integer NOT NULL DEFAULT 7 CHECK (rejected_retention_days > 0),
    candidate_retention_days integer NOT NULL DEFAULT 30 CHECK (candidate_retention_days > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
COMMENT ON COLUMN tenants.settings IS
    'Validated config: providers (model IDs, language, voice and secret references), weekly hours, blackout dates, reminder timing, admin guidance, approved facts with source and revision, and active FRP manifest key. No provider credentials.';

CREATE TABLE tenant_members (
    tenant_id uuid NOT NULL REFERENCES tenants (id),
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES users (id),
    role text NOT NULL DEFAULT 'recruiter' CHECK (role IN ('admin', 'recruiter')),
    active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, user_id)
);
CREATE INDEX tenant_members_active_user ON tenant_members (user_id, tenant_id) WHERE active;

CREATE TABLE mailbox_connections (
    tenant_id uuid NOT NULL REFERENCES tenants (id),
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    connected_by_member_id uuid NOT NULL,
    provider text NOT NULL CHECK (provider IN ('gmail', 'outlook')),
    mailbox_address varchar(320) NOT NULL CHECK (mailbox_address = lower(btrim(mailbox_address))),
    composio_user_id text NOT NULL,
    composio_connected_account_id text UNIQUE,
    composio_trigger_id text UNIQUE,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'active', 'reconnect_required', 'disconnected')),
    is_primary boolean NOT NULL DEFAULT false,
    provider_sync_cursor text,
    verified_at timestamptz,
    last_synced_at timestamptz,
    last_error_code text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, connected_by_member_id) REFERENCES tenant_members (tenant_id, id),
    UNIQUE (tenant_id, provider, mailbox_address),
    CHECK (status <> 'active' OR
        (composio_connected_account_id IS NOT NULL AND verified_at IS NOT NULL))
);
CREATE UNIQUE INDEX mailbox_connections_primary_active
    ON mailbox_connections (tenant_id) WHERE is_primary AND status = 'active';

CREATE TABLE candidates (
    tenant_id uuid NOT NULL REFERENCES tenants (id),
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    email varchar(320) NOT NULL CHECK (email <> '' AND email = lower(btrim(email))),
    email_verified_at timestamptz,
    full_name text,
    phone_e164 text CHECK (phone_e164 ~ '^\+91[0-9]{10}$'),
    phone_confirmed_at timestamptz,
    email_opt_out_at timestamptz,
    retention_expires_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, email),
    CHECK (phone_confirmed_at IS NULL OR phone_e164 IS NOT NULL)
);
CREATE INDEX candidates_phone_review ON candidates (tenant_id, phone_e164)
    WHERE phone_e164 IS NOT NULL;

CREATE TABLE email_threads (
    tenant_id uuid NOT NULL REFERENCES tenants (id),
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    mailbox_id uuid NOT NULL,
    candidate_id uuid,
    provider_thread_id text NOT NULL,
    subject text NOT NULL DEFAULT '',
    intake_status text NOT NULL DEFAULT 'new'
        CHECK (intake_status IN (
            'new', 'ignored', 'waiting_for_details', 'identity_review',
            'ready', 'matching', 'matched', 'no_match', 'closed'
        )),
    missing_fields text[] NOT NULL DEFAULT '{}'
        CHECK (missing_fields <@ ARRAY['full_name','phone_e164','email_verification','resume']::text[]),
    follow_up_count smallint NOT NULL DEFAULT 0 CHECK (follow_up_count BETWEEN 0 AND 3),
    identity_conflict_note text,
    last_message_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, mailbox_id) REFERENCES mailbox_connections (tenant_id, id),
    FOREIGN KEY (tenant_id, candidate_id) REFERENCES candidates (tenant_id, id),
    UNIQUE (tenant_id, id, mailbox_id),
    UNIQUE (tenant_id, candidate_id, id),
    UNIQUE (tenant_id, mailbox_id, provider_thread_id)
);
CREATE INDEX email_threads_intake_queue
    ON email_threads (tenant_id, intake_status, updated_at DESC, id);
CREATE INDEX email_threads_candidate ON email_threads (tenant_id, candidate_id, updated_at DESC);

CREATE TABLE email_messages (
    tenant_id uuid NOT NULL,
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    thread_id uuid NOT NULL,
    mailbox_id uuid NOT NULL,
    direction text NOT NULL CHECK (direction IN ('inbound', 'outbound')),
    kind text NOT NULL,
    provider_message_id text,
    internet_message_id text,
    in_reply_to text,
    send_key text,
    from_address varchar(320) NOT NULL,
    to_address varchar(320) NOT NULL,
    subject text NOT NULL,
    body_text text NOT NULL,
    template_version text,
    template_data jsonb CHECK (jsonb_typeof(template_data) = 'object'),
    delivery_status text NOT NULL CHECK (delivery_status IN (
        'received', 'queued', 'sending', 'sent', 'failed', 'unknown'
    )),
    provider_error_code text,
    sent_at timestamptz,
    received_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, thread_id, mailbox_id) REFERENCES email_threads (tenant_id, id, mailbox_id),
    UNIQUE (tenant_id, mailbox_id, provider_message_id),
    UNIQUE (tenant_id, send_key),
    CHECK (
        (direction = 'inbound' AND provider_message_id IS NOT NULL AND received_at IS NOT NULL
            AND send_key IS NULL AND delivery_status = 'received')
        OR
        (direction = 'outbound' AND send_key IS NOT NULL AND delivery_status <> 'received')
    )
);
CREATE INDEX email_messages_thread_history ON email_messages (tenant_id, thread_id, created_at, id);

CREATE TABLE assets (
    tenant_id uuid NOT NULL REFERENCES tenants (id),
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    source_message_id uuid,
    kind text NOT NULL CHECK (kind IN ('cv', 'jd', 'call_recording', 'frp_manifest', 'frp_audio')),
    storage_backend text NOT NULL CHECK (storage_backend IN ('local', 'gcs')),
    bucket text NOT NULL,
    object_key text NOT NULL,
    original_filename text,
    mime_type text NOT NULL,
    byte_length bigint NOT NULL CHECK (byte_length >= 0),
    sha256 bytea NOT NULL CHECK (octet_length(sha256) = 32),
    metadata jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(metadata) = 'object'),
    retention_expires_at timestamptz,
    deleted_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, source_message_id) REFERENCES email_messages (tenant_id, id),
    UNIQUE (storage_backend, bucket, object_key)
);
CREATE INDEX assets_source_message ON assets (tenant_id, source_message_id)
    WHERE source_message_id IS NOT NULL;
CREATE INDEX assets_retention ON assets (retention_expires_at, tenant_id, id)
    WHERE deleted_at IS NULL AND retention_expires_at IS NOT NULL;
COMMENT ON COLUMN assets.metadata IS
    'Per-kind metadata, for example source content type or immutable FRP manifest details. Store object keys rather than signed URLs.';

CREATE TABLE resume_revisions (
    tenant_id uuid NOT NULL,
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    candidate_id uuid NOT NULL,
    source_message_id uuid,
    source_asset_id uuid,
    revision integer NOT NULL CHECK (revision > 0),
    extraction_status text NOT NULL DEFAULT 'pending'
        CHECK (extraction_status IN ('pending', 'ready', 'failed')),
    extractor_version text,
    extracted_data jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(extracted_data) = 'object'),
    embedding_paths text[] NOT NULL DEFAULT '{}',
    search_text text NOT NULL DEFAULT '',
    search_vector tsvector GENERATED ALWAYS AS (to_tsvector('english'::regconfig, search_text)) STORED,
    embedding vector(1536),
    embedding_model text,
    is_searchable boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    extracted_at timestamptz,
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, candidate_id) REFERENCES candidates (tenant_id, id),
    FOREIGN KEY (tenant_id, source_message_id) REFERENCES email_messages (tenant_id, id),
    FOREIGN KEY (tenant_id, source_asset_id) REFERENCES assets (tenant_id, id),
    UNIQUE (tenant_id, candidate_id, revision),
    UNIQUE (tenant_id, candidate_id, id),
    CHECK (source_message_id IS NOT NULL OR source_asset_id IS NOT NULL),
    CHECK ((embedding IS NULL) = (embedding_model IS NULL)),
    CHECK (NOT is_searchable OR extraction_status = 'ready')
);
CREATE UNIQUE INDEX resume_revisions_one_searchable
    ON resume_revisions (tenant_id, candidate_id) WHERE is_searchable;
CREATE INDEX resume_revisions_search_text ON resume_revisions USING gin (search_vector) WHERE is_searchable;
CREATE INDEX resume_revisions_embedding ON resume_revisions USING hnsw (embedding vector_cosine_ops)
    WHERE is_searchable AND embedding IS NOT NULL;
COMMENT ON COLUMN resume_revisions.extracted_data IS
    'Validated CV core plus optional nested experience, projects and achievements. Exclude contact data from search_text and the embedding.';

CREATE TABLE questions (
    tenant_id uuid NOT NULL REFERENCES tenants (id),
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    question_key uuid NOT NULL DEFAULT gen_random_uuid(),
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    authored_by_member_id uuid NOT NULL,
    category text NOT NULL CHECK (category IN ('technical', 'general')),
    prompt_text text NOT NULL CHECK (btrim(prompt_text) <> ''),
    answer_type text NOT NULL CHECK (answer_type IN ('text', 'integer', 'yes_no')),
    rubric jsonb NOT NULL CHECK (jsonb_typeof(rubric) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz,
    archived_at timestamptz,
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, authored_by_member_id) REFERENCES tenant_members (tenant_id, id),
    UNIQUE (tenant_id, question_key, version),
    CHECK (archived_at IS NULL OR published_at IS NOT NULL)
);

CREATE TABLE question_sets (
    tenant_id uuid NOT NULL REFERENCES tenants (id),
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    set_key uuid NOT NULL DEFAULT gen_random_uuid(),
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    authored_by_member_id uuid NOT NULL,
    name text NOT NULL CHECK (btrim(name) <> ''),
    description text,
    created_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz,
    archived_at timestamptz,
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, authored_by_member_id) REFERENCES tenant_members (tenant_id, id),
    UNIQUE (tenant_id, set_key, version),
    CHECK (archived_at IS NULL OR published_at IS NOT NULL)
);

CREATE TABLE question_set_items (
    tenant_id uuid NOT NULL,
    question_set_id uuid NOT NULL,
    position smallint NOT NULL CHECK (position > 0),
    question_id uuid NOT NULL,
    required boolean NOT NULL DEFAULT true,
    allow_follow_up boolean NOT NULL DEFAULT false,
    PRIMARY KEY (tenant_id, question_set_id, position),
    FOREIGN KEY (tenant_id, question_set_id) REFERENCES question_sets (tenant_id, id),
    FOREIGN KEY (tenant_id, question_id) REFERENCES questions (tenant_id, id),
    UNIQUE (tenant_id, question_set_id, question_id)
);
CREATE INDEX question_set_items_question ON question_set_items (tenant_id, question_id);

CREATE TABLE job_openings (
    tenant_id uuid NOT NULL REFERENCES tenants (id),
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    owner_member_id uuid,
    title text NOT NULL CHECK (btrim(title) <> ''),
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'open', 'closed', 'archived')),
    opened_at timestamptz,
    deadline_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, owner_member_id) REFERENCES tenant_members (tenant_id, id)
);
CREATE INDEX job_openings_catalogue ON job_openings (tenant_id, status, updated_at DESC, id);

CREATE TABLE opening_recruiters (
    tenant_id uuid NOT NULL,
    opening_id uuid NOT NULL,
    member_id uuid NOT NULL,
    assigned_by_member_id uuid NOT NULL,
    assigned_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, opening_id, member_id),
    FOREIGN KEY (tenant_id, opening_id) REFERENCES job_openings (tenant_id, id),
    FOREIGN KEY (tenant_id, member_id) REFERENCES tenant_members (tenant_id, id),
    FOREIGN KEY (tenant_id, assigned_by_member_id) REFERENCES tenant_members (tenant_id, id)
);
CREATE INDEX opening_recruiters_member ON opening_recruiters (tenant_id, member_id, opening_id);

CREATE TABLE job_revisions (
    tenant_id uuid NOT NULL,
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    opening_id uuid NOT NULL,
    source_asset_id uuid,
    question_set_id uuid,
    authored_by_member_id uuid NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    description_text text NOT NULL CHECK (btrim(description_text) <> ''),
    extracted_data jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(extracted_data) = 'object'),
    embedding_paths text[] NOT NULL DEFAULT '{}',
    search_text text NOT NULL DEFAULT '',
    search_vector tsvector GENERATED ALWAYS AS (to_tsvector('english'::regconfig, search_text)) STORED,
    embedding vector(1536),
    embedding_model text,
    extractor_version text,
    shortlist_threshold numeric(5,2) CHECK (shortlist_threshold BETWEEN 0 AND 100),
    is_searchable boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz,
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, opening_id) REFERENCES job_openings (tenant_id, id),
    FOREIGN KEY (tenant_id, source_asset_id) REFERENCES assets (tenant_id, id),
    FOREIGN KEY (tenant_id, question_set_id) REFERENCES question_sets (tenant_id, id),
    FOREIGN KEY (tenant_id, authored_by_member_id) REFERENCES tenant_members (tenant_id, id),
    UNIQUE (tenant_id, opening_id, revision),
    UNIQUE (tenant_id, opening_id, id),
    CHECK ((embedding IS NULL) = (embedding_model IS NULL)),
    CHECK (NOT is_searchable OR published_at IS NOT NULL)
);
CREATE UNIQUE INDEX job_revisions_one_searchable
    ON job_revisions (tenant_id, opening_id) WHERE is_searchable;
CREATE INDEX job_revisions_exact_attributes ON job_revisions USING gin (extracted_data jsonb_path_ops)
    WHERE is_searchable;
CREATE INDEX job_revisions_search_text ON job_revisions USING gin (search_vector) WHERE is_searchable;
CREATE INDEX job_revisions_embedding ON job_revisions USING hnsw (embedding vector_cosine_ops)
    WHERE is_searchable AND embedding IS NOT NULL;
COMMENT ON COLUMN job_revisions.extracted_data IS
    'Validated JD core and flexible role-specific sections. Use indexed JSONB @> for exact filters; selected fields contribute to search_text and embedding.';

CREATE TABLE cv_matches (
    tenant_id uuid NOT NULL,
    resume_revision_id uuid NOT NULL,
    job_revision_id uuid NOT NULL,
    status text NOT NULL CHECK (status IN ('queued', 'scored', 'needs_review', 'failed')),
    retrieval_rank smallint CHECK (retrieval_rank > 0),
    score numeric(5,2) CHECK (score BETWEEN 0 AND 100),
    reason text,
    evidence jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(evidence) = 'array'),
    rubric_version text,
    model_id text,
    prompt_version text,
    created_at timestamptz NOT NULL DEFAULT now(),
    scored_at timestamptz,
    PRIMARY KEY (tenant_id, resume_revision_id, job_revision_id),
    FOREIGN KEY (tenant_id, resume_revision_id) REFERENCES resume_revisions (tenant_id, id),
    FOREIGN KEY (tenant_id, job_revision_id) REFERENCES job_revisions (tenant_id, id),
    CHECK (status <> 'scored' OR (score IS NOT NULL AND scored_at IS NOT NULL))
);
CREATE INDEX cv_matches_by_jd ON cv_matches (tenant_id, job_revision_id, score DESC)
    WHERE status = 'scored';

CREATE TABLE applications (
    tenant_id uuid NOT NULL,
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    candidate_id uuid NOT NULL,
    opening_id uuid NOT NULL,
    resume_revision_id uuid NOT NULL,
    job_revision_id uuid NOT NULL,
    stage text NOT NULL DEFAULT 'review' CHECK (stage IN (
        'review', 'shortlisted', 'screening', 'screened', 'rejected', 'withdrawn', 'archived'
    )),
    shortlisted_by_member_id uuid,
    shortlisted_at timestamptz,
    shortlist_override_reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, candidate_id, resume_revision_id)
        REFERENCES resume_revisions (tenant_id, candidate_id, id),
    FOREIGN KEY (tenant_id, opening_id, job_revision_id)
        REFERENCES job_revisions (tenant_id, opening_id, id),
    FOREIGN KEY (tenant_id, shortlisted_by_member_id) REFERENCES tenant_members (tenant_id, id),
    UNIQUE (tenant_id, id, candidate_id, opening_id),
    CHECK ((shortlisted_at IS NULL) = (shortlisted_by_member_id IS NULL)),
    CHECK (shortlist_override_reason IS NULL OR
        (btrim(shortlist_override_reason) <> '' AND shortlisted_at IS NOT NULL))
);
CREATE UNIQUE INDEX applications_active_candidate_opening ON applications (tenant_id, candidate_id, opening_id)
    WHERE stage NOT IN ('rejected', 'withdrawn', 'archived');
CREATE INDEX applications_candidate_history ON applications (tenant_id, candidate_id, updated_at DESC);
CREATE INDEX applications_opening_queue ON applications (tenant_id, opening_id, stage, updated_at DESC);

CREATE TABLE screenings (
    tenant_id uuid NOT NULL,
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    application_id uuid NOT NULL,
    candidate_id uuid NOT NULL,
    opening_id uuid NOT NULL,
    job_revision_id uuid NOT NULL,
    resume_revision_id uuid NOT NULL,
    email_thread_id uuid NOT NULL,
    question_set_id uuid,
    status text NOT NULL DEFAULT 'invited' CHECK (status IN (
        'invited', 'booked', 'in_progress', 'awaiting_rebooking', 'completed',
        'needs_recruiter', 'cancelled', 'declined', 'expired'
    )),
    booking_token_hash bytea UNIQUE CHECK (octet_length(booking_token_hash) = 32),
    booking_token_expires_at timestamptz,
    manage_token_hash bytea UNIQUE CHECK (octet_length(manage_token_hash) = 32),
    manage_token_expires_at timestamptz,
    reschedule_count smallint NOT NULL DEFAULT 0 CHECK (reschedule_count BETWEEN 0 AND 3),
    follow_up_count smallint NOT NULL DEFAULT 0 CHECK (follow_up_count BETWEEN 0 AND 3),
    language text NOT NULL DEFAULT 'en-IN' CHECK (language IN ('en-IN', 'hi-IN')),
    settings_snapshot jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(settings_snapshot) = 'object'),
    frozen_at timestamptz,
    handoff_reason text CHECK (handoff_reason IN ('wrong_person', 'human_requested', 'delivery_unknown', 'other')),
    handoff_status text CHECK (handoff_status IN ('open', 'resolved')),
    resolved_by_member_id uuid,
    handoff_resolved_at timestamptz,
    grading_status text NOT NULL DEFAULT 'pending' CHECK (grading_status IN ('pending','ready','failed')),
    grading_model text,
    grading_prompt_version text,
    grading_revision integer NOT NULL DEFAULT 0 CHECK (grading_revision >= 0),
    overall_score numeric(5,2) CHECK (overall_score BETWEEN 0 AND 100),
    technical_score numeric(5,2) CHECK (technical_score BETWEEN 0 AND 100),
    general_score numeric(5,2) CHECK (general_score BETWEEN 0 AND 100),
    scored_count smallint NOT NULL DEFAULT 0 CHECK (scored_count >= 0),
    question_count smallint NOT NULL DEFAULT 0 CHECK (question_count >= scored_count),
    graded_at timestamptz,
    finalized_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, application_id, candidate_id, opening_id)
        REFERENCES applications (tenant_id, id, candidate_id, opening_id),
    FOREIGN KEY (tenant_id, candidate_id, resume_revision_id)
        REFERENCES resume_revisions (tenant_id, candidate_id, id),
    FOREIGN KEY (tenant_id, opening_id, job_revision_id)
        REFERENCES job_revisions (tenant_id, opening_id, id),
    FOREIGN KEY (tenant_id, candidate_id, email_thread_id)
        REFERENCES email_threads (tenant_id, candidate_id, id),
    FOREIGN KEY (tenant_id, question_set_id) REFERENCES question_sets (tenant_id, id),
    FOREIGN KEY (tenant_id, resolved_by_member_id) REFERENCES tenant_members (tenant_id, id),
    CHECK ((booking_token_hash IS NULL) = (booking_token_expires_at IS NULL)),
    CHECK ((manage_token_hash IS NULL) = (manage_token_expires_at IS NULL)),
    CHECK ((handoff_reason IS NULL) = (handoff_status IS NULL)),
    CHECK (handoff_status IS DISTINCT FROM 'resolved' OR
        (resolved_by_member_id IS NOT NULL AND handoff_resolved_at IS NOT NULL)),
    CHECK (grading_status <> 'ready' OR (grading_revision > 0 AND graded_at IS NOT NULL AND finalized_at IS NOT NULL))
);
CREATE INDEX screenings_application_history ON screenings (tenant_id, application_id, created_at DESC);
CREATE INDEX screenings_queue ON screenings (tenant_id, status, updated_at DESC);
CREATE UNIQUE INDEX screenings_one_active_application ON screenings (tenant_id, application_id)
    WHERE status IN ('invited', 'booked', 'in_progress', 'awaiting_rebooking', 'needs_recruiter');
COMMENT ON COLUMN screenings.settings_snapshot IS
    'Frozen models, voice, duration, approved facts, custom instructions, guardrail/prompt versions and FRP manifest key. Pin when first booking the screening.';

CREATE TABLE screening_bookings (
    tenant_id uuid NOT NULL,
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    screening_id uuid NOT NULL,
    booked_by_member_id uuid,
    capacity_slot smallint NOT NULL CHECK (capacity_slot > 0),
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'booked'
        CHECK (status IN ('booked', 'completed', 'cancelled', 'superseded', 'no_answer')),
    consent_notice_version text NOT NULL,
    consent_notice_text text NOT NULL,
    consent_accepted_at timestamptz,
    consent_withdrawn_at timestamptz,
    cancelled_at timestamptz,
    cancellation_reason text,
    booked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, screening_id) REFERENCES screenings (tenant_id, id),
    FOREIGN KEY (tenant_id, booked_by_member_id) REFERENCES tenant_members (tenant_id, id),
    UNIQUE (tenant_id, screening_id, id),
    CHECK (ends_at > starts_at),
    CHECK (consent_withdrawn_at IS NULL OR
        (consent_accepted_at IS NOT NULL AND consent_withdrawn_at >= consent_accepted_at)),
    EXCLUDE USING gist (
        tenant_id WITH =, capacity_slot WITH =, tstzrange(starts_at, ends_at, '[)') WITH &&
    ) WHERE (status = 'booked')
);
CREATE UNIQUE INDEX screening_bookings_active_session
    ON screening_bookings (tenant_id, screening_id) WHERE status = 'booked';
CREATE INDEX screening_bookings_calendar ON screening_bookings (tenant_id, starts_at, id)
    WHERE status = 'booked';

CREATE TABLE call_attempts (
    tenant_id uuid NOT NULL,
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    screening_id uuid NOT NULL,
    booking_id uuid NOT NULL,
    dial_key text NOT NULL,
    attempt_kind text NOT NULL CHECK (attempt_kind IN ('initial', 'no_answer_retry', 'reconnect')),
    attempt_number smallint NOT NULL CHECK (attempt_number > 0),
    to_phone_e164 text NOT NULL CHECK (to_phone_e164 ~ '^\+91[0-9]{10}$'),
    provider_request_id text,
    provider_call_id text UNIQUE,
    status text NOT NULL DEFAULT 'queued' CHECK (status IN (
        'queued', 'dial_unknown', 'ringing', 'active', 'ended', 'failed', 'cancelled'
    )),
    outcome text CHECK (outcome IN (
        'completed', 'no_answer', 'busy', 'voicemail', 'disconnected', 'declined',
        'wrong_person', 'human_requested', 'consent_withdrawn', 'timeout', 'failed'
    )),
    recording_asset_id uuid,
    dialed_at timestamptz,
    answered_at timestamptz,
    ended_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, screening_id, booking_id)
        REFERENCES screening_bookings (tenant_id, screening_id, id),
    FOREIGN KEY (tenant_id, recording_asset_id) REFERENCES assets (tenant_id, id),
    UNIQUE (tenant_id, screening_id, id),
    UNIQUE (tenant_id, dial_key),
    UNIQUE (tenant_id, booking_id, attempt_kind, attempt_number),
    CHECK (attempt_kind <> 'initial' OR attempt_number = 1),
    CHECK (attempt_kind <> 'no_answer_retry' OR attempt_number <= 4),
    CHECK (attempt_kind <> 'reconnect' OR attempt_number <= 3),
    CHECK (status <> 'ended' OR (outcome IS NOT NULL AND ended_at IS NOT NULL))
);
CREATE UNIQUE INDEX call_attempts_one_active
    ON call_attempts (tenant_id, screening_id) WHERE status IN ('dial_unknown', 'ringing', 'active');

CREATE TABLE call_transcript_turns (
    tenant_id uuid NOT NULL,
    attempt_id uuid NOT NULL,
    sequence_no integer NOT NULL CHECK (sequence_no > 0),
    speaker text NOT NULL CHECK (speaker IN ('candidate', 'agent')),
    spoken_at timestamptz NOT NULL,
    turn_text text NOT NULL,
    interrupted boolean NOT NULL DEFAULT false,
    PRIMARY KEY (tenant_id, attempt_id, sequence_no),
    FOREIGN KEY (tenant_id, attempt_id) REFERENCES call_attempts (tenant_id, id)
);

CREATE TABLE screening_items (
    tenant_id uuid NOT NULL,
    screening_id uuid NOT NULL,
    position smallint NOT NULL CHECK (position > 0),
    question_id uuid,
    prompt_text text NOT NULL CHECK (btrim(prompt_text) <> ''),
    category text NOT NULL CHECK (category IN ('technical', 'general')),
    answer_type text NOT NULL CHECK (answer_type IN ('text', 'integer', 'yes_no')),
    rubric jsonb NOT NULL CHECK (jsonb_typeof(rubric) = 'object'),
    required boolean NOT NULL DEFAULT true,
    allow_follow_up boolean NOT NULL DEFAULT false,
    answer_value jsonb,
    answer_status text NOT NULL DEFAULT 'unanswered'
        CHECK (answer_status IN ('unanswered', 'confirmed', 'needs_review')),
    answer_attempt_id uuid,
    answered_at timestamptz,
    score numeric(5,2) CHECK (score BETWEEN 0 AND 100),
    grade_reason text,
    evidence jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(evidence) = 'array'),
    PRIMARY KEY (tenant_id, screening_id, position),
    FOREIGN KEY (tenant_id, screening_id) REFERENCES screenings (tenant_id, id),
    FOREIGN KEY (tenant_id, question_id) REFERENCES questions (tenant_id, id),
    FOREIGN KEY (tenant_id, screening_id, answer_attempt_id) REFERENCES call_attempts (tenant_id, screening_id, id),
    CHECK (answer_status <> 'confirmed' OR
        (answer_attempt_id IS NOT NULL AND answered_at IS NOT NULL AND answer_value IS NOT NULL AND
            CASE answer_type
                WHEN 'text' THEN jsonb_typeof(answer_value) = 'string'
                WHEN 'integer' THEN jsonb_typeof(answer_value) = 'number'
                    AND (answer_value #>> '{}') ~ '^-?[0-9]+$'
                WHEN 'yes_no' THEN jsonb_typeof(answer_value) = 'boolean'
            END)),
    CHECK (score IS NULL OR (answer_status = 'confirmed' AND grade_reason IS NOT NULL))
);
COMMENT ON COLUMN screening_items.evidence IS
    'Validated transcript references with attempt ID, turn sequence and optional quote. Evidence must belong to the same screening.';

CREATE TABLE workflow_jobs (
    tenant_id uuid NOT NULL REFERENCES tenants (id),
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    job_type text NOT NULL CHECK (job_type IN (
        'process_email', 'send_email', 'intake_follow_up', 'index_jd', 'match_cv', 'match_new_jd',
        'booking_reminder', 'screening_follow_up', 'dial_attempt', 'reconcile_call', 'grade_screening'
    )),
    dedupe_key text NOT NULL,
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','leased','succeeded','failed','cancelled')),
    run_at timestamptz NOT NULL DEFAULT now(),
    attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    max_attempts integer NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
    lease_token uuid,
    leased_until timestamptz,
    last_error_code text,
    completed_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, dedupe_key),
    CHECK (attempt_count <= max_attempts),
    CHECK (
        (status = 'leased' AND lease_token IS NOT NULL AND leased_until IS NOT NULL)
        OR (status <> 'leased' AND lease_token IS NULL AND leased_until IS NULL)
    )
);
CREATE INDEX workflow_jobs_due ON workflow_jobs (run_at, tenant_id, id) WHERE status = 'queued';
CREATE INDEX workflow_jobs_expired_leases ON workflow_jobs (leased_until, tenant_id, id)
    WHERE status = 'leased';
COMMENT ON COLUMN workflow_jobs.payload IS
    'Versioned adapter-validated inputs with record IDs and expected versions. Candidate text, transcripts, prompts and credentials belong elsewhere.';

CREATE TABLE audit_events (
    tenant_id uuid NOT NULL REFERENCES tenants (id),
    id uuid NOT NULL DEFAULT gen_random_uuid(),
    actor_member_id uuid,
    event_type text NOT NULL,
    target_type text NOT NULL,
    target_id uuid NOT NULL,
    reason text,
    before_data jsonb,
    after_data jsonb,
    occurred_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, actor_member_id) REFERENCES tenant_members (tenant_id, id)
);
CREATE INDEX audit_events_target_history
    ON audit_events (tenant_id, target_type, target_id, occurred_at DESC, id);

CREATE FUNCTION guard_published_prompt_content() RETURNS trigger
LANGUAGE plpgsql SET search_path = frontdesk, pg_temp AS $$
BEGIN
    IF OLD.published_at IS NOT NULL THEN
        IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'Published % revisions must be archived', TG_TABLE_NAME USING ERRCODE = '23514';
        END IF;
        IF (to_jsonb(NEW) - 'archived_at') IS DISTINCT FROM (to_jsonb(OLD) - 'archived_at') THEN
            RAISE EXCEPTION 'Published % revisions are immutable', TG_TABLE_NAME USING ERRCODE = '23514';
        END IF;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER questions_frozen BEFORE UPDATE OR DELETE ON questions
    FOR EACH ROW EXECUTE FUNCTION guard_published_prompt_content();
CREATE TRIGGER question_sets_frozen BEFORE UPDATE OR DELETE ON question_sets
    FOR EACH ROW EXECUTE FUNCTION guard_published_prompt_content();

CREATE FUNCTION guard_question_set_items() RETURNS trigger
LANGUAGE plpgsql SET search_path = frontdesk, pg_temp AS $$
DECLARE
    owner_tenant uuid;
    owner_set uuid;
    publication timestamptz;
BEGIN
    IF TG_OP = 'UPDATE' AND
       (OLD.tenant_id, OLD.question_set_id) IS DISTINCT FROM (NEW.tenant_id, NEW.question_set_id) THEN
        RAISE EXCEPTION 'Move a draft item with delete and insert' USING ERRCODE = '23514';
    END IF;

    IF TG_OP = 'DELETE' THEN
        owner_tenant := OLD.tenant_id;
        owner_set := OLD.question_set_id;
    ELSE
        owner_tenant := NEW.tenant_id;
        owner_set := NEW.question_set_id;
    END IF;

    SELECT published_at INTO publication FROM question_sets
        WHERE tenant_id = owner_tenant AND id = owner_set FOR UPDATE;
    IF publication IS NOT NULL THEN
        RAISE EXCEPTION 'Published question sets cannot change items' USING ERRCODE = '23514';
    END IF;

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER question_set_items_frozen BEFORE INSERT OR UPDATE OR DELETE ON question_set_items
    FOR EACH ROW EXECUTE FUNCTION guard_question_set_items();

CREATE FUNCTION validate_question_set_publication() RETURNS trigger
LANGUAGE plpgsql SET search_path = frontdesk, pg_temp AS $$
BEGIN
    IF NEW.published_at IS NOT NULL AND (TG_OP = 'INSERT' OR OLD.published_at IS NULL) THEN
        IF NOT EXISTS (
            SELECT 1 FROM question_set_items
            WHERE tenant_id = NEW.tenant_id AND question_set_id = NEW.id
        ) OR EXISTS (
            SELECT 1 FROM question_set_items AS item
                JOIN questions AS q ON (q.tenant_id, q.id) = (item.tenant_id, item.question_id)
            WHERE (item.tenant_id, item.question_set_id) = (NEW.tenant_id, NEW.id)
                AND (q.published_at IS NULL OR q.archived_at IS NOT NULL)
        ) THEN
            RAISE EXCEPTION 'A published set needs at least one item and all questions published and active'
                USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER question_sets_require_published_items BEFORE INSERT OR UPDATE OF published_at ON question_sets
    FOR EACH ROW EXECUTE FUNCTION validate_question_set_publication();

CREATE FUNCTION guard_screening_snapshot() RETURNS trigger
LANGUAGE plpgsql SET search_path = frontdesk, pg_temp AS $$
BEGIN
    IF OLD.frozen_at IS NOT NULL THEN
        IF (NEW.application_id, NEW.candidate_id, NEW.opening_id, NEW.job_revision_id, NEW.resume_revision_id,
            NEW.question_set_id, NEW.language, NEW.settings_snapshot, NEW.frozen_at, NEW.question_count)
           IS DISTINCT FROM
           (OLD.application_id, OLD.candidate_id, OLD.opening_id, OLD.job_revision_id, OLD.resume_revision_id,
            OLD.question_set_id, OLD.language, OLD.settings_snapshot, OLD.frozen_at, OLD.question_count) THEN
            RAISE EXCEPTION 'The screening snapshot is frozen' USING ERRCODE = '23514';
        END IF;
    ELSIF NEW.frozen_at IS NOT NULL THEN
        IF NEW.question_set_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM question_sets WHERE (tenant_id, id) = (NEW.tenant_id, NEW.question_set_id)
                AND published_at IS NOT NULL AND archived_at IS NULL
        ) THEN
            RAISE EXCEPTION 'A screening needs a published question set' USING ERRCODE = '23514';
        END IF;

        SELECT count(*) INTO NEW.question_count FROM screening_items
            WHERE (tenant_id, screening_id) = (NEW.tenant_id, NEW.id);
        IF NEW.question_count = 0 THEN
            RAISE EXCEPTION 'A screening must have questions before freezing' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER screening_snapshot_frozen BEFORE UPDATE ON screenings
    FOR EACH ROW EXECUTE FUNCTION guard_screening_snapshot();

CREATE FUNCTION guard_screening_item() RETURNS trigger
LANGUAGE plpgsql SET search_path = frontdesk, pg_temp AS $$
DECLARE
    frozen timestamptz;
BEGIN
    IF TG_OP = 'UPDATE' AND (OLD.tenant_id, OLD.screening_id) IS DISTINCT FROM (NEW.tenant_id, NEW.screening_id) THEN
        RAISE EXCEPTION 'A question item cannot move across screenings' USING ERRCODE = '23514';
    END IF;
    SELECT frozen_at INTO frozen FROM screenings
        WHERE (tenant_id, id) = (NEW.tenant_id, NEW.screening_id) FOR UPDATE;
    IF frozen IS NOT NULL THEN
        IF TG_OP = 'INSERT' THEN
            RAISE EXCEPTION 'A frozen screening cannot add question items' USING ERRCODE = '23514';
        END IF;
        IF (NEW.position, NEW.question_id, NEW.prompt_text, NEW.category, NEW.answer_type,
            NEW.rubric, NEW.required, NEW.allow_follow_up) IS DISTINCT FROM
           (OLD.position, OLD.question_id, OLD.prompt_text, OLD.category, OLD.answer_type,
            OLD.rubric, OLD.required, OLD.allow_follow_up) THEN
            RAISE EXCEPTION 'A frozen screening question cannot change' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER screening_items_snapshot_frozen BEFORE INSERT OR UPDATE ON screening_items
    FOR EACH ROW EXECUTE FUNCTION guard_screening_item();

CREATE FUNCTION require_consent_for_dial() RETURNS trigger
LANGUAGE plpgsql SET search_path = frontdesk, pg_temp AS $$
BEGIN
    IF NEW.status = 'dial_unknown' AND (TG_OP = 'INSERT' OR OLD.status = 'queued') THEN
        PERFORM 1 FROM screening_bookings AS booking
            JOIN screenings AS screening
                ON (screening.tenant_id, screening.id) = (booking.tenant_id, booking.screening_id)
            WHERE (booking.tenant_id, booking.screening_id, booking.id) =
                  (NEW.tenant_id, NEW.screening_id, NEW.booking_id)
              AND booking.status = 'booked'
              AND booking.consent_accepted_at IS NOT NULL
              AND booking.consent_withdrawn_at IS NULL
              AND screening.frozen_at IS NOT NULL
            FOR UPDATE OF booking;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Dial requires an active consented booking and a frozen screening'
                USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER call_attempts_require_consent BEFORE INSERT OR UPDATE OF status ON call_attempts
    FOR EACH ROW EXECUTE FUNCTION require_consent_for_dial();

COMMIT;
