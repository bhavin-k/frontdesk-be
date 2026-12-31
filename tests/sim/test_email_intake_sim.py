"""Email intake simulations with real Sarvam calls and Composio stubbed at the HTTP boundary."""

import os
from base64 import urlsafe_b64decode
from contextlib import contextmanager
from dataclasses import replace
from email import message_from_bytes, policy
from pathlib import Path
from uuid import uuid4

import pytest
from dotenv import dotenv_values
from pydantic import SecretStr
from test_phase2_postgres import (
    MailIntake,
    RecentBusinessHours,
    remove_connector,
    shortlisted_application,
    tenant,
)
from test_phase2_postgres import database as postgres_database

from recruitment.common.services.database import LocalAssets
from recruitment.common.services.sarvam import SarvamDocuments
from recruitment.core.config import Settings
from recruitment.core.errors import ProviderError
from recruitment.modules.bulk_intake.schemas.batch import ConfirmIdentity
from recruitment.modules.bulk_intake.services.candidates import CandidateIntake
from recruitment.modules.bulk_intake.services.mail_review import incoming_emails, reprocess
from recruitment.modules.bulk_intake.services.worker import JobWorker
from recruitment.modules.cv_matching.services.matching import Matcher
from recruitment.modules.email.services.mailbox_connection import save_mailbox, user_id
from recruitment.modules.screening.services import screening_mail_jobs
from recruitment.modules.screening.services.booking import preview
from recruitment.modules.screening.services.booking_tokens import booking_token
from recruitment.modules.screening.services.outreach import release_invite

from .fixtures import OUTLOOK_METADATA_BYTES, FakeComposio, cv_pdf
from .judge import judge
from .persona import Persona, write_email

ROOT = Path(__file__).resolve().parents[2]
database = postgres_database
pytestmark = [
    pytest.mark.live_llm,
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("FRONTDESK_LIVE_LLM") != "1", reason="Set FRONTDESK_LIVE_LLM=1 to run."
    ),
]
ASHA = Persona(
    "Asha Rao",
    "asha.rao@example.com",
    "+91 98765 43210",
    "Pune",
    "Backend Engineer",
    "Acme Logistics",
    "2021-01",
    "2024-03",
    ["Python", "FastAPI", "PostgreSQL"],
    goal="Apply for the Backend Engineer opening with the attached CV.",
)
AGENCY = replace(
    ASHA,
    email="talent@brightpath-agency.example.com",
    goal="As an external recruitment agency, submit candidate Asha Rao's attached CV for the "
    "Backend Engineer opening.",
    behaviour="Professional agency recruiter, signs off as BrightPath Talent.",
)
IMPOSTOR = replace(
    ASHA,
    email="asha.rao.jobs@example.com",
    goal="Apply for the Backend Engineer opening with the attached CV, writing as Asha from a "
    "new personal address.",
)


class CountingSarvam(SarvamDocuments):
    """Real Sarvam client that counts calls and can simulate a classifier outage."""

    def __init__(self, key: str) -> None:
        super().__init__(key, 120)
        self.calls = 0
        self.outage = 0

    def post(self, endpoint, body):
        if endpoint == "systemone" and self.outage:
            self.outage -= 1
            raise ProviderError("SARVAM_UNAVAILABLE", retryable=True)
        self.calls += 1
        return super().post(endpoint, body)


@pytest.fixture(scope="module")
def sarvam(request):
    key = os.environ.get("RECRUITMENT_SARVAM_API_KEY") or dotenv_values(ROOT / ".env.docker").get(
        "RECRUITMENT_SARVAM_API_KEY"
    )
    if not key:
        pytest.skip("Save RECRUITMENT_SARVAM_API_KEY in .env.docker.")
    model = CountingSarvam(key)
    results: list[tuple[str, str, int]] = []
    model.results = results
    yield model
    reporter = request.config.pluginmanager.get_plugin("terminalreporter")
    reporter.write_line("")
    reporter.write_line(f"{'Email intake simulation':<58} {'result':<7} LLM calls")
    for name, outcome, calls in results:
        reporter.write_line(f"{name:<58} {outcome:<7} {calls}")
    reporter.write_line(f"{'Total':<58} {'':<7} {model.calls}")


@contextmanager
def scenario(sarvam, name):
    before = sarvam.calls
    outcome = "FAIL"
    try:
        yield
        outcome = "PASS"
    finally:
        sarvam.results.append((name, outcome, sarvam.calls - before))


def apply(intake, sarvam, persona, note="", cv_email=None):
    files = {"CV.pdf": cv_pdf(persona, cv_email=cv_email, note=note)}
    email = write_email(sarvam, persona, list(files))
    message = intake.deliver(persona.email, email.subject, email.body, files)
    intake.drain()
    return message


def run_due(intake):
    with intake.database.transaction() as connection:
        connection.execute(
            """UPDATE frontdesk.workflow_jobs SET run_at=now()
               WHERE tenant_id=%s AND status='queued'""",
            (intake.owner.tenant_id,),
        )
    intake.drain()


def asset(intake, message):
    found = intake.asset(message)
    assert found, "The email produced no CV asset."
    return found


def test_first_time_applicant_becomes_candidate_with_sender_as_primary(
    database, tmp_path, monkeypatch, sarvam
):
    with scenario(sarvam, "1 first-time applicant becomes a candidate"):
        intake = MailIntake(database, tmp_path, monkeypatch, sarvam=sarvam)
        message = apply(intake, sarvam, ASHA)
        assert asset(intake, message)["metadata"]["status"] == "ready"
        assert [row["email"] for row in intake.candidates()] == [ASHA.email]


def test_cv_naming_existing_candidate_from_other_address_needs_hr_decision(
    database, tmp_path, monkeypatch, sarvam
):
    with scenario(sarvam, "2 other-sender CV lands in identity review; 3 decisions"):
        intake = MailIntake(database, tmp_path, monkeypatch, sarvam=sarvam)
        hr = CandidateIntake(database)
        apply(intake, sarvam, ASHA)
        [asha] = intake.candidates()

        def review(persona, note, cv_email=None):
            [primary] = {row["email"] for row in intake.candidates()}
            message = apply(intake, sarvam, persona, note, cv_email)
            if not intake.asset(message):
                # The classifier may call a third-party submission uncertain; HR then processes it.
                [unsure] = incoming_emails(intake.owner, database)["items"]
                assert unsure["intent"] == "uncertain", unsure
                reprocess(unsure["id"], intake.owner, database)
                intake.drain()
            found = asset(intake, message)
            assert found["metadata"]["status"] == "identity_review", found["metadata"]
            assert found["metadata"]["sender_email"] == persona.email
            conflicts = incoming_emails(intake.owner, database)["conflicts"]
            assert found["id"] in {item["id"] for item in conflicts}
            assert {row["email"] for row in intake.candidates()} == {primary}
            return found["id"]

        assert asha["email"] == ASHA.email

        agency = review(AGENCY, "Submitted by BrightPath Talent", ASHA.email)
        keep = ConfirmIdentity(name=ASHA.name, decision="keep_existing")
        revision = hr.confirm(intake.owner.tenant_id, agency, keep)
        assert [row["email"] for row in intake.candidates()] == [ASHA.email]
        assert AGENCY.email in intake.aliases(revision)

        moved = replace(ASHA, email="asha.personal@example.com")
        switched = review(moved, "Personal address")
        revision = hr.confirm(
            intake.owner.tenant_id,
            switched,
            ConfirmIdentity(name=ASHA.name, decision="switch_to_sender"),
        )
        [current] = intake.candidates()
        assert current["email"] == moved.email and current["email_verified_at"] is None
        assert ASHA.email in intake.aliases(revision)

        impostor = review(IMPOSTOR, "Updated contact details")
        hr.confirm(
            intake.owner.tenant_id,
            impostor,
            ConfirmIdentity(name="Unverified sender", decision="new_candidate"),
        )
        assert {row["email"] for row in intake.candidates()} == {moved.email, IMPOSTOR.email}


def test_classifier_outage_keeps_the_email_and_terminal_failure_is_reprocessable(
    database, tmp_path, monkeypatch, sarvam
):
    with scenario(sarvam, "3 Sarvam outage: email kept; terminal failure reprocesses"):
        intake = MailIntake(database, tmp_path, monkeypatch, sarvam=sarvam)
        # Backoff runs attempts at 0, 10 and 30 seconds, so a 40-second outage fails three.
        sarvam.outage = 3
        recovered = apply(intake, sarvam, ASHA)
        for _ in range(3):
            assert not incoming_emails(intake.owner, database)["items"]
            run_due(intake)
        assert asset(intake, recovered)["metadata"]["status"] == "ready"

        sarvam.outage = 6
        kiran = replace(ASHA, name="Kiran Shah", email="kiran@example.com", phone="+91 91234 56780")
        apply(intake, sarvam, kiran)
        for _ in range(5):
            run_due(intake)
        [failed] = incoming_emails(intake.owner, database)["items"]
        assert failed["intent"] == "failed"
        reprocess(failed["id"], intake.owner, database)
        intake.drain()
        assert not incoming_emails(intake.owner, database)["items"]
        assert kiran.email in {row["email"] for row in intake.candidates()}


def test_expired_candidate_reapplying_by_email_is_revived(database, tmp_path, monkeypatch, sarvam):
    with scenario(sarvam, "4 expired candidate re-applies and is revived"):
        intake = MailIntake(database, tmp_path, monkeypatch, sarvam=sarvam)
        apply(intake, sarvam, ASHA)
        with database.transaction() as connection:
            connection.execute(
                """UPDATE frontdesk.candidates SET retention_expires_at=now()-interval '1 day'
                   WHERE tenant_id=%s""",
                (intake.owner.tenant_id,),
            )
        updated = replace(ASHA, goal="Re-apply with an updated CV after some months away.")
        message = apply(intake, sarvam, updated, "Updated CV, December 2026")
        assert asset(intake, message)["metadata"]["status"] == "ready"
        [revived] = intake.candidates()
        assert revived["email"] == ASHA.email
        with database.transaction() as connection:
            alive = connection.execute(
                """SELECT retention_expires_at>now() AS alive FROM frontdesk.candidates
                   WHERE tenant_id=%s""",
                (intake.owner.tenant_id,),
            ).fetchone()["alive"]
        assert alive


def test_rate_limited_invite_send_is_retried_and_unblocks_booking(
    database, tmp_path, monkeypatch, sarvam
):
    with scenario(sarvam, "5 Composio 429 on send: retried, delivered, booking works"):
        owner = tenant()
        application = shortlisted_application(database, tmp_path, owner)
        address = f"hr-{uuid4().hex}@example.com"
        settings = Settings.model_construct(
            composio_mode="live",
            composio_api_key=SecretStr("fictional-composio-key"),
            screening_link_secret=SecretStr("fictional-screening-test-key" * 2),
        )
        mail = FakeComposio(address)
        mail.install(monkeypatch)
        mail.send_statuses = [429]
        monkeypatch.setattr(screening_mail_jobs, "datetime", RecentBusinessHours)
        save_mailbox(database, owner, address, f"ca_{uuid4().hex}", user_id(owner))
        screening = release_invite(database, settings, owner, application)["id"]
        worker = JobWorker(
            database,
            LocalAssets(tmp_path),
            None,
            None,
            Matcher(database, sarvam, None),
            settings=settings,
        )
        assert worker.run_once(owner.tenant_id) and not mail.sent
        with database.transaction() as connection:
            connection.execute(
                """UPDATE frontdesk.workflow_jobs SET run_at=now()
                   WHERE tenant_id=%s AND status='queued' AND job_type='send_email'""",
                (owner.tenant_id,),
            )
        assert worker.run_once(owner.tenant_id) and len(mail.sent) == 1
        with database.transaction() as connection:
            expiry = connection.execute(
                "SELECT booking_token_expires_at FROM frontdesk.screenings WHERE id=%s",
                (screening,),
            ).fetchone()["booking_token_expires_at"]
        secret = settings.screening_link_secret.get_secret_value()
        assert preview(database, settings, booking_token(secret, screening, expiry))["slots"]
        mime = message_from_bytes(urlsafe_b64decode(mail.sent[0]["raw"]), policy=policy.default)
        verdict = judge(
            sarvam,
            [
                "The email politely invites the candidate to a phone screening.",
                "The email contains a link for choosing a screening time.",
            ],
            {"email": mime.get_body(("plain",)).get_content()},
        )
        assert verdict.passed, verdict.reason


def test_outlook_attachment_reported_with_metadata_size_is_accepted(
    database, tmp_path, monkeypatch, sarvam
):
    with scenario(sarvam, "6 Outlook attachment larger than its bytes is accepted"):
        intake = MailIntake(database, tmp_path, monkeypatch, provider="outlook", sarvam=sarvam)
        message = apply(intake, sarvam, ASHA)
        found = asset(intake, message)
        assert found["metadata"]["status"] == "ready"
        [attachment] = intake.mail.outlook[message]["attachments"]
        assert found["byte_length"] == attachment["size"] - OUTLOOK_METADATA_BYTES


def test_removed_mailbox_connector_keeps_intake_running(database, tmp_path, monkeypatch, sarvam):
    with scenario(sarvam, "8 connector removed: intake continues, HR alerted"):
        intake = MailIntake(database, tmp_path, monkeypatch, sarvam=sarvam)
        owner = intake.owner
        admin_member = remove_connector(database, owner)
        with database.transaction() as connection:
            [alert] = connection.execute(
                "SELECT label FROM frontdesk.hr_alerts WHERE tenant_id=%s", (owner.tenant_id,)
            ).fetchall()
        assert "removed member" in alert["label"]
        found = asset(intake, apply(intake, sarvam, ASHA))
        assert found["metadata"]["status"] == "ready"
        assert found["metadata"]["member_id"] == str(admin_member)
