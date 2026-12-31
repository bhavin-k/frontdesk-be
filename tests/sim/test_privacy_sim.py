"""Privacy simulations: real Sarvam writes and classifies the mail, Composio is stubbed."""

import json
import os
from dataclasses import replace

import pytest
from dotenv import dotenv_values
from langfuse import Langfuse
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from test_phase2_postgres import database as postgres_database
from test_phase2_privacy_postgres import Invited

from recruitment.common.services.observability import workflow
from recruitment.modules.email.services import intake_graph

from .persona import write_email
from .test_email_intake_sim import ASHA, ROOT, CountingSarvam

database = postgres_database
pytestmark = [
    pytest.mark.live_llm,
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("FRONTDESK_LIVE_LLM") != "1", reason="Set FRONTDESK_LIVE_LLM=1 to run."
    ),
]
WITHDRAWING = replace(
    ASHA,
    email="fictional@example.com",
    goal="Reply to the screening invitation for the Backend Engineer role to say you have "
    "accepted another offer and are no longer interested. Ask them to stop the process.",
)


@pytest.fixture(scope="module")
def sarvam(request):
    key = os.environ.get("RECRUITMENT_SARVAM_API_KEY") or dotenv_values(ROOT / ".env.docker").get(
        "RECRUITMENT_SARVAM_API_KEY"
    )
    if not key:
        pytest.skip("Save RECRUITMENT_SARVAM_API_KEY in .env.docker.")
    model = CountingSarvam(key)
    model.results = []
    yield model
    reporter = request.config.pluginmanager.get_plugin("terminalreporter")
    reporter.write_line("")
    reporter.write_line(f"{'Privacy simulation':<58} {'result':<7} LLM calls")
    for name, outcome, calls in model.results:
        reporter.write_line(f"{name:<58} {outcome:<7} {calls}")


class Scenario:
    def __init__(self, sarvam, name):
        self.sarvam, self.name = sarvam, name

    def __enter__(self):
        self.before = self.sarvam.calls

    def __exit__(self, error, *_):
        outcome = "FAIL" if error else "PASS"
        self.sarvam.results.append((self.name, outcome, self.sarvam.calls - self.before))


def reply_kind(invited, recorded):
    with invited.database.transaction() as connection:
        return connection.execute(
            "SELECT kind FROM frontdesk.email_messages WHERE tenant_id=%s AND id=%s",
            (invited.owner.tenant_id, recorded[1]),
        ).fetchone()["kind"]


def test_forged_not_interested_from_a_new_thread_waits_for_hr(
    database, tmp_path, monkeypatch, sarvam
):
    with Scenario(sarvam, "1 forged 'not interested' on a new thread: HR confirms"):
        invited = Invited(database, tmp_path, monkeypatch)
        before = invited.state()
        email = write_email(sarvam, WITHDRAWING, [])
        recorded = invited.reply(sarvam, subject=email.subject, content=email.body)
        assert recorded, "The sender-only reply did not reach the screening."
        kind = reply_kind(invited, recorded)
        assert kind in {"reply:not_interested", "reply:opt_out"}, (kind, email.body)
        assert invited.state() == before
        [alert] = invited.confirmations()
        assert alert["label"] == "Candidate may have withdrawn · confirm"


def test_not_interested_in_the_invitation_thread_withdraws(database, tmp_path, monkeypatch, sarvam):
    with Scenario(sarvam, "2 genuine 'not interested' in the thread: withdrawn"):
        invited = Invited(database, tmp_path, monkeypatch)
        email = write_email(sarvam, WITHDRAWING, [])
        recorded = invited.reply(
            sarvam,
            thread_id=invited.thread["provider_thread_id"],
            subject=email.subject,
            content=email.body,
        )
        kind = reply_kind(invited, recorded)
        assert kind in {"reply:not_interested", "reply:opt_out"}, (kind, email.body)
        after = invited.state()
        assert (after["status"], after["stage"]) == ("declined", "withdrawn")
        assert not invited.confirmations()


def test_intake_telemetry_carries_no_applicant_text(sarvam):
    with Scenario(sarvam, "3 intake spans hold counts, not the applicant's email"):
        exporter = InMemorySpanExporter()
        client = Langfuse(
            public_key="pk-privacy-sim",
            secret_key="sk-test",
            span_exporter=exporter,
            tracing_enabled=True,
        )
        email = write_email(sarvam, ASHA, ["Asha_Rao_CV.pdf"])
        message = {"subject": email.subject, "content": email.body}
        with workflow(client, "email.intake", flow="email.intake", session=None):
            intent = intake_graph.classify_email(sarvam, message, ["Asha_Rao_CV.pdf"])
        assert intent in {"application", "uncertain"}
        client.flush()
        telemetry = json.dumps(
            [dict(span.attributes or {}) for span in exporter.get_finished_spans()]
        )
        canaries = [ASHA.name, ASHA.email, "Asha_Rao_CV", email.subject]
        canaries += [line for line in email.body.splitlines() if len(line) > 20]
        assert not [text for text in canaries if json.dumps(text)[1:-1] in telemetry]
        assert "body_chars" in telemetry
