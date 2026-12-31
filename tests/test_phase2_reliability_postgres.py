"""Failed grades can be retried and stale booking links expire."""

from datetime import UTC, timedelta
from uuid import UUID, uuid4

import pytest
from test_phase2_postgres import (
    Decisions,
    Documents,
    Embeddings,
    RecentBusinessHours,
    database,
    missed_four_calls,
    tenant,
)

from recruitment.common.services.database import LocalAssets
from recruitment.core.errors import AppError, ProviderError
from recruitment.modules.bulk_intake.schemas.batch import ConfirmIdentity, CreateBatch, FileInput
from recruitment.modules.bulk_intake.services.batches import BulkIntake
from recruitment.modules.bulk_intake.services.candidates import CandidateIntake
from recruitment.modules.bulk_intake.services.worker import JobWorker
from recruitment.modules.cv_matching.schemas.assessment import MatchGrade
from recruitment.modules.cv_matching.services.matching import Matcher
from recruitment.modules.cv_matching.services.rematch import request_rematch
from recruitment.modules.hr_review.schemas.decision import DecideMatch
from recruitment.modules.hr_review.services.review import HRReview
from recruitment.modules.jd_indexing.services.publication import JobIndex
from recruitment.modules.screening.services import screening_mail_jobs
from recruitment.modules.screening.services.screening_mail_jobs import (
    MailDeferred,
    ScreeningMailJobs,
)

pytestmark = pytest.mark.integration
__all__ = ["database"]
ACCEPT = DecideMatch(decision="accept", reason="Documented API work.")


class FlakyGrades(Decisions):
    failing = True

    def generate(self, result, instruction, content, **options):
        if result is MatchGrade and self.failing:
            raise ProviderError("SARVAM_INVALID_OUTPUT", retryable=True)
        return super().generate(result, instruction, content, **options)


def drain(database, worker, owner):
    """Run every job, skipping retry backoff, until the queue is empty."""
    for _ in range(4):
        with database.transaction() as connection:
            connection.execute(
                """UPDATE frontdesk.workflow_jobs SET run_at=now()
                   WHERE tenant_id=%s AND status='queued'""",
                (owner.tenant_id,),
            )
        while worker.run_once(owner.tenant_id):
            pass


def failed_grade(database, tmp_path, owner, model, documents=None):
    storage = LocalAssets(tmp_path)
    intake = BulkIntake(database, storage)
    worker = JobWorker(
        database,
        storage,
        documents or Documents(),
        Embeddings(),
        Matcher(database, model, Embeddings()),
    )

    def upload(kind):
        batch = intake.create(
            owner, CreateBatch(id=uuid4(), kind=kind, files=[FileInput(name=f"{kind}.pdf", size=4)])
        )
        file = UUID(batch["files"][0]["id"])
        intake.upload(owner, batch["id"], file, b"test")
        drain(database, worker, owner)
        return file, intake.details(owner.tenant_id, file)

    _, jd = upload("jd")
    JobIndex(database).publish(owner.tenant_id, UUID(jd["opening_id"]), UUID(jd["revision_id"]))
    file, _ = upload("cv")
    cv = CandidateIntake(database).confirm(
        owner.tenant_id, file, ConfirmIdentity(name="Fictional CV", email="fictional@example.com")
    )
    drain(database, worker, owner)
    return intake, worker, file, cv, UUID(jd["revision_id"])


class HourLater(RecentBusinessHours):
    @classmethod
    def now(cls, tz=None):
        return super().now(tz) + timedelta(hours=1)


def match_status(database, owner, cv, jd):
    with database.transaction() as connection:
        return connection.execute(
            """SELECT status,reason FROM frontdesk.cv_matches
               WHERE tenant_id=%s AND resume_revision_id=%s AND job_revision_id=%s""",
            (owner.tenant_id, cv, jd),
        ).fetchone()


def test_failed_grade_is_retried_from_the_file_and_can_be_shortlisted(database, tmp_path):
    owner, model = tenant(), FlakyGrades(None, 1)
    intake, worker, file, cv, jd = failed_grade(database, tmp_path, owner, model)
    assert match_status(database, owner, cv, jd) == {
        "status": "failed",
        "reason": "SARVAM_INVALID_OUTPUT",
    }
    failed = intake.details(owner.tenant_id, file)
    assert (failed["status"], failed["code"], failed["retryable"]) == (
        "ready",
        "PARTIAL_GRADING_FAILURE",
        True,
    )
    reviews = HRReview(database)
    with pytest.raises(AppError, match="unavailable"):
        reviews.decide(owner, cv, jd, ACCEPT)

    model.failing = False
    retried = intake.retry(owner.tenant_id, file)
    assert (retried["status"], retried["code"], retried["retryable"]) == ("matching", None, False)
    drain(database, worker, owner)
    assert match_status(database, owner, cv, jd)["status"] == "scored"
    done = intake.details(owner.tenant_id, file)
    assert (done["status"], done["code"], done["retryable"]) == ("ready", None, False)
    assert reviews.details(owner.tenant_id, cv, jd)["actionable"]
    assert reviews.decide(owner, cv, jd, ACCEPT)["after_data"]["application_id"]


def test_rematch_regrades_failed_pairs_but_not_archived_ones(database, tmp_path):
    owner, model = tenant(), FlakyGrades(None, 1)
    intake, worker, file, cv, jd = failed_grade(database, tmp_path, owner, model)
    model.failing = False
    with database.transaction() as connection:
        connection.execute(
            """UPDATE frontdesk.cv_matches SET reason='Archived before grading.'
               WHERE tenant_id=%s AND resume_revision_id=%s""",
            (owner.tenant_id, cv),
        )
        request_rematch(connection, owner, cv, uuid4())
    drain(database, worker, owner)
    assert match_status(database, owner, cv, jd)["status"] == "failed"

    with database.transaction() as connection:
        connection.execute(
            """UPDATE frontdesk.cv_matches SET reason='SARVAM_INVALID_OUTPUT'
               WHERE tenant_id=%s AND resume_revision_id=%s""",
            (owner.tenant_id, cv),
        )
        request_rematch(connection, owner, cv, uuid4())
    drain(database, worker, owner)
    assert match_status(database, owner, cv, jd) == {
        "status": "scored",
        "reason": "Documented backend work.",
    }
    done = intake.details(owner.tenant_id, file)
    assert (done["code"], done["retryable"]) == (None, False)


def test_reissued_booking_link_expires_a_screening_awaiting_rebooking(
    database, tmp_path, monkeypatch
):
    owner, _, settings, screening, *_ = missed_four_calls(database, tmp_path, monkeypatch)

    def state():
        with database.transaction() as connection:
            return connection.execute(
                """SELECT status,booking_token_expires_at FROM frontdesk.screenings
                   WHERE tenant_id=%s AND id=%s""",
                (owner.tenant_id, screening),
            ).fetchone()

    def expiry_timers():
        with database.transaction() as connection:
            rows = connection.execute(
                """SELECT payload->>'kind' AS kind,run_at FROM frontdesk.workflow_jobs
                   WHERE tenant_id=%s AND payload->>'action'='screening_timer'
                     AND payload->>'kind' LIKE 'invite_expiry:%%' AND status='queued'""",
                (owner.tenant_id,),
            ).fetchall()
        return {row["kind"]: row["run_at"] for row in rows}

    current = state()
    assert current["status"] == "awaiting_rebooking"
    expiry = current["booking_token_expires_at"]
    kind = f"invite_expiry:{int(expiry.timestamp())}"
    assert expiry_timers()[kind] == expiry

    mail = ScreeningMailJobs(database, settings)
    later = expiry + timedelta(days=2)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE frontdesk.screenings SET booking_token_expires_at=%s WHERE id=%s",
            (later, screening),
        )
    with pytest.raises(MailDeferred) as early:
        mail.timer(owner.tenant_id, screening, kind)
    assert early.value.seconds >= timedelta(days=2).total_seconds()
    assert state()["status"] == "awaiting_rebooking"

    lapsed = RecentBusinessHours.now(UTC) - timedelta(minutes=1)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE frontdesk.screenings SET booking_token_expires_at=%s WHERE id=%s",
            (lapsed, screening),
        )
    mail.timer(owner.tenant_id, screening, kind)
    assert state()["status"] == "expired"


def test_sent_rebook_link_schedules_its_own_expiry(database, tmp_path, monkeypatch):
    owner, _, settings, screening, booking, *_ = missed_four_calls(database, tmp_path, monkeypatch)
    with database.transaction() as connection:
        first = connection.execute(
            "SELECT booking_token_expires_at FROM frontdesk.screenings WHERE id=%s", (screening,)
        ).fetchone()["booking_token_expires_at"]
        # Live pacing waits a minute after the invite went out.
        connection.execute(
            """UPDATE frontdesk.email_messages SET sent_at=sent_at-interval '1 hour'
               WHERE tenant_id=%s AND sent_at IS NOT NULL""",
            (owner.tenant_id,),
        )
    # Send an hour later so the reissued link has a different expiry from the first one.
    monkeypatch.setattr(screening_mail_jobs, "datetime", HourLater)
    worker = JobWorker(
        database,
        LocalAssets(tmp_path),
        Documents(),
        Embeddings(),
        Matcher(database, Decisions(None, 1), Embeddings()),
        settings=settings,
    )
    while worker.run_once(owner.tenant_id):
        pass
    with database.transaction() as connection:
        sent = connection.execute(
            """SELECT m.delivery_status,s.booking_token_expires_at
               FROM frontdesk.email_messages m JOIN frontdesk.screenings s
                 ON (s.tenant_id,s.email_thread_id)=(m.tenant_id,m.thread_id)
               WHERE m.tenant_id=%s AND m.kind=%s""",
            (owner.tenant_id, f"rebook:{booking['id']}"),
        ).fetchone()
        timer = connection.execute(
            "SELECT run_at FROM frontdesk.workflow_jobs WHERE tenant_id=%s AND dedupe_key=%s",
            (
                owner.tenant_id,
                f"phase2:invite_expiry:{int(sent['booking_token_expires_at'].timestamp())}:"
                f"{screening}",
            ),
        ).fetchone()
    assert sent["delivery_status"] == "sent"
    assert sent["booking_token_expires_at"] > first
    assert timer == {"run_at": sent["booking_token_expires_at"]}
