"""Screening calls are counted by how they ended, and each count opens the same candidates."""

import json
import os
from uuid import uuid4

import psycopg
import pytest
from test_phase2_postgres import database as postgres_database
from test_phase2_postgres import missed_four_calls

from recruitment.modules.ats.services.insights import call_results
from recruitment.modules.screening.models.catalog import screening_catalog
from recruitment.modules.screening.schemas.catalog import CallInsightsQuery, ScreeningCatalogQuery

database = postgres_database
pytestmark = pytest.mark.integration
# outcome, answered, close reason, carrier source, expected result
ENDINGS = [
    ("completed", True, "finished", "API Request", "completed"),
    ("callback_requested", True, "candidate_unavailable", None, "another_time"),
    ("declined", True, "candidate_ended", None, "declined"),
    ("consent_withdrawn", True, "consent_withdrawn", None, "declined"),
    ("human_requested", True, "recruiter_requested", None, "asked_hr"),
    ("wrong_person", True, "wrong_person", None, "wrong_person"),
    ("disconnected", True, "disconnected", "Callee", "candidate_side"),
    ("disconnected", True, "disconnected", "Carrier", "cut_off"),
    ("disconnected", True, None, None, "cut_off"),
    ("disconnected", True, "off_topic_limit", "API Request", "ended_early"),
    ("timeout", True, "inactivity", None, "silent"),
    ("timeout", True, "time_limit", None, "time_up"),
    ("failed", True, "failed", None, "cut_off"),
    ("failed", False, None, None, "failed"),
    ("busy", False, None, None, "no_answer"),
    ("voicemail", True, None, None, "voicemail"),
]


@pytest.fixture
def screening(database, tmp_path, monkeypatch):
    """Return a screening whose four real calls all went unanswered."""
    missed_four_calls(database, tmp_path, monkeypatch)
    with database.transaction() as connection:
        found = connection.execute(
            """SELECT tenant_id,id,opening_id FROM frontdesk.screenings
               WHERE id=(SELECT screening_id FROM frontdesk.call_attempts
                         WHERE dial_key LIKE 'call-3:%' ORDER BY created_at DESC LIMIT 1)"""
        ).fetchone()
    with psycopg.connect(os.environ["FRONTDESK_PHASE2_TEST_OWNER"]) as owner:
        owner.execute(
            """UPDATE frontdesk.call_attempts
               SET ended_at=now()-make_interval(hours=>10-attempt_number)
               WHERE screening_id=%s""",
            (found["id"],),
        )
    return found


def end_last_call(screening, outcome, answered, reason, source, days_ago=0):
    trace = {
        **({"closure": {"reason": reason}} if reason else {}),
        **({"carrier": {"hangup_source": source}} if source else {}),
    }
    with psycopg.connect(os.environ["FRONTDESK_PHASE2_TEST_OWNER"]) as owner:
        owner.execute(
            """UPDATE frontdesk.call_attempts SET status='ended',outcome=%(outcome)s,
                      trace=%(trace)s::jsonb,ended_at=now()-make_interval(days=>%(days)s),
                      answered_at=CASE WHEN %(answered)s
                          THEN now()-make_interval(days=>%(days)s)-interval '90 seconds' END
               WHERE id=(SELECT id FROM frontdesk.call_attempts WHERE screening_id=%(screening)s
                         ORDER BY attempt_number DESC LIMIT 1)""",
            {
                "outcome": outcome,
                "trace": json.dumps(trace),
                "days": days_ago,
                "answered": answered,
                "screening": screening["id"],
            },
        )


def listed(database, screening, **filters):
    with database.transaction() as connection:
        page = screening_catalog(
            connection, screening["tenant_id"], ScreeningCatalogQuery(**filters)
        )
    return [item["id"] for item in page["items"]]


def test_every_ending_has_one_result_and_opens_its_candidates(database, screening):
    for outcome, answered, reason, source, expected in ENDINGS:
        end_last_call(screening, outcome, answered, reason, source)
        counted = call_results(database, screening["tenant_id"], CallInsightsQuery())
        assert counted["results"] == {expected: 1}, (outcome, reason, source)
        assert listed(database, screening, result=expected) == [screening["id"]]
        other = "completed" if expected != "completed" else "declined"
        assert listed(database, screening, result=other) == []


def test_calls_are_counted_by_candidate_or_one_by_one(database, screening):
    tenant = screening["tenant_id"]
    end_last_call(screening, "completed", True, "finished", "API Request")
    latest = call_results(database, tenant, CallInsightsQuery())
    assert (latest["total"], latest["answered"], latest["average_seconds"]) == (1, 1, 90)
    assert [opening["id"] for opening in latest["openings"]] == [screening["opening_id"]]
    every = call_results(database, tenant, CallInsightsQuery(every_call=True))
    assert every["results"] == {"no_answer": 3, "completed": 1}
    assert (every["total"], every["answered"]) == (4, 1)
    assert listed(database, screening, result="no_answer") == []
    assert listed(database, screening, result="no_answer", every_call=True) == [screening["id"]]


def test_period_job_and_company_limit_the_calls(database, screening):
    tenant = screening["tenant_id"]
    end_last_call(screening, "completed", True, "finished", None, days_ago=40)
    for days, total in ((30, 0), (60, 1)):
        period = {"days": days, "every_call": True}
        counted = call_results(database, tenant, CallInsightsQuery(**period))
        assert counted["results"].get("completed", 0) == total
        assert len(listed(database, screening, result="completed", **period)) == total
    other_job = call_results(database, tenant, CallInsightsQuery(opening=uuid4()))
    assert (other_job["total"], other_job["average_seconds"]) == (0, None)
    assert other_job["openings"]
    assert call_results(database, uuid4(), CallInsightsQuery())["total"] == 0
