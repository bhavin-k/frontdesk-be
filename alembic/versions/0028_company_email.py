"""Reusable email templates and recorded candidate email preferences."""

from alembic import op

revision = "0028_company_email"
down_revision = "0027_ranking_automation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE company_email_templates (
            id uuid PRIMARY KEY,created_at timestamptz NOT NULL,
            tenant_id uuid NOT NULL REFERENCES tenants(id),name text NOT NULL,
            subject text NOT NULL,body text NOT NULL,revision integer NOT NULL,
            archived boolean NOT NULL
        );
        CREATE TABLE candidate_contact_preferences (
            id uuid PRIMARY KEY,created_at timestamptz NOT NULL,
            tenant_id uuid NOT NULL REFERENCES tenants(id),candidate_id uuid NOT NULL,
            email_blocked boolean NOT NULL,reason text NOT NULL,
            revision integer NOT NULL,updated_at timestamptz NOT NULL,
            UNIQUE(tenant_id,candidate_id),
            FOREIGN KEY(tenant_id,candidate_id) REFERENCES candidates(tenant_id,id)
                ON DELETE CASCADE
        );
    """)
    for table in ("company_email_templates", "candidate_contact_preferences"):
        roles = (
            "'admin','manager'"
            if table == "company_email_templates"
            else "'admin','manager','recruiter'"
        )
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
            GRANT SELECT,INSERT,UPDATE ON {table} TO recruitment_api;
            GRANT SELECT,DELETE ON {table} TO recruitment_worker;
            CREATE INDEX ix_{table}_tenant ON {table}(tenant_id,created_at);
        """)


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup to preserve recorded contact preferences.")
