-- Run as the shared schema owner after 003_recruitment_access.sql.
BEGIN;

GRANT SELECT (tenant_id, application_id, resume_revision_id, job_revision_id)
    ON frontdesk.screenings TO frontdesk_recruitment;

CREATE OR REPLACE FUNCTION frontdesk.delete_archived_document_links(
    target_tenant uuid,
    target_kind text,
    document_id uuid,
    expected_matches bigint,
    expected_applications bigint
) RETURNS void
LANGUAGE plpgsql STRICT SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $function$
DECLARE
    cv_revisions uuid[] := ARRAY[]::uuid[];
    jd_revisions uuid[] := ARRAY[]::uuid[];
    removed bigint;
BEGIN
    IF target_kind = 'cv' AND EXISTS (
        SELECT FROM frontdesk.assets a
        WHERE a.tenant_id = target_tenant AND a.id = document_id AND a.kind = 'cv'
          AND a.deleted_at IS NULL AND a.metadata->>'status' = 'archived'
          AND a.metadata ? 'phase2_batch' AND a.bucket = 'phase2'
    ) THEN
        SELECT coalesce(array_agg(r.id), cv_revisions) INTO cv_revisions
        FROM frontdesk.resume_revisions r
        WHERE r.tenant_id = target_tenant AND r.source_asset_id = document_id;
    ELSIF target_kind = 'jd' AND EXISTS (
        SELECT FROM frontdesk.job_openings o
        WHERE o.tenant_id = target_tenant AND o.id = document_id AND o.status = 'archived'
          AND EXISTS (SELECT FROM frontdesk.job_revisions j
                      WHERE j.tenant_id = o.tenant_id AND j.opening_id = o.id
                        AND j.extracted_data ? 'facts')
    ) THEN
        SELECT coalesce(array_agg(j.id), jd_revisions) INTO jd_revisions
        FROM frontdesk.job_revisions j
        WHERE j.tenant_id = target_tenant AND j.opening_id = document_id;
    ELSE
        RAISE EXCEPTION 'An archived Bulk Match document is required.' USING ERRCODE = '23514';
    END IF;

    IF EXISTS (
        SELECT FROM frontdesk.applications a
        WHERE a.tenant_id = target_tenant AND a.stage = 'screening'
          AND (a.resume_revision_id = ANY(cv_revisions) OR a.job_revision_id = ANY(jd_revisions))
    ) OR EXISTS (
        SELECT FROM frontdesk.screenings s
        WHERE s.tenant_id = target_tenant
          AND (s.resume_revision_id = ANY(cv_revisions) OR s.job_revision_id = ANY(jd_revisions)
            OR EXISTS (
                SELECT FROM frontdesk.applications a
                WHERE a.tenant_id = s.tenant_id AND a.id = s.application_id
                  AND (a.resume_revision_id = ANY(cv_revisions)
                       OR a.job_revision_id = ANY(jd_revisions))
            ))
    ) THEN
        RAISE EXCEPTION 'Screening history is linked to this document.' USING ERRCODE = '23514';
    END IF;

    DELETE FROM frontdesk.applications a
    WHERE a.tenant_id = target_tenant
      AND (a.resume_revision_id = ANY(cv_revisions) OR a.job_revision_id = ANY(jd_revisions));
    GET DIAGNOSTICS removed = ROW_COUNT;
    IF removed <> expected_applications THEN
        RAISE EXCEPTION 'The related applications changed.' USING ERRCODE = '23514';
    END IF;

    DELETE FROM frontdesk.cv_matches m
    WHERE m.tenant_id = target_tenant
      AND (m.resume_revision_id = ANY(cv_revisions) OR m.job_revision_id = ANY(jd_revisions));
    GET DIAGNOSTICS removed = ROW_COUNT;
    IF removed <> expected_matches THEN
        RAISE EXCEPTION 'The related matches changed.' USING ERRCODE = '23514';
    END IF;
END;
$function$;

REVOKE ALL ON FUNCTION frontdesk.delete_archived_document_links(uuid, text, uuid, bigint, bigint)
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION frontdesk.delete_archived_document_links(uuid, text, uuid, bigint, bigint)
    TO frontdesk_recruitment;

COMMIT;
