BEGIN;

GRANT USAGE ON SCHEMA frontdesk TO recruitment_auth;
GRANT SELECT, INSERT, UPDATE ON frontdesk.users, frontdesk.tenants,
    frontdesk.tenant_members, frontdesk.auth_sessions TO recruitment_auth;
GRANT SELECT, INSERT, DELETE ON frontdesk.login_attempts TO recruitment_auth;
GRANT INSERT ON frontdesk.audit_events TO recruitment_auth;

DO $$
DECLARE
    old_revision text;
    legacy_table text;
    legacy_tables constant text[] := ARRAY[
        'agent_preferences','alembic_version','application_progress','application_stage_events',
        'applications','auth_sessions','authoring_usage','automation_rules','automation_runs',
        'better_auth_accounts','better_auth_rate_limits','better_auth_sessions',
        'better_auth_verifications','candidate_contact_preferences','candidate_contact_revisions',
        'candidate_contacts','candidate_data_tombstones','candidate_identity_reviews',
        'candidate_notes','candidate_tags','candidates','company_alert_reads','company_alerts',
        'company_dictionary','company_email_templates','company_interviews','company_offers',
        'criterion_results','cv_uploads','document_derivatives','failed_jobs','idempotency_records',
        'interview_scorecards','job_criteria','job_criteria_versions','job_openings',
        'job_publications','job_runs','job_scoring_rubrics','login_attempts','mail_attachment_uploads',
        'mail_source_attachments','mail_source_messages','mailbox_connections','mailbox_credentials',
        'mailbox_notification_receipts','mailbox_oauth_attempts','match_runs','matching_evaluations',
        'opening_documents','opening_intake_periods','outbox_messages','outgoing_notifications',
        'public_applications','ranking_rubrics','resume_extractions','resume_files','resumes',
        'review_decisions','role_assessments','screening_events','screening_inboxes',
        'screening_messages','screening_requests','screening_settings','screening_slots',
        'screening_threads','section_rankings','talent_pool_members','talent_pools',
        'tenant_members','tenant_retention_settings','tenants','users','workspace_audit'
    ];
BEGIN
    IF to_regclass('public.alembic_version') IS NULL THEN
        IF to_regclass('public.users') IS NOT NULL THEN
            RAISE EXCEPTION 'The public recruitment schema has no recognized version';
        END IF;
        RETURN;
    END IF;

    SELECT version_num INTO old_revision FROM public.alembic_version;
    IF old_revision NOT IN ('0031_frontdesk_auth', '0032_remove_better_auth') THEN
        RAISE EXCEPTION 'Upgrade the previous Frontdesk release before consolidating its schema';
    END IF;

    IF EXISTS (SELECT 1 FROM public.candidates) OR EXISTS (SELECT 1 FROM public.job_openings)
        OR EXISTS (SELECT 1 FROM public.applications) OR EXISTS (SELECT 1 FROM public.cv_uploads)
        OR EXISTS (SELECT 1 FROM public.resume_files) THEN
        RAISE EXCEPTION 'Older recruitment records need reconciliation before the schema can be removed';
    END IF;

    IF EXISTS (
        SELECT 1 FROM public.users p JOIN frontdesk.users f ON f.id=p.id
        WHERE lower(f.email)<>lower(p.email)
    ) OR EXISTS (
        SELECT 1 FROM public.users p JOIN frontdesk.users f ON lower(f.email)=lower(p.email)
        WHERE f.id<>p.id
    ) THEN
        RAISE EXCEPTION 'Resolve conflicting user identities before migration';
    END IF;

    INSERT INTO frontdesk.users
        (id,created_at,updated_at,email,password_hash,google_subject,name,email_verified,image)
        SELECT id,created_at,updated_at,email,password_hash,google_subject,name,email_verified,image
        FROM public.users
    ON CONFLICT (id) DO UPDATE SET
        password_hash=coalesce(EXCLUDED.password_hash,frontdesk.users.password_hash),
        google_subject=coalesce(EXCLUDED.google_subject,frontdesk.users.google_subject),
        name=EXCLUDED.name,email_verified=EXCLUDED.email_verified,image=EXCLUDED.image,
        updated_at=greatest(frontdesk.users.updated_at,EXCLUDED.updated_at);

    INSERT INTO frontdesk.tenants (id,created_at,name,slug,timezone)
        SELECT id,created_at,name,'recruitment-'||id,timezone FROM public.tenants
    ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name,timezone=EXCLUDED.timezone;

    UPDATE frontdesk.tenants t SET rejected_retention_days=p.rejected_retention_days,
        candidate_retention_days=p.other_candidate_retention_days
        FROM public.tenant_retention_settings p WHERE p.tenant_id=t.id;

    INSERT INTO frontdesk.tenant_members (tenant_id,id,user_id,role,created_at)
        SELECT tenant_id,id,user_id,role,created_at FROM public.tenant_members
    ON CONFLICT (tenant_id,user_id) DO UPDATE SET role=EXCLUDED.role,active=true;

    INSERT INTO frontdesk.auth_sessions (id,created_at,user_id,token_hash,expires_at,revoked_at)
        SELECT id,created_at,user_id,token_hash,expires_at,revoked_at FROM public.auth_sessions
    ON CONFLICT (id) DO NOTHING;
    INSERT INTO frontdesk.login_attempts (id,created_at,identity_hash)
        SELECT id,created_at,identity_hash FROM public.login_attempts ON CONFLICT (id) DO NOTHING;

    FOREACH legacy_table IN ARRAY legacy_tables LOOP
        EXECUTE format('DROP TABLE IF EXISTS public.%I CASCADE', legacy_table);
    END LOOP;

    UPDATE frontdesk.tenants SET settings=settings-'legacy_tenant_id'
        WHERE settings ? 'legacy_tenant_id';
END $$;

DROP FUNCTION IF EXISTS public.actor_context(), public.add_tenant_member(uuid,uuid),
    public.bootstrap_tenant(text), public.claim_job(integer), public.claim_pilot_job(integer,uuid),
    public.company_member_directory(), public.company_role(uuid), public.dispatch_outbox(),
    public.immutable_criteria(), public.mail_notification_target(text,text),
    public.mail_oauth_target(text), public.my_memberships(uuid), public.protect_current_match(),
    public.protect_rejection(), public.public_job_catalog(uuid), public.remove_tenant_member(uuid,uuid),
    public.resolve_offer_link(text), public.schedule_mail_retention(),
    public.schedule_mailboxes(text[],integer), public.schedule_retention(),
    public.schedule_screening_poll(uuid), public.set_company_role(uuid,uuid,text),
    public.tenant_context(), public.tenant_is_member(uuid);

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
COMMIT;
