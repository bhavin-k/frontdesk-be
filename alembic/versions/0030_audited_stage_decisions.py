"""Permit explicit, audited recruiter rejection/reopening from the hiring pipeline."""

from sqlalchemy import text

from alembic import op

revision = "0030_audited_stage_decisions"
down_revision = "0029_company_mailbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    definition = connection.scalar(
        text("SELECT pg_get_functiondef('public.protect_rejection()'::regprocedure)")
    )
    marker = "IF TG_OP='UPDATE' AND OLD.status='rejected'"
    if not definition or definition.count(marker) != 1:
        raise RuntimeError("Unexpected rejection guard definition; inspect before upgrading.")
    audited_action = """
        IF TG_OP='UPDATE' AND current_user='recruitment_api' THEN
            IF public.company_role(NEW.tenant_id) IN ('admin','manager','recruiter')
                AND NEW.tenant_id=OLD.tenant_id AND NEW.candidate_id=OLD.candidate_id
                AND NEW.opening_id=OLD.opening_id
                AND NEW.current_resume_id IS NOT DISTINCT FROM OLD.current_resume_id
                AND NEW.latest_match_id IS NOT DISTINCT FROM OLD.latest_match_id
                AND NEW.latest_evaluation_id IS NOT DISTINCT FROM OLD.latest_evaluation_id
                AND NEW.lock_version=OLD.lock_version+1
                AND EXISTS (
                    SELECT 1 FROM public.application_stage_events e
                    JOIN public.application_progress p
                        ON p.tenant_id=e.tenant_id AND p.application_id=e.application_id
                    WHERE e.tenant_id=NEW.tenant_id AND e.application_id=NEW.id
                        AND e.actor_id=public.actor_context()
                        AND e.created_at>=transaction_timestamp()
                        AND p.updated_at>=transaction_timestamp() AND p.stage=e.stage
                        AND length(trim(e.reason))>=3
                        AND (
                            (OLD.status<>'rejected' AND NEW.status='rejected'
                                AND NEW.rejected_at IS NOT NULL
                                AND e.previous_stage NOT IN ('rejected','withdrawn','hired')
                                AND e.stage IN ('rejected','withdrawn'))
                            OR (OLD.status='rejected' AND NEW.status='needs_review'
                                AND NEW.rejected_at IS NULL AND e.stage='review'
                                AND e.previous_stage IN ('rejected','withdrawn'))
                        )
                ) THEN
                RETURN NEW;
            END IF;
        END IF;
        """
    connection.execute(text(definition.replace(marker, audited_action + marker, 1)))


def downgrade() -> None:
    raise RuntimeError("Restore a verified backup to preserve audited hiring decisions.")
