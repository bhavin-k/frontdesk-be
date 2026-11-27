"""Internal interview scheduling, immutable scorecards and preferences."""

from alembic import op

revision = "0025_interviews"
down_revision = "0024_company_offers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE company_interviews (
            id uuid PRIMARY KEY, created_at timestamptz NOT NULL,
            tenant_id uuid NOT NULL REFERENCES tenants(id), application_id uuid NOT NULL,
            interviewer_id uuid NOT NULL REFERENCES users(id), starts_at timestamptz NOT NULL,
            ends_at timestamptz NOT NULL CHECK(ends_at>starts_at),
            mode text NOT NULL CHECK(mode IN ('onsite','phone','video')), location text NOT NULL,
            questions json NOT NULL, status text NOT NULL
                CHECK(status IN ('scheduled','completed','cancelled','no_show')),
            revision integer NOT NULL, UNIQUE(tenant_id,id),
            FOREIGN KEY(tenant_id,application_id) REFERENCES applications(tenant_id,id) ON DELETE CASCADE
        );
        CREATE TABLE interview_scorecards (
            id uuid PRIMARY KEY,created_at timestamptz NOT NULL,
            tenant_id uuid NOT NULL REFERENCES tenants(id),interview_id uuid NOT NULL,
            author_id uuid NOT NULL REFERENCES users(id),criteria json NOT NULL,
            recommendation text NOT NULL,summary text NOT NULL,
            UNIQUE(tenant_id,interview_id,author_id),
            FOREIGN KEY(tenant_id,interview_id) REFERENCES company_interviews(tenant_id,id) ON DELETE CASCADE
        );
        CREATE TABLE agent_preferences (
            id uuid PRIMARY KEY,created_at timestamptz NOT NULL,
            tenant_id uuid NOT NULL UNIQUE REFERENCES tenants(id),
            preferences json NOT NULL,revision integer NOT NULL
        );
        CREATE INDEX ix_interviews_schedule ON company_interviews(tenant_id,starts_at,ends_at);
        CREATE FUNCTION company_member_directory() RETURNS TABLE(user_id uuid, role text, name text, email text)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
            SELECT m.user_id,m.role::text,u.name::text,u.email::text
            FROM public.tenant_members m JOIN public.users u ON u.id=m.user_id
            WHERE m.tenant_id=public.tenant_context() AND public.tenant_is_member(m.tenant_id)
            ORDER BY u.name,m.user_id LIMIT 1000
        $$;
        REVOKE ALL ON FUNCTION company_member_directory() FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION company_member_directory() TO recruitment_api;
    """)
    for table in ("company_interviews", "interview_scorecards", "agent_preferences"):
        roles = (
            "'admin','manager'" if table == "agent_preferences" else "'admin','manager','recruiter'"
        )
        grants = "SELECT,INSERT" if table == "interview_scorecards" else "SELECT,INSERT,UPDATE"
        op.execute(f"""
            ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
            CREATE POLICY api_read ON {table} FOR SELECT TO recruitment_api
                USING(tenant_id=tenant_context() AND tenant_is_member(tenant_id));
            CREATE POLICY api_insert ON {table} FOR INSERT TO recruitment_api
                WITH CHECK(tenant_id=tenant_context() AND company_role(tenant_id) IN ({roles}));
            CREATE POLICY api_update ON {table} FOR UPDATE TO recruitment_api
                USING(tenant_id=tenant_context() AND company_role(tenant_id) IN ({roles}))
                WITH CHECK(tenant_id=tenant_context() AND company_role(tenant_id) IN ({roles}));
            CREATE POLICY worker_isolation ON {table} TO recruitment_worker
                USING(tenant_id=tenant_context()) WITH CHECK(tenant_id=tenant_context());
            GRANT {grants} ON {table} TO recruitment_api;
            GRANT SELECT,DELETE ON {table} TO recruitment_worker;
        """)


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup to preserve interview records.")
