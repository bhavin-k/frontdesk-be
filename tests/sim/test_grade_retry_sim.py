"""Grade retry simulation: a real Sarvam grade fails mid-run, HR retries and shortlists."""

import os

import pytest
from dotenv import dotenv_values
from test_phase2_postgres import Decisions, Documents, tenant
from test_phase2_postgres import database as postgres_database
from test_phase2_reliability_postgres import drain, failed_grade, match_status

from recruitment.common.models.contracts import Page
from recruitment.common.services.sarvam import SarvamDocuments
from recruitment.modules.cv_matching.schemas.assessment import MatchGrade
from recruitment.modules.hr_review.schemas.decision import DecideMatch
from recruitment.modules.hr_review.services.review import HRReview

from .test_email_intake_sim import ROOT

database = postgres_database
pytestmark = [
    pytest.mark.live_llm,
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("FRONTDESK_LIVE_LLM") != "1", reason="Set FRONTDESK_LIVE_LLM=1 to run."
    ),
]
CV_PAGE = (
    "Fictional Candidate\nSoftware Development Engineer, Backend · Jan 2021 – Dec 2023\n"
    "Built REST APIs in Python with FastAPI and PostgreSQL for an order tracking service.\n"
    "Designed order endpoints, wrote integration tests and reduced p95 latency by 40%.\n"
    "Projects: Order tracking — Built REST APIs that track 50,000 orders a day."
)
JD_PAGE = (
    "Backend Engineer\nWe need a backend engineer with 3 years of experience building REST "
    "APIs in Python, FastAPI and PostgreSQL. You will design and test order endpoints."
)


class RealisticDocuments(Documents):
    def read(self, content, mime_type, kind):
        document, _ = super().read(content, mime_type, kind)
        return document, [Page(number=1, text=JD_PAGE if kind == "jd" else CV_PAGE)]


class LiveGrades(Decisions):
    """Fake retrieval assessments with a real Sarvam grader whose replies can be cut short."""

    def __init__(self, key):
        super().__init__(key, 120)
        self.truncate = True
        self.calls = 0

    def post(self, endpoint, body):
        data = SarvamDocuments.post(self, endpoint, body)
        self.calls += 1
        if self.truncate:
            # The real reply, marked as cut off at the token limit like an overloaded grader.
            data["choices"][0]["finish_reason"] = "length"
        return data

    def generate(self, result, instruction, content, **options):
        if result is MatchGrade:
            return SarvamDocuments.generate(self, result, instruction, content, **options)
        return super().generate(result, instruction, content, **options)


def test_real_grade_failure_is_retried_and_shortlisted(database, tmp_path, request):
    key = os.environ.get("RECRUITMENT_SARVAM_API_KEY") or dotenv_values(ROOT / ".env.docker").get(
        "RECRUITMENT_SARVAM_API_KEY"
    )
    if not key:
        pytest.skip("Save RECRUITMENT_SARVAM_API_KEY in .env.docker.")
    owner, model = tenant(), LiveGrades(key)
    outcome = "FAIL"
    try:
        intake, worker, file, cv, jd = failed_grade(
            database, tmp_path, owner, model, RealisticDocuments()
        )
        assert match_status(database, owner, cv, jd)["status"] == "failed"
        failed = intake.details(owner.tenant_id, file)
        assert (failed["code"], failed["retryable"]) == ("PARTIAL_GRADING_FAILURE", True)

        model.truncate = False
        assert intake.retry(owner.tenant_id, file)["status"] == "matching"
        drain(database, worker, owner)
        assert match_status(database, owner, cv, jd)["status"] == "scored"
        reviews = HRReview(database)
        detail = reviews.details(owner.tenant_id, cv, jd)
        manual = detail["manual_accept_available"]
        assert detail["actionable"] or manual
        decision = DecideMatch(
            decision="accept", reason="Documented backend API work.", manual_review=manual
        )
        assert reviews.decide(owner, cv, jd, decision)["after_data"]["application_id"]
        outcome = "PASS"
    finally:
        reporter = request.config.pluginmanager.get_plugin("terminalreporter")
        reporter.write_line("")
        reporter.write_line(
            f"{'Grade sim: failed grade retried and shortlisted':<58} {outcome:<7} {model.calls}"
        )
