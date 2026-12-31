"""Forged withdrawals, call-consent withdrawal, emailed CV deletion and the retention purge."""

import os
from datetime import timedelta
from uuid import uuid4

import psycopg
import pytest
from pydantic import SecretStr
from sim.fixtures import FakeComposio
from test_phase2_postgres import (
    Decisions,
    Documents,
    Embeddings,
    MailIntake,
    RecentBusinessHours,
    shortlisted_application,
    tenant,
)
from test_phase2_postgres import database as postgres_database

from recruitment.common.services.database import LocalAssets
from recruitment.common.services.sarvam import SarvamDocuments
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.ats.schemas.pipeline import AlertDecision
from recruitment.modules.ats.services.desk import inbox, resolve_alert
from recruitment.modules.bulk_intake.models.archive import document, impact
from recruitment.modules.bulk_intake.schemas.archive import DeleteConfirmation
from recruitment.modules.bulk_intake.services.archive import archive, request_deletion
from recruitment.modules.bulk_intake.services.worker import JobWorker
from recruitment.modules.cv_matching.services.matching import Matcher
from recruitment.modules.email.services.mailbox_connection import save_mailbox, user_id
from recruitment.modules.retention.services.purge import RetentionPurge, redact_candidate
from recruitment.modules.screening.schemas.outreach import BookScreening
from recruitment.modules.screening.services import screening_mail_jobs
from recruitment.modules.screening.services.booking import book, preview
from recruitment.modules.screening.services.booking_tokens import booking_token
from recruitment.modules.screening.services.consent import (
    consent_state,
    withdraw_by_candidate,
    withdraw_by_hr,
)
from recruitment.modules.screening.services.reply_graph import (
    ReplyDecision,
    handle_reply,
    record_screening_reply,
)
from recruitment.modules.screening.services.screening_result import screening_result, transcript

database = postgres_database
pytestmark = pytest.mark.integration


class Intent(SarvamDocuments):
    """Classify every reply with one fixed intent."""

    def __init__(self, intent):
        super().__init__(None, 1)
        self.intent = intent

    def generate(self, result, instruction, content, **options):
        assert result is ReplyDecision
        return ReplyDecision(intent=self.intent)


class Invited:
    """One candidate with a sent screening invitation in a fictional Gmail inbox."""

    def __init__(self, database, tmp_path, monkeypatch):
        self.database, self.owner = database, tenant()
        self.application = shortlisted_application(database, tmp_path, self.owner)
        self.settings = Settings.model_construct(
            composio_mode="live",
            composio_api_key=SecretStr("fictional-composio-key"),
            screening_link_secret=SecretStr("fictional-screening-test-key" * 2),
        )
        address = f"hr-{uuid4().hex}@example.com"
        FakeComposio(address).install(monkeypatch)
        monkeypatch.setattr(screening_mail_jobs, "datetime", RecentBusinessHours)
        save_mailbox(database, self.owner, address, f"ca_{uuid4().hex}", user_id(self.owner))
        from recruitment.modules.screening.services.outreach import release_invite

        self.screening = release_invite(database, self.settings, self.owner, self.application)["id"]
        self.storage = LocalAssets(tmp_path)
        self.worker = JobWorker(
            database,
            self.storage,
            Documents(),
            Embeddings(),
            Matcher(database, Decisions(None, 1), Embeddings()),
            settings=self.settings,
        )
        assert self.worker.run_once(self.owner.tenant_id)
        self.thread = self.row(
            """SELECT t.provider_thread_id,t.mailbox_id,c.email,s.booking_token_expires_at
               FROM frontdesk.screenings s JOIN frontdesk.email_threads t
                 ON (t.tenant_id,t.id)=(s.tenant_id,s.email_thread_id)
               JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(s.tenant_id,s.candidate_id)
               WHERE s.tenant_id=%s AND s.id=%s"""
        )
        assert not self.thread["provider_thread_id"].startswith("pending:")

    def row(self, query):
        with self.database.transaction() as connection:
            return connection.execute(query, (self.owner.tenant_id, self.screening)).fetchone()

    def reply(
        self,
        intent,
        *,
        thread_id=None,
        sender=None,
        subject="Re: Screening invitation",
        content="I am no longer interested in this role.",
    ):
        provider_id = uuid4().hex
        remote = {
            "id": provider_id,
            "threadId": thread_id or uuid4().hex,
            "sender": sender or self.thread["email"],
            "subject": subject,
            "content": content,
            "internetMessageId": f"<{provider_id}@example.com>",
            "has_attachments": False,
        }
        recorded = record_screening_reply(
            self.database,
            self.settings,
            self.owner.tenant_id,
            self.thread["mailbox_id"],
            provider_id,
            remote=remote,
        )
        if recorded:
            handle_reply(self.database, intent, self.owner.tenant_id, *recorded)
        return recorded

    def state(self):
        return self.row(
            """SELECT s.status,a.stage,c.email_opt_out_at FROM frontdesk.screenings s
               JOIN frontdesk.applications a ON (a.tenant_id,a.id)=(s.tenant_id,s.application_id)
               JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(s.tenant_id,s.candidate_id)
               WHERE s.tenant_id=%s AND s.id=%s"""
        )

    def confirmations(self):
        return [
            item for item in inbox(self.database, self.owner.tenant_id)["alerts"] if item["action"]
        ]


@pytest.mark.parametrize("intent", ["not_interested", "opt_out"])
def test_sender_only_withdrawal_waits_for_hr_confirmation(database, tmp_path, monkeypatch, intent):
    invited = Invited(database, tmp_path, monkeypatch)
    before = invited.state()
    assert invited.reply(Intent(intent))
    assert invited.state() == before
    [alert] = invited.confirmations()
    assert alert["label"] == "Candidate may have withdrawn · confirm"
    assert alert["action"] == ("confirm_opt_out" if intent == "opt_out" else "confirm_withdrawal")
    assert (alert["screening_id"], alert["resolution"]) == (invited.screening, None)

    with pytest.raises(AppError, match="unavailable"):
        resolve_alert(database, tenant(), alert["id"], AlertDecision(decision="confirm"))
    confirm = AlertDecision(decision="confirm")
    assert resolve_alert(database, invited.owner, alert["id"], confirm) == {"status": "confirmed"}
    assert resolve_alert(database, invited.owner, alert["id"], confirm) == {"status": "confirmed"}
    after = invited.state()
    assert (after["status"], after["stage"]) == ("declined", "withdrawn")
    assert (after["email_opt_out_at"] is not None) == (intent == "opt_out")
    [resolved] = invited.confirmations()
    assert resolved["resolution"] == "confirmed" and resolved["resolved_at"]


def test_dismissed_sender_only_withdrawal_changes_nothing(database, tmp_path, monkeypatch):
    invited = Invited(database, tmp_path, monkeypatch)
    before = invited.state()
    invited.reply(Intent("not_interested"))
    [alert] = invited.confirmations()
    dismiss = AlertDecision(decision="dismiss")
    assert resolve_alert(database, invited.owner, alert["id"], dismiss) == {"status": "dismissed"}
    assert invited.state() == before
    # A later confirm cannot overturn the decision HR already made.
    confirm = AlertDecision(decision="confirm")
    assert resolve_alert(database, invited.owner, alert["id"], confirm) == {"status": "dismissed"}
    assert invited.state() == before


def test_thread_matched_withdrawal_still_applies_at_once(database, tmp_path, monkeypatch):
    invited = Invited(database, tmp_path, monkeypatch)
    assert invited.reply(Intent("not_interested"), thread_id=invited.thread["provider_thread_id"])
    after = invited.state()
    assert (after["status"], after["stage"]) == ("declined", "withdrawn")
    assert not invited.confirmations()


def test_other_sender_on_a_new_thread_is_not_a_screening_reply(database, tmp_path, monkeypatch):
    invited = Invited(database, tmp_path, monkeypatch)
    before = invited.state()
    assert invited.reply(Intent("not_interested"), sender="impostor@example.com") is None
    assert invited.state() == before and not invited.confirmations()


def owner_connection():
    return psycopg.connect(os.environ["FRONTDESK_PHASE2_TEST_OWNER"], autocommit=True)


def completed_call(invited, recordings):
    """Book the screening and record a finished call with a transcript, quote and recording."""
    token = booking_token(
        invited.settings.screening_link_secret.get_secret_value(),
        invited.screening,
        invited.thread["booking_token_expires_at"],
    )
    start = preview(invited.database, invited.settings, token)["slots"][0]
    book(
        invited.database,
        invited.settings,
        token,
        BookScreening(starts_at=start, phone="+919876543210", consent=True),
    )
    attempt, asset = uuid4(), uuid4()
    (recordings / f"{attempt}.wav").write_bytes(b"RIFF")
    tenant_id = invited.owner.tenant_id
    with owner_connection() as connection:
        booking = connection.execute(
            """SELECT id,starts_at FROM frontdesk.screening_bookings
               WHERE tenant_id=%s AND screening_id=%s AND status='booked'""",
            (tenant_id, invited.screening),
        ).fetchone()
        connection.execute(
            """INSERT INTO frontdesk.assets (tenant_id,id,kind,storage_backend,bucket,object_key,
                      mime_type,byte_length,sha256)
               VALUES (%s,%s,'call_recording','local','voice-recordings',%s,'audio/wav',4,
                       decode(repeat('11',32),'hex'))""",
            (tenant_id, asset, f"{attempt}.wav"),
        )
        connection.execute(
            """INSERT INTO frontdesk.call_attempts (tenant_id,id,screening_id,booking_id,dial_key,
                      attempt_kind,attempt_number,to_phone_e164,status,outcome,dialed_at,
                      answered_at,ended_at,recording_asset_id,trace)
               VALUES (%s,%s,%s,%s,%s,'initial',1,'+919876543210','ended','completed',%s,%s,%s,
                       %s,'{"live":{"events":[]}}')""",
            (
                tenant_id,
                attempt,
                invited.screening,
                booking[0],
                f"call:{attempt}",
                booking[1],
                booking[1],
                booking[1] + timedelta(minutes=5),
                asset,
            ),
        )
        connection.execute(
            """INSERT INTO frontdesk.call_transcript_turns
                      (tenant_id,attempt_id,sequence_no,speaker,spoken_at,turn_text)
               VALUES (%s,%s,1,'candidate',%s,'I wrote the API tests myself.')""",
            (tenant_id, attempt, booking[1]),
        )
        assert connection.execute(
            """UPDATE frontdesk.screening_items
               SET evidence='[{"quote":"I wrote the API tests myself."}]'
               WHERE tenant_id=%s AND screening_id=%s""",
            (tenant_id, invited.screening),
        ).rowcount
        connection.execute(
            "UPDATE frontdesk.screening_bookings SET status='completed' WHERE id=%s", (booking[0],)
        )
        connection.execute(
            "UPDATE frontdesk.screenings SET status='completed' WHERE id=%s", (invited.screening,)
        )
    return token, attempt


def erased(invited, attempt):
    with invited.database.transaction() as connection:
        return connection.execute(
            """SELECT
                 (SELECT count(*) FROM frontdesk.call_transcript_turns
                  WHERE tenant_id=%(t)s AND attempt_id=%(a)s) AS turns,
                 (SELECT f.deleted_at IS NOT NULL FROM frontdesk.call_attempts c
                  JOIN frontdesk.assets f ON (f.tenant_id,f.id)=(c.tenant_id,c.recording_asset_id)
                  WHERE c.tenant_id=%(t)s AND c.id=%(a)s) AS recording_deleted,
                 (SELECT trace FROM frontdesk.call_attempts
                  WHERE tenant_id=%(t)s AND id=%(a)s) AS trace,
                 (SELECT array_agg(evidence) FROM frontdesk.screening_items
                  WHERE tenant_id=%(t)s AND screening_id=%(s)s) AS evidence,
                 (SELECT bool_and(consent_withdrawn_at IS NOT NULL)
                  FROM frontdesk.screening_bookings
                  WHERE tenant_id=%(t)s AND screening_id=%(s)s) AS withdrawn""",
            {"t": invited.owner.tenant_id, "a": attempt, "s": invited.screening},
        ).fetchone()


def hidden(database, invited, attempt):
    """Whether HR sees nothing the call captured: no turns, audio, trace or quotes."""
    tenant_id = invited.owner.tenant_id
    shown = transcript(database, tenant_id, invited.screening, attempt, role="admin")
    questions = screening_result(database, tenant_id, invited.screening)["questions"]
    return (
        shown["turns"] == []
        and shown["consent_withdrawn"]
        and not shown["audio_available"]
        and "trace" not in shown
        and all(item["evidence"] == [] for item in questions)
    )


def test_hr_withdraws_call_consent_after_the_call(database, tmp_path, monkeypatch):
    invited = Invited(database, tmp_path, monkeypatch)
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    _, attempt = completed_call(invited, recordings)
    tenant_id = invited.owner.tenant_id
    shown = transcript(database, tenant_id, invited.screening, attempt, role="admin")
    assert shown["turns"] and shown["audio_available"] and "trace" in shown
    assert not screening_result(database, tenant_id, invited.screening)["consent_withdrawn"]
    assert withdraw_by_hr(database, invited.owner, invited.screening) == {
        "status": "consent_withdrawn"
    }
    state = erased(invited, attempt)
    assert (state["turns"], state["recording_deleted"], state["trace"]) == (0, True, {})
    assert state["withdrawn"] and all(item == [] for item in state["evidence"])
    assert hidden(database, invited, attempt)
    assert screening_result(database, tenant_id, invited.screening)["consent_withdrawn"]
    with pytest.raises(AppError, match="not found"):
        withdraw_by_hr(database, tenant(), invited.screening)

    # The recording row is gone at once; the scheduler sweep then removes the file.
    purge = RetentionPurge(database, invited.storage, recordings, "log")
    while purge.remove_files():
        pass
    assert not (recordings / f"{attempt}.wav").exists()


def test_transcript_is_hidden_as_soon_as_consent_is_withdrawn(database, tmp_path, monkeypatch):
    invited = Invited(database, tmp_path, monkeypatch)
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    _, attempt = completed_call(invited, recordings)
    with owner_connection() as connection:
        connection.execute(
            """UPDATE frontdesk.screening_bookings SET consent_withdrawn_at=now()
               WHERE tenant_id=%s AND screening_id=%s""",
            (invited.owner.tenant_id, invited.screening),
        )
    assert erased(invited, attempt)["turns"] == 1
    assert hidden(database, invited, attempt)


def test_candidate_withdraws_call_consent_with_the_booking_link(database, tmp_path, monkeypatch):
    invited = Invited(database, tmp_path, monkeypatch)
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    unbooked = booking_token(
        invited.settings.screening_link_secret.get_secret_value(),
        invited.screening,
        invited.thread["booking_token_expires_at"],
    )
    assert consent_state(database, invited.settings, unbooked) == {"consent": "none"}
    token, attempt = completed_call(invited, recordings)
    with pytest.raises(AppError, match="invalid"):
        withdraw_by_candidate(database, invited.settings, token[:-1] + "0")
    with pytest.raises(AppError, match="invalid"):
        consent_state(database, invited.settings, token[:-1] + "0")
    # The finished call no longer books, but the link still reports that consent can be withdrawn.
    with pytest.raises(AppError, match="invalid"):
        preview(database, invited.settings, token)
    assert consent_state(database, invited.settings, token) == {"consent": "given"}
    assert withdraw_by_candidate(database, invited.settings, token) == {
        "status": "consent_withdrawn"
    }
    assert withdraw_by_candidate(database, invited.settings, token) == {
        "status": "consent_withdrawn"
    }
    assert consent_state(database, invited.settings, token) == {"consent": "withdrawn"}
    state = erased(invited, attempt)
    assert (state["turns"], state["recording_deleted"], state["withdrawn"]) == (0, True, True)
    labels = [item["label"] for item in inbox(database, invited.owner.tenant_id)["alerts"]]
    assert "Candidate withdrew call consent · recording deleted" in labels


def test_emailed_cv_can_be_deleted(database, tmp_path, monkeypatch):
    intake = MailIntake(database, tmp_path, monkeypatch)
    asset = intake.receive("asha@example.com", "Asha Rao", "asha@example.com")
    tenant_id = intake.owner.tenant_id
    with database.transaction() as connection:
        assert archive(connection, intake.owner, "cv", asset["id"])["status"] == "archived"
        effect = impact(connection, tenant_id, document(connection, tenant_id, "cv", asset["id"]))
        assert (effect["shared_file"], effect["can_delete"]) == (False, True)
        request_deletion(
            connection,
            intake.owner,
            "cv",
            asset["id"],
            DeleteConfirmation(
                confirmed=True, matches=effect["matches"], applications=effect["applications"]
            ),
        )
    intake.drain()
    with database.transaction() as connection:
        assert document(connection, tenant_id, "cv", asset["id"]).status == "deleted"
    assert not intake.worker.storage.path(tenant_id, asset["id"]).exists()


def test_retention_purge_erases_lapsed_candidates_only(database, tmp_path, monkeypatch):
    invited = Invited(database, tmp_path, monkeypatch)
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    _, attempt = completed_call(invited, recordings)
    tenant_id = invited.owner.tenant_id
    candidate = invited.row(
        "SELECT candidate_id FROM frontdesk.screenings WHERE tenant_id=%s AND id=%s"
    )["candidate_id"]
    cv = invited.row(
        """SELECT r.source_asset_id FROM frontdesk.screenings s
           JOIN frontdesk.resume_revisions r
             ON (r.tenant_id,r.id)=(s.tenant_id,s.resume_revision_id)
           WHERE s.tenant_id=%s AND s.id=%s"""
    )["source_asset_id"]
    assert invited.storage.path(tenant_id, cv).exists()
    with owner_connection() as connection:
        connection.execute(
            """UPDATE frontdesk.candidates SET retention_expires_at=now()-interval '1 day'
               WHERE tenant_id=%s AND id=%s""",
            (tenant_id, candidate),
        )

    def redact():
        with database.transaction() as connection:
            return redact_candidate(connection, tenant_id, candidate)

    # HR is still working with the screened candidate, so nothing is erased.
    with owner_connection() as connection:
        connection.execute(
            "UPDATE frontdesk.applications SET stage='screened' WHERE tenant_id=%s", (tenant_id,)
        )
    assert redact() == 0
    with owner_connection() as connection:
        connection.execute(
            "UPDATE frontdesk.applications SET stage='rejected' WHERE tenant_id=%s", (tenant_id,)
        )
    assert redact() == 1
    assert redact() == 0
    purge = RetentionPurge(database, invited.storage, recordings, "enforce")
    while purge.remove_files():
        pass
    with database.transaction() as connection:
        person = connection.execute(
            """SELECT email,full_name,phone_e164,redacted_at FROM frontdesk.candidates
               WHERE tenant_id=%s AND id=%s""",
            (tenant_id, candidate),
        ).fetchone()
        mail = connection.execute(
            """SELECT DISTINCT m.body_text,m.subject FROM frontdesk.email_messages m
               JOIN frontdesk.screenings s
                 ON (s.tenant_id,s.email_thread_id)=(m.tenant_id,m.thread_id)
               WHERE s.tenant_id=%s AND s.id=%s""",
            (tenant_id, invited.screening),
        ).fetchall()
        revision = connection.execute(
            """SELECT extracted_data,search_text FROM frontdesk.resume_revisions
               WHERE tenant_id=%s AND candidate_id=%s""",
            (tenant_id, candidate),
        ).fetchone()
    assert (person["email"], person["full_name"], person["phone_e164"]) == (None, None, None)
    assert person["redacted_at"] is not None
    assert mail == [{"body_text": "", "subject": ""}]
    assert (revision["extracted_data"], revision["search_text"]) == ({}, "")
    assert erased(invited, attempt)["turns"] == 0
    assert not invited.storage.path(tenant_id, cv).exists()
    assert not (recordings / f"{attempt}.wav").exists()


def test_retention_purge_in_log_mode_changes_no_candidate(database, tmp_path, monkeypatch):
    invited = Invited(database, tmp_path, monkeypatch)
    with owner_connection() as connection:
        connection.execute(
            """UPDATE frontdesk.candidates SET retention_expires_at=now()-interval '1 day'
               WHERE tenant_id=%s""",
            (invited.owner.tenant_id,),
        )
        connection.execute(
            "UPDATE frontdesk.applications SET stage='rejected' WHERE tenant_id=%s",
            (invited.owner.tenant_id,),
        )
    purge = RetentionPurge(database, invited.storage, tmp_path, "log")
    assert purge.run() is False
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT email,redacted_at FROM frontdesk.candidates WHERE tenant_id=%s",
            (invited.owner.tenant_id,),
        ).fetchone()
    assert row["email"] == invited.thread["email"] and row["redacted_at"] is None
