"""Durable SMTP notifications and recorded authoring model usage."""
from alembic import op

revision = "0023_communications_usage"
down_revision = "0022_public_careers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE outgoing_notifications (
            id uuid PRIMARY KEY,created_at timestamptz NOT NULL,tenant_id uuid NOT NULL REFERENCES tenants(id),
            application_id uuid,recipient text NOT NULL,subject text NOT NULL,body text NOT NULL,
            state text NOT NULL,error_code text,sent_at timestamptz,
            FOREIGN KEY(tenant_id,application_id) REFERENCES applications(tenant_id,id) ON DELETE CASCADE
        );
        CREATE TABLE authoring_usage (
            id uuid PRIMARY KEY,created_at timestamptz NOT NULL,tenant_id uuid NOT NULL REFERENCES tenants(id),
            actor_id uuid NOT NULL REFERENCES users(id),kind text NOT NULL,model text NOT NULL,
            input_tokens integer NOT NULL,output_tokens integer NOT NULL,result json NOT NULL
        );
    """)
    for table in ("outgoing_notifications", "authoring_usage"):
        op.execute(f"""
            ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
            CREATE POLICY api_isolation ON {table} TO recruitment_api
                USING(tenant_id=tenant_context() AND tenant_is_member(tenant_id))
                WITH CHECK(tenant_id=tenant_context() AND company_role(tenant_id) IN ('admin','manager','recruiter'));
            CREATE POLICY worker_isolation ON {table} TO recruitment_worker
                USING(tenant_id=tenant_context()) WITH CHECK(tenant_id=tenant_context());
            GRANT SELECT,INSERT ON {table} TO recruitment_api;
            GRANT SELECT,INSERT,UPDATE,DELETE ON {table} TO recruitment_worker;
            CREATE INDEX ix_{table}_tenant_created ON {table}(tenant_id,created_at);
        """)
    op.execute("""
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
                    'screening.expire','screening.poll','notification.send') THEN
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
    raise RuntimeError("Restore a verified backup to retain notification history.")
