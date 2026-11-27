"""Private INR offer links with locked response state."""

from alembic import op

revision = "0024_company_offers"
down_revision = "0023_communications_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE company_offers (
            id uuid PRIMARY KEY,created_at timestamptz NOT NULL,tenant_id uuid NOT NULL REFERENCES tenants(id),
            application_id uuid NOT NULL,title text NOT NULL,annual_salary_inr numeric(14,2) NOT NULL,
            terms text NOT NULL,status text NOT NULL CHECK(status IN ('draft','issued','accepted','declined','withdrawn')),
            revision integer NOT NULL,token_hash text UNIQUE,expires_at timestamptz NOT NULL,
            responded_at timestamptz,notification_id uuid,
            UNIQUE(tenant_id,id),
            FOREIGN KEY(tenant_id,application_id) REFERENCES applications(tenant_id,id) ON DELETE CASCADE
        );
        ALTER TABLE company_offers ENABLE ROW LEVEL SECURITY;
        ALTER TABLE company_offers FORCE ROW LEVEL SECURITY;
        CREATE POLICY api_read ON company_offers FOR SELECT TO recruitment_api
            USING(tenant_id=tenant_context() AND tenant_is_member(tenant_id));
        CREATE POLICY api_insert ON company_offers FOR INSERT TO recruitment_api
            WITH CHECK(tenant_id=tenant_context() AND company_role(tenant_id) IN ('admin','manager'));
        CREATE POLICY api_update ON company_offers FOR UPDATE TO recruitment_api
            USING(tenant_id=tenant_context() AND company_role(tenant_id) IN ('admin','manager'))
            WITH CHECK(tenant_id=tenant_context() AND company_role(tenant_id) IN ('admin','manager'));
        CREATE POLICY worker_isolation ON company_offers TO recruitment_worker
            USING(tenant_id=tenant_context()) WITH CHECK(tenant_id=tenant_context());
        GRANT SELECT,INSERT,UPDATE ON company_offers TO recruitment_api;
        GRANT SELECT,UPDATE,DELETE ON company_offers TO recruitment_worker;
        CREATE FUNCTION resolve_offer_link(token_digest text) RETURNS TABLE(tenant_id uuid,id uuid)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,public AS $$
            SELECT tenant_id,id FROM public.company_offers WHERE token_hash=token_digest
                AND status IN ('issued','accepted','declined') AND expires_at>now()
        $$;
        REVOKE ALL ON FUNCTION resolve_offer_link(text) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION resolve_offer_link(text) TO recruitment_auth;
    """)


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup to preserve offer responses.")
