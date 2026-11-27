"""Explicit job publication and versioned, consented public applications."""
from alembic import op

revision = "0022_public_careers"
down_revision = "0021_company_roles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE job_publications (
            id uuid PRIMARY KEY, created_at timestamptz NOT NULL,
            tenant_id uuid NOT NULL REFERENCES tenants(id), opening_id uuid NOT NULL,
            enabled boolean NOT NULL, revision integer NOT NULL,
            consent_text text NOT NULL, questions json NOT NULL,
            UNIQUE(tenant_id,id), UNIQUE(tenant_id,opening_id),
            FOREIGN KEY(tenant_id,opening_id) REFERENCES job_openings(tenant_id,id) ON DELETE CASCADE
        );
        CREATE TABLE public_applications (
            id uuid PRIMARY KEY, created_at timestamptz NOT NULL,
            tenant_id uuid NOT NULL REFERENCES tenants(id), publication_id uuid NOT NULL,
            upload_id uuid NOT NULL, request_hash text NOT NULL, fingerprint text NOT NULL,
            name text NOT NULL, email text NOT NULL, form_revision integer NOT NULL,
            questions json NOT NULL, answers json NOT NULL, grading json NOT NULL,
            consent_text text NOT NULL, consent_at timestamptz NOT NULL, source json NOT NULL,
            UNIQUE(tenant_id,publication_id,request_hash),
            FOREIGN KEY(tenant_id,publication_id) REFERENCES job_publications(tenant_id,id) ON DELETE CASCADE,
            FOREIGN KEY(tenant_id,upload_id) REFERENCES cv_uploads(tenant_id,id) ON DELETE CASCADE
        );
        CREATE INDEX ix_public_applications_rate ON public_applications(tenant_id,publication_id,email,created_at);
    """)
    for table in ("job_publications", "public_applications"):
        op.execute(f"""
            ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
            CREATE POLICY api_isolation ON {table} TO recruitment_api
                USING(tenant_id=tenant_context() AND tenant_is_member(tenant_id))
                WITH CHECK(tenant_id=tenant_context() AND company_role(tenant_id) IN ('admin','manager'));
            CREATE POLICY worker_isolation ON {table} TO recruitment_worker
                USING(tenant_id=tenant_context()) WITH CHECK(tenant_id=tenant_context());
            GRANT SELECT,INSERT,UPDATE ON {table} TO recruitment_api;
            GRANT SELECT,INSERT,DELETE ON {table} TO recruitment_worker;
        """)
    op.execute("""
        CREATE FUNCTION public_job_catalog(target uuid DEFAULT NULL) RETURNS SETOF json
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
            SELECT json_build_object(
                'id',p.id,'tenant_id',p.tenant_id,'opening_id',o.id,'company',t.name,
                'title',o.title,'description',o.job_description,'details',o.details,
                'revision',p.revision,'questions',p.questions,'consent_text',p.consent_text,
                'created_at',p.created_at
            ) FROM public.job_publications p
            JOIN public.job_openings o ON o.id=p.opening_id AND o.tenant_id=p.tenant_id
            JOIN public.tenants t ON t.id=p.tenant_id
            WHERE p.enabled AND o.status='active' AND (target IS NULL OR p.id=target)
              AND (o.details->>'application_deadline' IS NULL OR (o.details->>'application_deadline')::timestamptz>now())
            ORDER BY p.created_at DESC LIMIT 100
        $$;
        REVOKE ALL ON FUNCTION public_job_catalog(uuid) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION public_job_catalog(uuid) TO recruitment_auth;
    """)


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup to preserve application consent history.")
