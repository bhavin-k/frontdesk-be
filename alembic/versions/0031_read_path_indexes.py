"""Indexes for the dashboard read paths: review queue, badge counts and candidate lists.

Plain CREATE INDEX: scripts/migrate.py runs every revision inside one locked transaction,
where CONCURRENTLY is not allowed. On a large production table, create these by hand with
CREATE INDEX CONCURRENTLY first; IF NOT EXISTS then makes this revision a no-op.
"""

from alembic import op

revision = "0031_read_path_indexes"
down_revision = "0030_audited_stage_decisions"
branch_labels = None
depends_on = None

INDEXES = {
    # Review queue and badge: needs_review applications, oldest first.
    "ix_applications_review": "applications(tenant_id, status, created_at, id)",
    # Candidate list lateral join: newest application per candidate.
    "ix_applications_candidate_latest": "applications(tenant_id, candidate_id, created_at DESC)",
    # Candidate list paging: newest candidates first.
    "ix_candidates_recent": "candidates(tenant_id, created_at DESC, id)",
    # Review queue and badge: open identity reviews, oldest first.
    "ix_identity_reviews_open": "candidate_identity_reviews(tenant_id, status, created_at, id)",
}


def upgrade() -> None:
    for name, target in INDEXES.items():
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {target}")


def downgrade() -> None:
    for name in reversed(INDEXES):
        op.execute(f"DROP INDEX IF EXISTS {name}")
