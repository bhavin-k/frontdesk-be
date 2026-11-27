"""Keep applications independent across jobs and safely share resume files."""

from alembic import op

revision = "0019_independent_applications"
down_revision = "0018_consistent_scoring"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        DROP INDEX uq_active_application;
        CREATE UNIQUE INDEX uq_active_application
            ON applications(tenant_id, candidate_id, opening_id)
            WHERE rejected_at IS NULL;
        ALTER TABLE cv_uploads DROP CONSTRAINT cv_uploads_file_id_key;
        ALTER TABLE cv_uploads ADD CONSTRAINT cv_uploads_file_id_opening_id_key
            UNIQUE(file_id, opening_id);
    """)


def downgrade() -> None:
    raise RuntimeError(
        "Independent applications cannot be collapsed without losing job history. "
        "Restore a verified pre-upgrade backup to roll back."
    )
