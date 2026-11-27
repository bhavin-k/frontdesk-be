"""Scoped ranking rules, execution history and per-user alert receipts."""

from alembic import op

revision = "0027_ranking_automation"
down_revision = "0026_section_ranking"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE section_rankings ADD CONSTRAINT uq_ranking_tenant_id UNIQUE(tenant_id,id);
        CREATE TABLE automation_rules (
            id uuid PRIMARY KEY,created_at timestamptz NOT NULL,
            tenant_id uuid NOT NULL REFERENCES tenants(id),name text NOT NULL,
            opening_id uuid NOT NULL,minimum_score integer NOT NULL CHECK(minimum_score BETWEEN 0 AND 100),
            action text NOT NULL CHECK(action IN ('review_alert','add_to_pool')),pool_id uuid,
            enabled boolean NOT NULL,revision integer NOT NULL,UNIQUE(tenant_id,id),
            FOREIGN KEY(tenant_id,opening_id) REFERENCES job_openings(tenant_id,id) ON DELETE CASCADE,
            FOREIGN KEY(tenant_id,pool_id) REFERENCES talent_pools(tenant_id,id),
            CHECK((action='add_to_pool' AND pool_id IS NOT NULL) OR (action='review_alert' AND pool_id IS NULL))
        );
        CREATE TABLE automation_runs (
            id uuid PRIMARY KEY,created_at timestamptz NOT NULL,tenant_id uuid NOT NULL REFERENCES tenants(id),
            rule_id uuid NOT NULL,ranking_id uuid NOT NULL,
            application_id uuid NOT NULL,rule_snapshot json NOT NULL,outcome text NOT NULL,reason text NOT NULL,
            UNIQUE(tenant_id,rule_id,ranking_id),
            FOREIGN KEY(tenant_id,rule_id) REFERENCES automation_rules(tenant_id,id) ON DELETE CASCADE,
            FOREIGN KEY(tenant_id,ranking_id) REFERENCES section_rankings(tenant_id,id) ON DELETE CASCADE,
            FOREIGN KEY(tenant_id,application_id) REFERENCES applications(tenant_id,id) ON DELETE CASCADE
        );
        CREATE TABLE company_alerts (
            id uuid PRIMARY KEY,created_at timestamptz NOT NULL,tenant_id uuid NOT NULL REFERENCES tenants(id),
            application_id uuid NOT NULL,title text NOT NULL,body text NOT NULL,UNIQUE(tenant_id,id),
            FOREIGN KEY(tenant_id,application_id) REFERENCES applications(tenant_id,id) ON DELETE CASCADE
        );
        CREATE TABLE company_alert_reads (
            id uuid PRIMARY KEY,created_at timestamptz NOT NULL,tenant_id uuid NOT NULL REFERENCES tenants(id),
            alert_id uuid NOT NULL,user_id uuid NOT NULL REFERENCES users(id),
            UNIQUE(tenant_id,alert_id,user_id),
            FOREIGN KEY(tenant_id,alert_id) REFERENCES company_alerts(tenant_id,id) ON DELETE CASCADE
        );
        GRANT INSERT ON talent_pool_members TO recruitment_worker;
    """)
    for table in ("automation_rules", "automation_runs", "company_alerts", "company_alert_reads"):
        read_condition = " AND user_id=actor_context()" if table == "company_alert_reads" else ""
        op.execute(f"""
            ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
            CREATE POLICY api_read ON {table} FOR SELECT TO recruitment_api
                USING(tenant_id=tenant_context() AND tenant_is_member(tenant_id){read_condition});
            CREATE POLICY worker_isolation ON {table} TO recruitment_worker
                USING(tenant_id=tenant_context()) WITH CHECK(tenant_id=tenant_context());
            GRANT SELECT ON {table} TO recruitment_api;
            GRANT SELECT,INSERT,DELETE ON {table} TO recruitment_worker;
        """)
    op.execute("""
        CREATE POLICY api_insert ON automation_rules FOR INSERT TO recruitment_api
            WITH CHECK(tenant_id=tenant_context() AND company_role(tenant_id) IN ('admin','manager'));
        CREATE POLICY api_update ON automation_rules FOR UPDATE TO recruitment_api
            USING(tenant_id=tenant_context() AND company_role(tenant_id) IN ('admin','manager'))
            WITH CHECK(tenant_id=tenant_context() AND company_role(tenant_id) IN ('admin','manager'));
        GRANT INSERT,UPDATE ON automation_rules TO recruitment_api;
        CREATE POLICY api_insert ON company_alert_reads FOR INSERT TO recruitment_api
            WITH CHECK(tenant_id=tenant_context() AND tenant_is_member(tenant_id) AND user_id=actor_context());
        GRANT INSERT ON company_alert_reads TO recruitment_api;
    """)


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup to preserve automation history.")
