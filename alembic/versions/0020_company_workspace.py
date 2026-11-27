"""Company pipeline, notes, pools, dictionaries and append-only audit."""

from alembic import op

revision = "0020_company_workspace"
down_revision = "0019_independent_applications"
branch_labels = None
depends_on = None

TABLES = (
    "application_progress",
    "application_stage_events",
    "candidate_notes",
    "candidate_tags",
    "talent_pools",
    "talent_pool_members",
    "company_dictionary",
    "workspace_audit",
)


def upgrade() -> None:
    # Explicit migration DDL remains stable when ORM models evolve.
    prefix = "id uuid PRIMARY KEY, created_at timestamptz NOT NULL, tenant_id uuid NOT NULL REFERENCES tenants(id),"
    definitions = {
        "application_progress": """application_id uuid NOT NULL, stage text NOT NULL,
            revision integer NOT NULL CHECK(revision > 0), updated_at timestamptz NOT NULL,
            UNIQUE(tenant_id, application_id),
            CHECK(stage IN ('review','shortlisted','screening','interview','offer','hired','rejected','withdrawn')),
            FOREIGN KEY(tenant_id,application_id) REFERENCES applications(tenant_id,id) ON DELETE CASCADE""",
        "application_stage_events": """application_id uuid NOT NULL, actor_id uuid NOT NULL REFERENCES users(id),
            previous_stage text NOT NULL, stage text NOT NULL, reason text NOT NULL,
            FOREIGN KEY(tenant_id,application_id) REFERENCES applications(tenant_id,id) ON DELETE CASCADE""",
        "candidate_notes": """candidate_id uuid NOT NULL, author_id uuid NOT NULL REFERENCES users(id), body text NOT NULL,
            FOREIGN KEY(tenant_id,candidate_id) REFERENCES candidates(tenant_id,id) ON DELETE CASCADE""",
        "candidate_tags": """candidate_id uuid NOT NULL, tags json NOT NULL, revision integer NOT NULL,
            UNIQUE(tenant_id,candidate_id),
            FOREIGN KEY(tenant_id,candidate_id) REFERENCES candidates(tenant_id,id) ON DELETE CASCADE""",
        "talent_pools": """name text NOT NULL, description text NOT NULL, archived boolean NOT NULL,
            revision integer NOT NULL, UNIQUE(tenant_id,id), UNIQUE(tenant_id,name)""",
        "talent_pool_members": """pool_id uuid NOT NULL, candidate_id uuid NOT NULL,
            UNIQUE(tenant_id,pool_id,candidate_id),
            FOREIGN KEY(tenant_id,pool_id) REFERENCES talent_pools(tenant_id,id) ON DELETE CASCADE,
            FOREIGN KEY(tenant_id,candidate_id) REFERENCES candidates(tenant_id,id) ON DELETE CASCADE""",
        "company_dictionary": """category text NOT NULL, label text NOT NULL, archived boolean NOT NULL,
            UNIQUE(tenant_id,category,label)""",
        "workspace_audit": """actor_id uuid NOT NULL REFERENCES users(id), action text NOT NULL,
            subject_id uuid NOT NULL, details json NOT NULL""",
    }
    for table, definition in definitions.items():
        op.execute(f"CREATE TABLE {table} ({prefix} {definition})")
        op.execute(f"CREATE INDEX ix_{table}_tenant_created ON {table}(tenant_id,created_at)")
        op.execute(f"""
            ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
            CREATE POLICY api_isolation ON {table} TO recruitment_api
              USING (tenant_id=tenant_context() AND tenant_is_member(tenant_id))
              WITH CHECK (tenant_id=tenant_context() AND tenant_is_member(tenant_id));
            CREATE POLICY worker_isolation ON {table} TO recruitment_worker
              USING (tenant_id=tenant_context()) WITH CHECK (tenant_id=tenant_context());
        """)
        mutable = table not in {"application_stage_events", "workspace_audit", "candidate_notes"}
        grants = "SELECT, INSERT, UPDATE, DELETE" if mutable else "SELECT, INSERT"
        op.execute(f"GRANT {grants} ON {table} TO recruitment_api")
        op.execute(f"GRANT SELECT, DELETE ON {table} TO recruitment_worker")


def downgrade() -> None:
    raise RuntimeError("Restore the pre-upgrade backup to preserve hiring history.")
