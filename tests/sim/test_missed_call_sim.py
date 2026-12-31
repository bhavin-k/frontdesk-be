"""Missed-call email simulation: a real Sarvam judge reads the rebooking email."""

import os

import pytest
from dotenv import dotenv_values
from test_phase2_postgres import database as postgres_database
from test_phase2_postgres import missed_four_calls

from .judge import judge
from .test_email_intake_sim import ROOT, CountingSarvam

database = postgres_database
pytestmark = [
    pytest.mark.live_llm,
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("FRONTDESK_LIVE_LLM") != "1", reason="Set FRONTDESK_LIVE_LLM=1 to run."
    ),
]


def test_missed_call_email_names_the_masked_number_and_times(
    database, tmp_path, monkeypatch, request
):
    key = os.environ.get("RECRUITMENT_SARVAM_API_KEY") or dotenv_values(ROOT / ".env.docker").get(
        "RECRUITMENT_SARVAM_API_KEY"
    )
    if not key:
        pytest.skip("Save RECRUITMENT_SARVAM_API_KEY in .env.docker.")
    sarvam = CountingSarvam(key)
    outcome = "FAIL"
    try:
        *_, (first, last), body = missed_four_calls(database, tmp_path, monkeypatch)
        verdict = judge(
            sarvam,
            [
                "The email is polite and written to the candidate.",
                f"It says the company tried calling 4 times between {first} and {last} IST.",
                "The phone number appears only masked, as +91 98•••••210, never in full.",
                "It asks the candidate to choose a new time.",
                "It tells the candidate they can change the number when picking a new time.",
            ],
            {"email": body},
        )
        assert verdict.passed, verdict.reason
        outcome = "PASS"
    finally:
        reporter = request.config.pluginmanager.get_plugin("terminalreporter")
        reporter.write_line("")
        reporter.write_line(
            f"{'Voice sim 4: missed-call email after 4 attempts':<58} {outcome:<7} {sarvam.calls}"
        )
