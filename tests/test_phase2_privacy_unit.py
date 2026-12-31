"""Junk-folder mail, applicant-free intake telemetry, purge mode and the purge cadence."""

import json

import pytest
from langfuse import Langfuse, LangfuseOtelSpanAttributes
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from recruitment.common.services.observability import workflow
from recruitment.common.services.sarvam import SarvamDocuments
from recruitment.core.config import Settings
from recruitment.modules.email.adapters.composio import ComposioMailbox
from recruitment.modules.email.adapters.incoming import read_message
from recruitment.modules.email.adapters.outlook import read_reply
from recruitment.modules.email.services import intake_graph
from recruitment.modules.retention.services import purge
from recruitment.modules.workflow.services import scheduler

MAILBOX = {"provider": "outlook", "mailbox_address": "recruiting@example.com"}
FOLDERS = {"junkemail": "folder-junk", "deleteditems": "folder-deleted"}


def outlook_mail(monkeypatch, folder):
    adapter = ComposioMailbox("fictional", fake=False)
    mail = {
        "id": "message",
        "conversationId": "conversation",
        "isDraft": False,
        "parentFolderId": folder,
        "body": {"contentType": "text", "content": "I am not interested any more."},
        "subject": "Re: Screening",
        "from": {"emailAddress": {"address": "candidate@example.com"}},
        "toRecipients": [{"emailAddress": {"address": "recruiting@example.com"}}],
    }

    def respond(_mailbox, _method, path, **_):
        for name, identifier in FOLDERS.items():
            if f"/mailFolders/{name}?" in path:
                return {"id": identifier}
        return mail

    monkeypatch.setattr(adapter, "outlook", respond)
    return adapter


@pytest.mark.parametrize("folder", ["folder-junk", "folder-deleted"])
def test_outlook_junk_and_deleted_mail_is_ignored(monkeypatch, folder):
    adapter = outlook_mail(monkeypatch, folder)
    assert read_message(adapter, MAILBOX, "message") is None
    assert read_reply(adapter, MAILBOX, "message") is None


def test_outlook_inbox_mail_is_read(monkeypatch):
    adapter = outlook_mail(monkeypatch, "folder-inbox")
    assert read_message(adapter, MAILBOX, "message")["sender"] == "candidate@example.com"
    assert read_reply(adapter, MAILBOX, "message")["threadId"] == "conversation"


class IntakeModel(SarvamDocuments):
    """Answer the Clef guard and the intent classifier like an ordinary application."""

    def __init__(self):
        super().__init__(None, 1)

    def post(self, endpoint, body):
        return {
            "answers": {
                "manipulation": {"noul": 0.01},
                "intent": {"choice": "application", "probabilities": {"application": 0.97}},
            }
        }

    def generate(self, result, instruction, content, **options):
        return result(intent="application")


def test_intake_spans_carry_no_applicant_text():
    exporter = InMemorySpanExporter()
    client = Langfuse(
        public_key="pk-intake-telemetry-test",
        secret_key="sk-test",
        span_exporter=exporter,
        tracing_enabled=True,
    )
    words = ("Asha Rao", "asha.rao@example.com", "Backend role application", "Asha_Rao_CV.pdf")
    message = {
        "subject": words[2],
        "content": f"Hello, I am {words[0]} ({words[1]}). Please find my CV attached.",
        "continuing_application": False,
    }
    with workflow(client, "email.intake", flow="email.intake", session=None):
        assert intake_graph.classify_email(IntakeModel(), message, [words[3]]) == "application"
    client.flush()
    spans = {span.name: span for span in exporter.get_finished_spans()}
    telemetry = json.dumps([dict(span.attributes or {}) for span in spans.values()])
    assert {"email.intake.guard", "email.intake.classification"} <= set(spans)
    assert not [word for word in words if word in telemetry]
    for name in ("email.intake.guard", "email.intake.classification"):
        attributes = spans[name].attributes or {}
        assert json.loads(attributes[LangfuseOtelSpanAttributes.OBSERVATION_INPUT]) == {
            "body_chars": len(message["content"]),
            "attachments": 1,
            "continuing_application": False,
        }


@pytest.mark.parametrize(
    ("environment", "setting", "mode"),
    [
        ("production", "auto", "enforce"),
        ("development", "auto", "log"),
        ("test", "auto", "log"),
        ("development", "enforce", "enforce"),
        ("production", "log", "log"),
    ],
)
def test_retention_purge_mode(environment, setting, mode):
    settings = Settings.model_construct(environment=environment, retention_purge=setting)
    assert purge.purge_mode(settings) == mode


def test_retention_runs_daily_and_repeats_while_batches_are_full(monkeypatch):
    clock = [1000.0]
    batches = [True, False, False]
    calls = []

    class Lock:
        def hold(self):
            return True

    class Dispatch:
        def publish_due(self):
            pass

    def retention():
        calls.append(clock[0])
        return batches.pop(0)

    monkeypatch.setattr(scheduler, "monotonic", lambda: clock[0])
    leader = scheduler.Scheduler(None, Dispatch(), Lock(), poll_mail=False, retention=retention)
    leader.tick()
    leader.tick()
    leader.tick()
    assert calls == [1000.0, 1000.0]
    clock[0] += scheduler.RETENTION_SECONDS
    leader.tick()
    assert len(calls) == 3


def test_retention_skips_a_failed_pass_without_stopping_the_scheduler(monkeypatch, caplog):
    import psycopg

    job = purge.RetentionPurge.__new__(purge.RetentionPurge)
    job.mode = "enforce"

    def broken():
        raise psycopg.errors.CheckViolation("Key (email)=(asha.rao@example.com) is invalid")

    monkeypatch.setattr(job, "purge", broken, raising=False)
    assert job.run() is False
    assert "asha.rao" not in caplog.text and "CheckViolation" in caplog.text
