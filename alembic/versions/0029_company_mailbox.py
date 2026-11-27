"""One company inbox; profile once and create independent job applications."""
from alembic import op

revision = "0029_company_mailbox"
down_revision = "0028_company_email"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS(SELECT tenant_id FROM mailbox_connections
                WHERE status <> 'disconnected' GROUP BY tenant_id HAVING count(*) > 1) THEN
                RAISE EXCEPTION 'Choose one company mailbox and disconnect additional mailboxes before upgrading';
            END IF;
        END $$;
        ALTER TABLE mailbox_connections ALTER COLUMN opening_id DROP NOT NULL;
        UPDATE mailbox_connections SET opening_id=NULL;
        ALTER TABLE mailbox_connections ADD CONSTRAINT company_mailbox_no_job
            CHECK(opening_id IS NULL);
        CREATE UNIQUE INDEX uq_company_mailbox ON mailbox_connections(tenant_id)
            WHERE status <> 'disconnected';
        ALTER TABLE cv_uploads ALTER COLUMN opening_id DROP NOT NULL;
        CREATE UNIQUE INDEX uq_company_cv_file ON cv_uploads(file_id) WHERE opening_id IS NULL;
        ALTER TABLE mail_source_attachments
            DROP CONSTRAINT mail_source_attachments_tenant_id_upload_id_fkey;
        ALTER TABLE mail_source_attachments ADD CONSTRAINT mail_source_attachments_tenant_id_upload_id_fkey
            FOREIGN KEY(tenant_id,upload_id) REFERENCES cv_uploads(tenant_id,id)
                ON DELETE SET NULL (upload_id);
        CREATE TABLE mail_attachment_uploads (
            id uuid PRIMARY KEY,created_at timestamptz NOT NULL,
            tenant_id uuid NOT NULL REFERENCES tenants(id),attachment_id uuid NOT NULL,upload_id uuid NOT NULL,
            UNIQUE(tenant_id,attachment_id,upload_id),
            FOREIGN KEY(tenant_id,attachment_id) REFERENCES mail_source_attachments(tenant_id,id)
                ON DELETE CASCADE,
            FOREIGN KEY(tenant_id,upload_id) REFERENCES cv_uploads(tenant_id,id) ON DELETE CASCADE
        );
        INSERT INTO mail_attachment_uploads(id,created_at,tenant_id,attachment_id,upload_id)
            SELECT gen_random_uuid(),now(),tenant_id,id,upload_id FROM mail_source_attachments
            WHERE upload_id IS NOT NULL;
        ALTER TABLE mail_attachment_uploads ENABLE ROW LEVEL SECURITY;
        ALTER TABLE mail_attachment_uploads FORCE ROW LEVEL SECURITY;
        CREATE POLICY api_read ON mail_attachment_uploads FOR SELECT TO recruitment_api
            USING(tenant_id=tenant_context() AND tenant_is_member(tenant_id));
        CREATE POLICY worker_isolation ON mail_attachment_uploads TO recruitment_worker
            USING(tenant_id=tenant_context()) WITH CHECK(tenant_id=tenant_context());
        GRANT SELECT ON mail_attachment_uploads TO recruitment_api;
        GRANT SELECT,INSERT,DELETE ON mail_attachment_uploads TO recruitment_worker;
        CREATE INDEX ix_mail_attachment_upload ON mail_attachment_uploads(tenant_id,upload_id);
    """)


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup to preserve company-wide intake history.")
