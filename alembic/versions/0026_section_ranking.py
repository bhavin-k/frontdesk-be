"""Versioned eight-section ranking, evidence snapshots and queued generation."""

from alembic import op

revision = "0026_section_ranking"
down_revision = "0025_interviews"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE ranking_rubrics (
            id uuid PRIMARY KEY,created_at timestamptz NOT NULL,
            tenant_id uuid NOT NULL REFERENCES tenants(id),opening_id uuid NOT NULL,
            version integer NOT NULL,weights json NOT NULL,
            UNIQUE(tenant_id,opening_id,version),
            FOREIGN KEY(tenant_id,opening_id) REFERENCES job_openings(tenant_id,id) ON DELETE CASCADE
        );
        CREATE TABLE section_rankings (
            id uuid PRIMARY KEY,created_at timestamptz NOT NULL,
            tenant_id uuid NOT NULL REFERENCES tenants(id),application_id uuid NOT NULL,
            snapshot json NOT NULL,input_hash text NOT NULL,state text NOT NULL,
            failure_code text,result json,input_tokens integer NOT NULL,output_tokens integer NOT NULL,
            FOREIGN KEY(tenant_id,application_id) REFERENCES applications(tenant_id,id) ON DELETE CASCADE
        );
        CREATE INDEX ix_section_rankings_application ON section_rankings(tenant_id,application_id,created_at);
    """)
    for table in ("ranking_rubrics", "section_rankings"):
        roles = (
            "'admin','manager'" if table == "ranking_rubrics" else "'admin','manager','recruiter'"
        )
        op.execute(f"""
            ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
            CREATE POLICY api_read ON {table} FOR SELECT TO recruitment_api
                USING(tenant_id=tenant_context() AND tenant_is_member(tenant_id));
            CREATE POLICY api_insert ON {table} FOR INSERT TO recruitment_api
                WITH CHECK(tenant_id=tenant_context() AND company_role(tenant_id) IN ({roles}));
            CREATE POLICY worker_isolation ON {table} TO recruitment_worker
                USING(tenant_id=tenant_context()) WITH CHECK(tenant_id=tenant_context());
            GRANT SELECT,INSERT ON {table} TO recruitment_api;
            GRANT SELECT,DELETE ON {table} TO recruitment_worker;
        """)
    op.execute("""
        GRANT UPDATE ON section_rankings TO recruitment_worker;
        CREATE OR REPLACE FUNCTION public.dispatch_outbox() RETURNS integer
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
        DECLARE item record; dispatched integer:=0;
        BEGIN
            FOR item IN SELECT * FROM public.outbox_messages
                WHERE dispatched_at IS NULL AND available_at<=now()
                ORDER BY available_at,id FOR UPDATE SKIP LOCKED LIMIT 100
            LOOP
                IF item.kind IN ('cv.uploaded','retention.settings_changed','retention.application_due',
                    'retention.upload_due','mailbox.sync','mailbox.maintain','mailbox.disconnect',
                    'mail.attachment','retention.mail_due','screening.send','screening.reply',
                    'screening.expire','screening.poll','notification.send','ranking.run') THEN
                    INSERT INTO public.job_runs(id,created_at,tenant_id,kind,aggregate_id,dedupe_key,state,attempts,available_at)
                        VALUES(gen_random_uuid(),now(),item.tenant_id,item.kind,item.aggregate_id,item.dedupe_key,'queued',0,item.available_at)
                        ON CONFLICT(dedupe_key) DO NOTHING;
                END IF;
                UPDATE public.outbox_messages SET dispatched_at=now() WHERE id=item.id;
                dispatched:=dispatched+1;
            END LOOP;
            RETURN dispatched;
        END $$;
    """)


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup to preserve ranking versions.")
