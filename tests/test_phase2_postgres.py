import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import psycopg
import pytest
from langfuse import Langfuse, LangfuseOtelSpanAttributes
from langgraph.checkpoint.postgres import PostgresSaver
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from psycopg import conninfo, sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import SecretStr
from test_phase2_unit import employment, facts

from recruitment.common.models.contracts import Page
from recruitment.common.models.pagination import PageQuery
from recruitment.common.services.database import LocalAssets, SharedDatabase
from recruitment.common.services.sarvam import SarvamDocuments
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.modules.ats.schemas.pipeline import PipelineQuery
from recruitment.modules.ats.services.pipeline import application_details, pipeline
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.bulk_intake.models.archive import document, impact
from recruitment.modules.bulk_intake.models.catalog import cv_revision, list_cvs
from recruitment.modules.bulk_intake.schemas.archive import DeleteConfirmation
from recruitment.modules.bulk_intake.schemas.batch import (
    CandidateDetails,
    ConfirmIdentity,
    CreateBatch,
    FileInput,
)
from recruitment.modules.bulk_intake.schemas.catalog import CVCatalogQuery
from recruitment.modules.bulk_intake.services.archive import archive, request_deletion
from recruitment.modules.bulk_intake.services.batches import BulkIntake
from recruitment.modules.bulk_intake.services.candidates import CandidateIntake
from recruitment.modules.bulk_intake.services.details import save_details
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member
from recruitment.modules.bulk_intake.services.job_tracing import trace_job, trace_recruiter_action
from recruitment.modules.bulk_intake.services.worker import JobWorker
from recruitment.modules.cv_matching.adapters.embeddings import (
    EMBEDDING_VERSION,
    NATIVE_DIMENSIONS,
    padded_vector,
)
from recruitment.modules.cv_matching.models.embedding_refresh import (
    PREVIOUS_EMBEDDING_VERSION,
    queue_legacy_embeddings,
)
from recruitment.modules.cv_matching.models.match_runs import match_runs
from recruitment.modules.cv_matching.models.revisions import retrieve
from recruitment.modules.cv_matching.schemas.assessment import (
    MatchGrade,
    ProjectAssessments,
    RoleAssessments,
)
from recruitment.modules.cv_matching.services.matching import (
    GRADE_RUBRIC_VERSION,
    Matcher,
    query_terms,
    save_pairs,
)
from recruitment.modules.cv_matching.services.rematch import request_rematch
from recruitment.modules.document_processing.adapters.documents import PDF
from recruitment.modules.email.adapters.composio import ComposioMailbox
from recruitment.modules.email.services.composio_events import queue
from recruitment.modules.email.services.mailbox_connection import (
    save_mailbox,
    select_primary,
    user_id,
)
from recruitment.modules.hr_review.schemas.decision import DecideMatch
from recruitment.modules.hr_review.services.review import HRReview
from recruitment.modules.jd_indexing.models.catalog import list_jobs
from recruitment.modules.jd_indexing.schemas.catalog import JobCatalogQuery
from recruitment.modules.jd_indexing.services.publication import (
    JobIndex,
    data_payload,
    finish_publication,
)
from recruitment.modules.openings.models.openings_rules import (
    JobDetails,
    OpeningAction,
    OpeningCreate,
    OpeningUpdate,
)
from recruitment.modules.openings.services.frontdesk import FrontdeskOpenings
from recruitment.modules.screening.schemas.information import (
    InformationAnswers,
    InformationSettings,
)
from recruitment.modules.screening.schemas.outreach import BookScreening
from recruitment.modules.screening.schemas.question_sets import QuestionSetInput
from recruitment.modules.screening.services import screening_mail_jobs
from recruitment.modules.screening.services.booking import book, preview
from recruitment.modules.screening.services.booking_tokens import booking_token
from recruitment.modules.screening.services.outreach import (
    active_mailbox,
    release_invite,
    simulated_mailbox,
)
from recruitment.modules.screening.services.question_sets import (
    configure_information,
    publish_questions,
)
from recruitment.modules.screening.services.reply_graph import ReplyDecision, handle_reply
from recruitment.modules.workflow.adapters.streams import StreamDispatch

ROOT = Path(__file__).resolve().parents[1]
NO_LINKS = DeleteConfirmation(confirmed=True, matches=0, applications=0)
pytestmark = pytest.mark.integration


class Documents:
    def read(self, content, mime_type, kind):
        assert mime_type == PDF
        assert content == b"test"
        document = (
            facts(minimum_months=36, relevant_months=36)
            if kind == "jd"
            else facts(
                phone="+91 98765 43210",
                employment=[employment("2021-01", "2024-01")],
                projects=[
                    {
                        "name": "Order tracking",
                        "contribution": "Designed order endpoints",
                        "implementation": "Built REST APIs",
                        "outcome": "Orders tracked",
                        "evidence": {"page": 1, "quote": "Built REST APIs"},
                    }
                ],
            )
        )
        return document, [Page(number=1, text="Built REST APIs")]


class Embeddings:
    def embed_document(self, text):
        assert text
        return padded_vector([1.0, *([0.0] * (NATIVE_DIMENSIONS - 1))])

    def embed_query(self, text):
        return self.embed_document(text)


class Decisions(SarvamDocuments):
    role_label = "equivalent"
    role_percent = 95

    def generate(self, result, instruction, content, **options):
        import json

        data = json.loads(content[0]["text"])
        if result is RoleAssessments:
            return result.model_validate(
                {
                    "items": [
                        {
                            "revision_id": item["revision_id"],
                            "role": self.role_label,
                            "percent": self.role_percent,
                            "rationale": "Equivalent API work.",
                            "relevant_employment": [0],
                        }
                        for item in data["compare"]
                    ]
                }
            )
        if result is ProjectAssessments:
            return result.model_validate(
                {
                    "items": [
                        {
                            "revision_id": item["revision_id"],
                            "depth": "concrete",
                            "rationale": "API ownership.",
                            "project_index": 0,
                            "role_percent": 80,
                        }
                        for item in data["compare"]
                    ]
                }
            )
        assert result is MatchGrade
        assert options["final"]
        return result.model_validate(
            {
                "score": "75.01",
                "depth_points": "24",
                "reason": "Documented backend work.",
                "evidence": [{"page": 1, "quote": "Built REST APIs"}],
                "gaps": [],
            }
        )


class ContradictoryRoleDecisions(Decisions):
    role_label = "unrelated"
    role_percent = 0


@pytest.fixture
def database():
    owner = os.environ["FRONTDESK_PHASE2_TEST_OWNER"]
    worker = os.environ["FRONTDESK_PHASE2_TEST_RUNTIME"]
    if any(
        conninfo.conninfo_to_dict(dsn).get("dbname") != "frontdesk_phase2_test"
        for dsn in (owner, worker)
    ):
        raise RuntimeError("Phase 2 tests require their dedicated database.")
    with psycopg.connect(owner, autocommit=True) as connection:
        present = connection.execute("SELECT to_regnamespace('frontdesk')").fetchone()
        if present == (None,):
            connection.execute((ROOT / "database/frontdesk/001_initial.sql").read_text())
        connection.execute((ROOT / "database/frontdesk/003_recruitment_access.sql").read_text())
        connection.execute((ROOT / "database/frontdesk/004_archive_match_cleanup.sql").read_text())
        connection.execute((ROOT / "database/frontdesk/005_ats.sql").read_text())
        connection.execute((ROOT / "database/frontdesk/007_screening_information.sql").read_text())
        connection.execute(
            (ROOT / "database/frontdesk/008_ats_interview_readiness.sql").read_text()
        )
        connection.execute((ROOT / "database/frontdesk/009_opening_details.sql").read_text())
        connection.execute("CREATE SCHEMA IF NOT EXISTS ats_checkpoints")
        connection.execute("GRANT USAGE ON SCHEMA ats_checkpoints TO frontdesk_recruitment")
        with psycopg.connect(
            owner,
            autocommit=True,
            row_factory=dict_row,
            options="-c search_path=ats_checkpoints,public",
        ) as checkpoints:
            PostgresSaver(checkpoints).setup()
            checkpoints.execute(
                """GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA ats_checkpoints
                   TO frontdesk_recruitment"""
            )
        password = conninfo.conninfo_to_dict(worker)["password"]
        connection.execute(
            sql.SQL("ALTER ROLE frontdesk_recruitment PASSWORD {}").format(sql.Literal(password))
        )
    return SharedDatabase(SecretStr(worker))


def tenant():
    return ActorIdentity(
        uuid4(),
        "Fictional company",
        "Asia/Kolkata",
        uuid4(),
        "Recruiter",
        f"{uuid4()}@example.com",
        uuid4(),
        "admin",
    )


def test_upload_trace_links_to_document_job(database, tmp_path):
    actor = tenant()
    storage = LocalAssets(tmp_path)
    intake = BulkIntake(database, storage)
    filename = "fictional-candidate-private.pdf"
    batch = intake.create(
        actor, CreateBatch(id=uuid4(), kind="cv", files=[FileInput(name=filename, size=4)])
    )
    file = UUID(batch["files"][0]["id"])
    exporter = InMemorySpanExporter()
    client = Langfuse(public_key="pk-upload-test", secret_key="sk-test", span_exporter=exporter)
    worker = JobWorker(
        database,
        storage,
        Documents(),
        Embeddings(),
        Matcher(database, Decisions(None, 1), Embeddings()),
    )
    worker.telemetry = client
    try:
        with trace_recruiter_action(client, "phase2.upload_document", actor.tenant_id, file):
            intake.upload(actor, batch["id"], file, b"test")
        assert worker.run_once()
        client.flush()
        spans = {span.name: span for span in exporter.get_finished_spans()}
        upload, parse = spans["phase2.upload_document"], spans["phase2.parse"]
        assert parse.context.trace_id == upload.context.trace_id
        assert parse.parent.span_id == upload.context.span_id
        assert all(filename not in span.to_json() for span in spans.values())
        assert all(str(actor.tenant_id) not in span.to_json() for span in spans.values())
    finally:
        client.shutdown()
    worker.telemetry = None
    assert worker.run_once()
    assert worker.run_once()


def test_bulk_pipeline_uses_locked_schema_and_scopes_every_pair(database, tmp_path):
    owner = tenant()
    other = tenant()
    storage = LocalAssets(tmp_path)
    intake = BulkIntake(database, storage)
    reviews = HRReview(database)
    model = ContradictoryRoleDecisions(None, 1)
    worker = JobWorker(
        database,
        storage,
        Documents(),
        Embeddings(),
        Matcher(database, model, Embeddings()),
    )

    def upload(kind, name):
        body = CreateBatch(
            id=uuid4(),
            kind=kind,
            files=[
                FileInput(name=name, size=4),
                FileInput(name="wrong.csv", size=4),
            ],
        )
        batch = intake.create(owner, body)
        assert intake.create(owner, body) == batch
        assert batch["files"][1]["status"] == "rejected"
        file = UUID(batch["files"][0]["id"])
        intake.upload(owner, body.id, file, b"test")
        intake.upload(owner, body.id, file, b"test")
        assert worker.run_once()
        with pytest.raises(AppError, match="not found"):
            intake.batch(other.tenant_id, body.id)
        return file, intake.details(owner.tenant_id, file)

    _, draft = upload("jd", "engineer.pdf")
    JobIndex(database).publish(
        owner.tenant_id, UUID(draft["opening_id"]), UUID(draft["revision_id"])
    )
    assert worker.run_once()
    assert worker.run_once()
    file, info = upload("cv", "candidate.pdf")
    assert info["status"] == "matching"
    assert info["contact_needed"]
    assert info["phone_e164"] == "+919876543210"
    assert info["experience"] == {"months": 36, "dates_incomplete": False}
    cv_revision_id = CandidateIntake(database).confirm(
        owner.tenant_id, file, ConfirmIdentity(name="Candidate Person", email="cv@example.com")
    )
    assert worker.run_once()
    with database.transaction() as connection:
        queued = match_runs(connection, owner.tenant_id, cv_revision_id, cv=True)[0]
        assert (queued["kind"], queued["status"], queued["checked"]) == ("cv", "queued", None)
    assert worker.run_once()
    with database.transaction() as connection:
        grading = match_runs(connection, owner.tenant_id, cv_revision_id, cv=True)[0]
        assert (grading["status"], grading["checked"], grading["finalists"]) == ("grading", 1, 1)
    assert worker.run_once()
    (result,) = reviews.matches(owner.tenant_id, 20, 0)
    assert float(result["score"]) == 75.01
    assert result["evidence"][0]["role"] == "related"
    assert result["evidence"][0]["model_role"] == "unrelated"
    assert result["evidence"][0]["model_role_percent"] == 0
    assert result["evidence"][0]["role_evidence"] == "project"
    assert result["evidence"][0]["role_citation"] == {"page": 1, "quote": "Built REST APIs"}
    assert not reviews.matches(other.tenant_id, 20, 0)
    cv, jd = result["resume_revision_id"], result["job_revision_id"]
    assert cv == cv_revision_id
    with database.transaction() as connection:
        detail = cv_revision(connection, owner.tenant_id, cv)
        assert detail["experience"] == info["experience"]
        finished = detail["match_run"]
        assert (finished["status"], finished["graded"], finished["matched"]) == ("complete", 1, 1)
        assert finished["completed_at"] >= finished["started_at"]
        assert not match_runs(connection, other.tenant_id, cv, cv=True)
    assert reviews.details(owner.tenant_id, cv, jd)["actionable"]
    assert reviews.matches_page(owner.tenant_id, 1, 1, jd=jd)["total"] == 1
    with pytest.raises(AppError, match="not found"):
        reviews.details(other.tenant_id, cv, jd)
    action = DecideMatch(decision="accept", reason="Relevant API contribution.")
    with database.transaction() as connection:
        connection.execute(
            "UPDATE frontdesk.cv_matches SET score=75 WHERE tenant_id=%s", (owner.tenant_id,)
        )
        below_cutoff = match_runs(connection, owner.tenant_id, cv, cv=True)[0]
        assert (below_cutoff["graded"], below_cutoff["matched"], below_cutoff["ready"]) == (1, 0, 0)
    assert not reviews.matches(owner.tenant_id, 20, 0)
    boundary_match = reviews.details(owner.tenant_id, cv, jd)
    assert not boundary_match["actionable"] and boundary_match["manual_accept_available"]
    with pytest.raises(AppError, match="unavailable"):
        reviews.decide(owner, cv, jd, action)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE frontdesk.cv_matches SET score=75.01 WHERE tenant_id=%s", (owner.tenant_id,)
        )
    with ThreadPoolExecutor(max_workers=2) as pool:
        decisions = list(pool.map(lambda _: reviews.decide(owner, cv, jd, action), range(2)))
    assert decisions[0] == decisions[1]
    assert decisions[0]["after_data"]["cv"] == str(cv)
    assert not reviews.matches(owner.tenant_id, 20, 0)
    with database.transaction() as connection:
        app = connection.execute(
            "SELECT stage FROM frontdesk.applications WHERE tenant_id=%s", (owner.tenant_id,)
        ).fetchone()
    assert app == {"stage": "shortlisted"}
    with database.transaction() as connection:
        connection.execute(
            """UPDATE frontdesk.resume_revisions SET embedding_model=%s
               WHERE tenant_id=%s AND id=%s""",
            (PREVIOUS_EMBEDDING_VERSION, owner.tenant_id, cv),
        )
        publication = connection.execute(
            """UPDATE frontdesk.job_revisions SET embedding_model=%s
               WHERE tenant_id=%s AND id=%s RETURNING published_at""",
            (PREVIOUS_EMBEDDING_VERSION, owner.tenant_id, jd),
        ).fetchone()
        assert queue_legacy_embeddings(connection) == 2
        assert queue_legacy_embeddings(connection) == 0
    assert worker.run_once()
    assert worker.run_once()
    assert not worker.run_once()
    with database.transaction() as connection:
        refreshed = connection.execute(
            """SELECT cv.embedding_model AS cv_model, jd.embedding_model AS jd_model,
                      jd.published_at
               FROM frontdesk.resume_revisions cv
               JOIN frontdesk.job_revisions jd ON jd.tenant_id=cv.tenant_id
               WHERE cv.tenant_id=%s AND cv.id=%s AND jd.id=%s""",
            (owner.tenant_id, cv, jd),
        ).fetchone()
        assert refreshed == {
            "cv_model": EMBEDDING_VERSION,
            "jd_model": EMBEDDING_VERSION,
            "published_at": publication["published_at"],
        }
        assert queue_legacy_embeddings(connection) == 0
    index = JobIndex(database)
    revision = index.revise(
        owner.tenant_id,
        UUID(draft["opening_id"]),
        jd,
        owner.member_id,
        facts(title="Backend API Engineer"),
    )
    index.publish(owner.tenant_id, UUID(draft["opening_id"]), revision)
    assert worker.run_once()
    assert not worker.run_once()
    (historical,) = reviews.matches(owner.tenant_id, 20, 0, mode="history")
    assert historical["job_revision_id"] == jd
    assert historical["decided"]
    assert historical["title"] == "Backend Engineer"

    model.role_percent = 62
    with database.transaction() as connection:
        save_pairs(
            connection,
            owner.tenant_id,
            [],
            [(cv, revision, {"kind": "retrieval", "rank": 1, "role": "uncertain"})],
            reverse=False,
        )
        request = uuid4()
        queued_rematch = request_rematch(connection, owner, cv, request)
        assert request_rematch(connection, owner, cv, request) == queued_rematch
        assert request_rematch(connection, owner, cv, uuid4()) == queued_rematch
    rematch_lease = worker.claim()
    assert rematch_lease is not None and rematch_lease.id == queued_rematch["id"]
    worker.process(rematch_lease)
    with database.transaction() as connection:
        connection.execute(
            """UPDATE frontdesk.workflow_jobs SET leased_until=now()-interval '1 second'
               WHERE tenant_id=%s AND id=%s""",
            (owner.tenant_id, rematch_lease.id),
        )
    assert worker.run_once()
    assert worker.run_once()
    assert not worker.run_once()
    (fresh_pair,) = reviews.matches_page(
        owner.tenant_id, 20, 0, mode="history", cv=cv, run=queued_rematch["id"]
    )["items"]
    assert fresh_pair["job_revision_id"] == revision
    assert fresh_pair["evidence"][0]["role"] == "adjacent"
    assert fresh_pair["rubric_version"] == GRADE_RUBRIC_VERSION
    assert reviews.details(owner.tenant_id, cv, jd)["decision"] == "accept"
    with database.transaction() as connection:
        latest = match_runs(connection, owner.tenant_id, cv, cv=True)[0]
        assert latest["rematch"] and latest["matched"] == 1

    _, next_draft = upload("jd", "backend-opening.pdf")
    next_job, next_revision = UUID(next_draft["opening_id"]), UUID(next_draft["revision_id"])
    index.publish(owner.tenant_id, next_job, next_revision)
    assert index.draft(owner.tenant_id, next_job)["publication_job"]["status"] == "queued"
    assert worker.run_once()
    assert index.draft(owner.tenant_id, next_job)["match_run"]["status"] == "queued"
    assert worker.run_once()
    running = index.draft(owner.tenant_id, next_job)["match_run"]
    assert (running["status"], running["checked"], running["finalists"]) == ("grading", 1, 1)
    assert worker.run_once()
    with database.transaction() as connection:
        completed = match_runs(connection, owner.tenant_id, next_revision)[0]
        assert (completed["status"], completed["graded"], completed["ready"]) == ("complete", 1, 1)
        assert not match_runs(connection, other.tenant_id, next_revision)
        jobs = list_jobs(
            connection,
            owner.tenant_id,
            JobCatalogQuery(q="backend", category="backend", sort="name", direction="asc", limit=1),
        )
        assert jobs["total"] == 2 and jobs["categories"] == [{"category": "backend", "total": 2}]
        assert jobs["items"][0]["name"] == "Backend API Engineer"
        opening_counts = {
            item["id"]: item["pipeline_counts"]
            for item in list_jobs(connection, owner.tenant_id, JobCatalogQuery())["items"]
        }
        assert opening_counts[UUID(draft["opening_id"])] == {"shortlisted": 1}
        assert opening_counts[next_job] == {"review": 1}
        assert not list_jobs(connection, other.tenant_id, JobCatalogQuery())["items"]
        cvs = list_cvs(connection, owner.tenant_id, CVCatalogQuery(q="Candidate Person"))
        assert (
            cvs["total"] == 1
            and cvs["items"][0]["accepted"][0]["opening_id"] == draft["opening_id"]
        )
        accepted_cv = cv_revision(connection, owner.tenant_id, cv)
        assert accepted_cv["phone_e164"] == "+919876543210"
        assert accepted_cv["accepted"][0]["job_revision_id"] == str(jd)
        assert accepted_cv["match_run"]["matched"] == 1
        assert accepted_cv["match_run"]["ready"] == 1
        original_run = next(
            run
            for run in match_runs(connection, owner.tenant_id, cv, cv=True)
            if not run["rematch"]
        )
        assert original_run["ready"] == 0
        assert list_cvs(connection, other.tenant_id, CVCatalogQuery())["total"] == 0
    assert intake.recent_page(owner.tenant_id, PageQuery(limit=1, offset=3))["total"] == 3

    with database.transaction() as connection:
        connection.execute(
            "UPDATE frontdesk.cv_matches SET score=65 WHERE tenant_id=%s AND job_revision_id=%s",
            (owner.tenant_id, next_revision),
        )
    low_grade = reviews.details(owner.tenant_id, cv, next_revision)
    assert not low_grade["actionable"] and low_grade["manual_accept_available"]
    assert not reviews.matches_page(owner.tenant_id, 20, 0, jd=next_revision)["items"]
    manual = DecideMatch(decision="accept", reason="Technical review passed.", manual_review=True)
    with pytest.raises(AppError, match="not found"):
        reviews.decide(other, cv, next_revision, manual)
    manual_reject = DecideMatch(
        decision="reject", reason="Insufficient evidence.", manual_review=True
    )
    with pytest.raises(AppError, match="only shortlist"):
        reviews.decide(owner, cv, next_revision, manual_reject)
    result = reviews.decide(owner, cv, next_revision, manual)
    assert reviews.decide(owner, cv, next_revision, manual) == result
    assert result["reason"] == "Technical review passed."
    assert result["actor_member_id"] == owner.member_id
    assert result["after_data"]["source"] == "manual_review"
    assert result["after_data"]["score"] == "65.00"
    shortlisted = reviews.details(owner.tenant_id, cv, next_revision)
    assert shortlisted["score"] == low_grade["score"] and shortlisted["decision"] == "accept"
    assert not shortlisted["manual_accept_available"]
    assert shortlisted["decision_source"] == "manual_review"

    with database.transaction() as connection:
        pending = request_rematch(connection, owner, cv, uuid4())
    lease = worker.claim()
    assert lease is not None and lease.id == pending["id"]
    with database.transaction() as connection:
        assert archive(connection, owner, "cv", file)["status"] == "archived"
    worker.execute(lease, None)
    assert not reviews.matches(owner.tenant_id, 20, 0)
    assert len(reviews.matches(owner.tenant_id, 20, 0, mode="history")) == 3
    with database.transaction() as connection:
        assert list_cvs(connection, owner.tenant_id, CVCatalogQuery())["total"] == 0
        assert (
            list_cvs(connection, owner.tenant_id, CVCatalogQuery(status="archived"))["total"] == 1
        )
        cv_impact = impact(
            connection, owner.tenant_id, document(connection, owner.tenant_id, "cv", file)
        )
        assert (cv_impact["can_delete"], cv_impact["matches"], cv_impact["applications"]) == (
            True,
            3,
            2,
        )
        with pytest.raises(AppError, match="changed"):
            request_deletion(connection, owner, "cv", file, NO_LINKS)
        with pytest.raises(psycopg.errors.InsufficientPrivilege), connection.transaction():
            connection.execute("DELETE FROM frontdesk.cv_matches WHERE false")

        impacted_jd = UUID(draft["opening_id"])
        assert archive(connection, owner, "jd", impacted_jd)["status"] == "archived"
        jd_counts = DeleteConfirmation(confirmed=True, matches=2, applications=1)
        connection.execute(
            "UPDATE frontdesk.applications SET stage='screening' WHERE tenant_id=%s",
            (owner.tenant_id,),
        )
        with pytest.raises(AppError, match="linked to a screening"):
            request_deletion(connection, owner, "jd", impacted_jd, jd_counts)
        connection.execute(
            "UPDATE frontdesk.applications SET stage='shortlisted' WHERE tenant_id=%s",
            (owner.tenant_id,),
        )
        assert (
            request_deletion(connection, owner, "jd", impacted_jd, jd_counts)["status"] == "queued"
        )
    assert worker.run_once()
    with database.transaction() as connection:
        (remaining_shortlist,) = cv_revision(connection, owner.tenant_id, cv)["accepted"]
        assert remaining_shortlist["job_revision_id"] == str(next_revision)
        assert connection.execute(
            "SELECT stage FROM frontdesk.applications WHERE tenant_id=%s", (owner.tenant_id,)
        ).fetchall() == [{"stage": "shortlisted"}]
        assert JobIndex(database).draft(owner.tenant_id, next_job)["published"]
        remaining = DeleteConfirmation(confirmed=True, matches=1, applications=1)
        assert request_deletion(connection, owner, "cv", file, remaining)["status"] == "queued"
    assert worker.run_once()
    assert not storage.path(owner.tenant_id, file).exists()
    assert not reviews.matches(owner.tenant_id, 20, 0, mode="history")


@pytest.mark.parametrize(("kind", "parse"), [("cv", True), ("jd", True), ("jd", False)])
def test_permanent_deletion_is_archive_only_and_removes_unused_content(
    database, tmp_path, kind, parse
):
    owner, other = tenant(), tenant()
    storage = LocalAssets(tmp_path)
    intake = BulkIntake(database, storage)
    batch = intake.create(
        owner,
        CreateBatch(
            id=uuid4(),
            kind=kind,
            files=[FileInput(name="unused.pdf", size=4)],
        ),
    )
    file = UUID(batch["files"][0]["id"])
    intake.upload(owner, batch["id"], file, b"test")
    worker = JobWorker(
        database,
        storage,
        Documents(),
        Embeddings(),
        Matcher(database, Decisions(None, 1), Embeddings()),
    )
    document_id = file
    cv = None
    if parse:
        assert worker.run_once()
        if kind == "jd":
            document_id = UUID(intake.details(owner.tenant_id, file)["opening_id"])
            assert worker.run_once()
            assert worker.run_once()
        else:
            cv = CandidateIntake(database).confirm(
                owner.tenant_id,
                file,
                ConfirmIdentity(name="Fictional unused CV", email="unused@example.com"),
            )
            assert worker.run_once()
            assert worker.run_once()
    with database.transaction() as connection:
        with pytest.raises(AppError, match="before deleting"):
            request_deletion(connection, owner, kind, document_id, NO_LINKS)
        with pytest.raises(AppError, match="not found"):
            archive(connection, other, kind, document_id)
        archive(connection, owner, kind, document_id)
        with pytest.raises(AppError, match="admin"):
            request_deletion(
                connection, replace(owner, role="recruiter"), kind, document_id, NO_LINKS
            )
        assert (
            request_deletion(connection, owner, kind, document_id, NO_LINKS)["status"] == "queued"
        )
        assert (
            request_deletion(connection, owner, kind, document_id, NO_LINKS)["status"] == "queued"
        )
        catalogue = (
            list_cvs(connection, owner.tenant_id, CVCatalogQuery(status="archived"))
            if kind == "cv"
            else list_jobs(connection, owner.tenant_id, JobCatalogQuery(status="archived"))
        )
        assert [row["id"] for row in catalogue["items"]] == [document_id]
    assert storage.path(owner.tenant_id, file).exists()
    assert worker.run_once()
    assert not worker.run_once()
    assert not storage.path(owner.tenant_id, file).exists()
    assert intake.batch(owner.tenant_id, batch["id"])["files"][0]["status"] == "deleted"
    with pytest.raises(AppError, match="not found"):
        intake.details(owner.tenant_id, file)
    with database.transaction() as connection:
        assert (
            request_deletion(connection, owner, kind, document_id, NO_LINKS)["status"] == "deleted"
        )
        if cv is not None:
            revision = connection.execute(
                """SELECT extracted_data,embedding,is_searchable FROM frontdesk.resume_revisions
                   WHERE tenant_id=%s AND id=%s""",
                (owner.tenant_id, cv),
            ).fetchone()
            assert revision == {"extracted_data": {}, "embedding": None, "is_searchable": False}


def test_expired_job_is_reclaimed_by_a_restarted_worker(database, tmp_path):
    actor = tenant()
    storage = LocalAssets(tmp_path)
    intake = BulkIntake(database, storage)
    batch = intake.create(
        actor, CreateBatch(id=uuid4(), kind="cv", files=[FileInput(name="cv.pdf", size=4)])
    )
    file = UUID(batch["files"][0]["id"])
    intake.upload(actor, batch["id"], file, b"test")
    first = JobWorker(
        database,
        storage,
        Documents(),
        Embeddings(),
        Matcher(database, Decisions(None, 1), Embeddings()),
    )
    lease = first.claim()
    assert lease and lease.attempts == 1
    with database.transaction() as connection:
        connection.execute(
            """UPDATE frontdesk.workflow_jobs SET leased_until=now()-interval '1 second'
               WHERE tenant_id=%s AND id=%s""",
            (actor.tenant_id, lease.id),
        )
    restarted = JobWorker(
        database,
        storage,
        Documents(),
        Embeddings(),
        Matcher(database, Decisions(None, 1), Embeddings()),
    )
    assert restarted.run_once()
    assert intake.details(actor.tenant_id, file)["status"] == "matching"
    cv = CandidateIntake(database).confirm(
        actor.tenant_id, file, ConfirmIdentity(name="Fictional CV", email="fictional@example.com")
    )
    assert restarted.run_once()
    assert restarted.run_once()
    with database.transaction() as connection:
        empty = cv_revision(connection, actor.tenant_id, cv)["match_run"]
        assert (empty["status"], empty["checked"], empty["graded"], empty["matched"]) == (
            "complete",
            0,
            0,
            0,
        )
    assert not restarted.run_once()


@pytest.mark.parametrize(
    ("with_information", "replace_captured_invite"),
    [(False, False), (True, False), (False, True)],
)
def test_ats_moves_from_upload_through_invite_and_booking(
    database, tmp_path, monkeypatch, with_information, replace_captured_invite
):
    class ScreeningDocuments(Documents):
        def read(self, content, mime_type, kind):
            document, pages = super().read(content, mime_type, kind)
            if kind == "cv" and with_information:
                document = document.model_copy(update={"phone": None})
                pages = [Page(number=1, text="Built REST APIs\nCurrent city: Pune")]
            return document, pages

    class ScreeningDecisions(Decisions):
        def generate(self, result, instruction, content, **options):
            if result is ReplyDecision:
                return ReplyDecision(intent="details")
            if result is InformationAnswers:
                data = json.loads(content[0]["text"])
                source = data["candidate_text"]
                matches = {
                    "phone": "+91 98765 43210",
                    "current_city": "Pune",
                    "notice_period": "30 days",
                }
                return InformationAnswers.model_validate(
                    {
                        "answers": [
                            {"field": field, "value": value, "quote": value}
                            for field, value in matches.items()
                            if field in data["requested_fields"] and value in source
                        ]
                    }
                )
            return super().generate(result, instruction, content, **options)

    sent = []
    send = ComposioMailbox.send

    def observe_send(adapter, mailbox, message, body):
        sent.append((message, body))
        return send(adapter, mailbox, message, body)

    monkeypatch.setattr(ComposioMailbox, "send", observe_send)
    owner, other = tenant(), tenant()
    settings = Settings.model_construct(
        composio_mode="fake",
        composio_test_sender="recruiting@example.com",
        screening_link_secret=SecretStr("fictional-screening-test-key" * 2),
        ats_dial_enabled=True,
    )
    storage = LocalAssets(tmp_path)
    intake = BulkIntake(database, storage)
    model = ScreeningDecisions(None, 1)
    worker = JobWorker(
        database,
        storage,
        ScreeningDocuments(),
        Embeddings(),
        Matcher(database, model, Embeddings()),
        settings=settings,
    )
    redis_url = os.environ.get("FRONTDESK_PHASE2_TEST_REDIS")
    dispatch = StreamDispatch(database, redis_url) if redis_url else None

    def work(queue):
        if dispatch:
            dispatch.publish_due(queue)
            assert dispatch.consume(queue, worker.run_once)
        else:
            assert worker.run_once()

    def upload(kind):
        batch = intake.create(
            owner, CreateBatch(id=uuid4(), kind=kind, files=[FileInput(name=f"{kind}.pdf", size=4)])
        )
        file = UUID(batch["files"][0]["id"])
        intake.upload(owner, batch["id"], file, b"test")
        work("files")
        return file, intake.details(owner.tenant_id, file)

    def reply(screening, body):
        message = uuid4()
        with database.transaction() as connection:
            connection.execute(
                """INSERT INTO frontdesk.email_messages (
                       tenant_id,id,thread_id,mailbox_id,direction,kind,provider_message_id,
                       internet_message_id,from_address,to_address,subject,body_text,
                       delivery_status,received_at
                   ) SELECT s.tenant_id,%s,t.id,t.mailbox_id,'inbound','candidate_reply',%s,
                        %s,c.email,b.mailbox_address,t.subject,%s,'received',now()
                   FROM frontdesk.screenings s
                   JOIN frontdesk.email_threads t
                     ON (t.tenant_id,t.id)=(s.tenant_id,s.email_thread_id)
                   JOIN frontdesk.mailbox_connections b
                     ON (b.tenant_id,b.id)=(t.tenant_id,t.mailbox_id)
                   JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(s.tenant_id,s.candidate_id)
                   WHERE s.tenant_id=%s AND s.id=%s""",
                (
                    message,
                    str(message),
                    f"<{message}@example.com>",
                    body,
                    owner.tenant_id,
                    screening,
                ),
            )
        handle_reply(database, model, owner.tenant_id, screening, message)
        handle_reply(database, model, owner.tenant_id, screening, message)
        return message

    try:
        _, jd = upload("jd")
        opening = UUID(jd["opening_id"])
        work("files")
        work("files")
        file, _ = upload("cv")
        cv = CandidateIntake(database).confirm(
            owner.tenant_id,
            file,
            ConfirmIdentity(name="Fictional CV", email="fictional@example.com"),
        )
        for _ in range(3):
            work("files")
        assert pipeline(database, owner.tenant_id, PipelineQuery())["counts"] == {"review": 1}
        HRReview(database).decide(
            owner,
            cv,
            UUID(jd["revision_id"]),
            DecideMatch(decision="accept", reason="Documented API ownership."),
        )
        (application,) = pipeline(database, owner.tenant_id, PipelineQuery())["items"]
        app_id = application["id"]
        assert application["step"] == "shortlisted"
        with pytest.raises(AppError, match="not found"):
            application_details(database, other.tenant_id, app_id)
        publish_questions(
            database,
            owner,
            QuestionSetInput.model_validate(
                {
                    "name": "Backend screening",
                    "opening_id": opening,
                    "questions": [
                        {
                            "prompt_text": "How did you test the API?",
                            "category": "technical",
                            "rubric": [
                                {
                                    "description": "Explains test coverage and boundary cases",
                                    "points": 100,
                                }
                            ],
                        }
                    ],
                }
            ),
        )
        if with_information:
            configure_information(
                database,
                owner.tenant_id,
                opening,
                InformationSettings(fields={"current_city", "notice_period"}),
            )
        invite = release_invite(database, settings, owner, app_id)
        assert release_invite(database, settings, owner, app_id)["id"] == invite["id"]
        work("email")
        details = application_details(database, owner.tenant_id, app_id)
        assert details["step"] == "waiting"
        assert details["invite_status"] == "captured"
        assert any(
            event["after_data"]["action"] == "captured"
            for event in details["events"]
            if event["event_type"] == "ats.email"
        )
        if replace_captured_invite:
            with pytest.raises(AppError, match="Enable live email delivery"):
                release_invite(database, settings, owner, app_id, replace_test=True)
            live = settings.model_copy(update={"composio_mode": "live"})
            assert release_invite(database, live, owner, app_id)["id"] == invite["id"]
            with pytest.raises(AppError, match="Connect the recruiting inbox"):
                release_invite(database, live, owner, app_id, replace_test=True)
            save_mailbox(
                database, owner, "recruiting@example.com", "ca_replacement_test", user_id(owner)
            )
            released = release_invite(database, live, owner, app_id, replace_test=True)
            assert released["id"] != invite["id"]
            assert (
                release_invite(database, live, owner, app_id, replace_test=True)["id"]
                == (released["id"])
            )
            details = application_details(database, owner.tenant_id, app_id)
            assert details["invite_status"] == "queued"
            assert {
                event["after_data"]["action"]
                for event in details["events"]
                if event["event_type"] == "ats.email"
            } == {"queued", "captured"}
            with database.transaction() as connection:
                record = connection.execute(
                    """SELECT s.status,c.composio_connected_account_id,m.id AS message_id
                       FROM frontdesk.screenings s JOIN frontdesk.email_threads t
                         ON (t.tenant_id,t.id)=(s.tenant_id,s.email_thread_id)
                       JOIN frontdesk.mailbox_connections c
                         ON (c.tenant_id,c.id)=(t.tenant_id,t.mailbox_id)
                       JOIN frontdesk.email_messages m
                         ON (m.tenant_id,m.thread_id)=(t.tenant_id,t.id)
                       WHERE s.tenant_id=%s AND s.id=%s AND m.kind='invite'""",
                    (owner.tenant_id, released["id"]),
                ).fetchone()
                assert record["status"] == "invited"
                assert record["composio_connected_account_id"] == "ca_replacement_test"
                previous = connection.execute(
                    "SELECT status FROM frontdesk.screenings WHERE tenant_id=%s AND id=%s",
                    (owner.tenant_id, invite["id"]),
                ).fetchone()
                assert previous["status"] == "cancelled"

            # A recent capture from the same sender must not consume the live rate limit.
            class BusinessHours(datetime):
                @classmethod
                def now(cls, tz=None):
                    return datetime(2026, 12, 17, 10, tzinfo=UTC).astimezone(tz)

            with monkeypatch.context() as local:
                local.setattr(screening_mail_jobs, "datetime", BusinessHours)
                local.setattr(
                    ComposioMailbox,
                    "send",
                    lambda *_: {
                        "id": "fictional-gmail-message",
                        "threadId": "fictional-gmail-thread",
                    },
                )
                screening_mail_jobs.ScreeningMailJobs(database, live).send(
                    owner.tenant_id, released["id"], record["message_id"]
                )
            details = application_details(database, owner.tenant_id, app_id)
            assert details["invite_status"] == "sent"
            assert {
                event["after_data"]["action"]
                for event in details["events"]
                if event["event_type"] == "ats.email"
            } == {"sent", "captured"}
            return
        if with_information:
            details = application_details(database, owner.tenant_id, app_id)
            assert details["information_pending"] == ["phone", "notice_period"]
            assert details["information_answers"] == {"current_city": "Pune"}
            assert "+91" in sent[-1][1] and "notice period" in sent[-1][1]
            assert "screening-booking/" not in sent[-1][1] and "current city" not in sent[-1][1]
            with database.transaction() as connection:
                original_expiry = connection.execute(
                    "SELECT booking_token_expires_at FROM frontdesk.screenings WHERE id=%s",
                    (invite["id"],),
                ).fetchone()["booking_token_expires_at"]
            held = booking_token(
                settings.screening_link_secret.get_secret_value(), invite["id"], original_expiry
            )
            with pytest.raises(AppError):
                preview(database, settings, held)
            partial = reply(invite["id"], "My number is +91 98765 43210.\n> Notice is 30 days")
            work("email")
            details = application_details(database, owner.tenant_id, app_id)
            assert details["information_pending"] == ["notice_period"]
            assert details["information_answers"]["phone"] == "+919876543210"
            assert sent[-1][0]["in_reply_to"] == f"<{partial}@example.com>"
            assert "notice period" in sent[-1][1] and "+91" not in sent[-1][1]
            final = reply(invite["id"], "My notice period is 30 days.")
            work("email")
            assert sent[-1][0]["kind"] == f"details_complete:{final}"
            assert "screening-booking/" in sent[-1][1]
            assert (
                application_details(database, owner.tenant_id, app_id)["information_pending"] == []
            )
        with database.transaction() as connection:
            screening = connection.execute(
                "SELECT booking_token_expires_at FROM frontdesk.screenings WHERE id=%s",
                (invite["id"],),
            ).fetchone()
            token = booking_token(
                settings.screening_link_secret.get_secret_value(),
                invite["id"],
                screening["booking_token_expires_at"],
            )
        starts_at = preview(database, settings, token)["slots"][-1]
        booked = book(
            database,
            settings,
            token,
            BookScreening(
                starts_at=starts_at,
                phone="+919876543210",
                consent=True,
            ),
        )
        assert booked == {"starts_at": starts_at, "status": "booked"}
        work("email")
        details = application_details(database, owner.tenant_id, app_id)
        assert details["step"] == "scheduled"
        assert details["screening_starts_at"] == starts_at
        assert details["screening_consent_at"] is not None
        assert details["automatic_call_scheduled"]
        assert not details["screening_slot_active"]
        assert any(event["event_type"] == "ats.booking" for event in details["events"])
        with database.transaction() as connection:
            dial = connection.execute(
                """SELECT id,status,run_at FROM frontdesk.workflow_jobs
                   WHERE tenant_id=%s AND job_type='dial_attempt'""",
                (owner.tenant_id,),
            ).fetchone()
            assert dial and dial["status"] == "queued"
            assert dial["run_at"] == starts_at
        if dispatch:
            with database.transaction() as connection:
                connection.execute(
                    "UPDATE frontdesk.workflow_jobs SET run_at=now() WHERE tenant_id=%s AND id=%s",
                    (owner.tenant_id, dial["id"]),
                )
            consumed = []

            def inspect_job(tenant_id, job_id):
                consumed.append((tenant_id, job_id))
                return True

            dispatch.publish_due("screening")
            assert dispatch.consume("screening", inspect_job)
            assert consumed == [(owner.tenant_id, dial["id"])]
            with database.transaction() as connection:
                connection.execute(
                    "UPDATE frontdesk.workflow_jobs SET run_at=%s WHERE tenant_id=%s AND id=%s",
                    (dial["run_at"], owner.tenant_id, dial["id"]),
                )
        if with_information:
            with database.transaction() as connection:
                connection.execute(
                    """UPDATE frontdesk.screenings
                       SET status='completed',grading_status='ready',grading_revision=1,
                           graded_at=now(),finalized_at=now(),overall_score=70.00
                       WHERE tenant_id=%s AND id=%s""",
                    (owner.tenant_id, invite["id"]),
                )
            detail = application_details(database, owner.tenant_id, app_id)
            assert detail["interview_score"] == 75 and not detail["interview_ready"]
            with database.transaction() as connection:
                connection.execute(
                    "UPDATE frontdesk.screenings SET overall_score=70.02 "
                    "WHERE tenant_id=%s AND id=%s",
                    (owner.tenant_id, invite["id"]),
                )
            detail = application_details(database, owner.tenant_id, app_id)
            assert str(detail["interview_score"]) == "75.01" and detail["interview_ready"]
            assert (
                pipeline(database, owner.tenant_id, PipelineQuery(interview_ready=True))["total"]
                == 1
            )
    finally:
        if dispatch:
            dispatch.redis.close()


def test_connected_gmail_keeps_the_simulated_mailbox_separate(database):
    owner, other = tenant(), tenant()
    sender = "recruiting@example.com"
    with database.transaction() as connection:
        member = ensure_member(connection, owner)
        simulated = simulated_mailbox(connection, owner.tenant_id, member, sender)
        assert simulated["mailbox_address"] == sender
    save_mailbox(database, owner, sender, "ca_fictional_provider", user_id(owner))
    with database.transaction() as connection:
        current = active_mailbox(connection, owner.tenant_id)
        still_simulated = simulated_mailbox(connection, owner.tenant_id, member, sender)
        assert current["mailbox_address"] == sender
        assert current["composio_connected_account_id"] == "ca_fictional_provider"
        assert still_simulated["id"] == simulated["id"]
        assert current["id"] != still_simulated["id"]
        assert active_mailbox(connection, other.tenant_id) is None


def test_connected_mailboxes_coexist_and_sender_can_change(database, monkeypatch):
    owner, other = tenant(), tenant()
    save_mailbox(database, owner, "gmail@example.com", "ca_gmail", user_id(owner))
    save_mailbox(database, owner, "outlook@example.com", "ca_outlook", user_id(owner), "outlook")
    with database.transaction() as connection:
        rows = connection.execute(
            "SELECT * FROM frontdesk.mailbox_connections WHERE tenant_id=%s ORDER BY provider",
            (owner.tenant_id,),
        ).fetchall()
        assert [row["status"] for row in rows] == ["active", "active"]
        assert active_mailbox(connection, owner.tenant_id)["id"] == rows[0]["id"]
    with pytest.raises(AppError, match="Connect this mailbox first"):
        select_primary(database, other, rows[1]["id"])
    select_primary(database, owner, rows[1]["id"])
    for slug, account in (
        ("GMAIL_NEW_GMAIL_MESSAGE", "ca_gmail"),
        ("OUTLOOK_MESSAGE_TRIGGER", "ca_outlook"),
        ("OUTLOOK_MESSAGE_TRIGGER", "ca_gmail"),
    ):
        queue(
            database,
            {
                "type": "composio.trigger.message",
                "metadata": {"trigger_slug": slug, "connected_account_id": account},
                "data": {"id": "message"},
            },
        )
    with database.transaction() as connection:
        assert active_mailbox(connection, owner.tenant_id)["id"] == rows[1]["id"]
        assert (
            connection.execute(
                "SELECT status FROM frontdesk.mailbox_connections WHERE tenant_id=%s AND id=%s",
                (owner.tenant_id, rows[0]["id"]),
            ).fetchone()["status"]
            == "active"
        )
        replies = connection.execute(
            """SELECT payload FROM frontdesk.workflow_jobs WHERE tenant_id=%s
               AND job_type='process_email'""",
            (owner.tenant_id,),
        ).fetchall()
        assert {row["payload"]["mailbox"] for row in replies} == {str(row["id"]) for row in rows}
        assert len(replies) == 2
    from recruitment.modules.email.services import mailbox_connection

    disconnected = []

    class Adapter:
        def disconnect(self, account_id):
            disconnected.append(account_id)

    monkeypatch.setattr(mailbox_connection, "mailer", lambda _: Adapter())
    outcome = mailbox_connection.disconnect(
        database, Settings.model_construct(), owner, rows[1]["id"]
    )
    assert outcome["provider_disconnected"]
    assert disconnected == ["ca_outlook"]
    with database.transaction() as connection:
        assert active_mailbox(connection, owner.tenant_id)["id"] == rows[0]["id"]


def test_candidate_missing_details_create_new_revision_and_enqueue_matching(database, tmp_path):
    owner, other = tenant(), tenant()
    storage = LocalAssets(tmp_path)
    intake = BulkIntake(database, storage)
    worker = JobWorker(
        database,
        storage,
        Documents(),
        Embeddings(),
        Matcher(database, ContradictoryRoleDecisions(None, 1), Embeddings()),
    )
    batch = CreateBatch(id=uuid4(), kind="cv", files=[FileInput(name="candidate.pdf", size=4)])
    result = intake.create(owner, batch)
    file = UUID(result["files"][0]["id"])
    intake.upload(owner, batch.id, file, b"test")
    for _ in range(3):
        with database.transaction() as connection:
            queued = connection.execute(
                """SELECT id FROM frontdesk.workflow_jobs WHERE tenant_id=%s AND status='queued'
                   ORDER BY run_at,id LIMIT 1""",
                (owner.tenant_id,),
            ).fetchone()
        assert queued is not None and worker.run_once(owner.tenant_id, queued["id"])
    revision = UUID(intake.details(owner.tenant_id, file)["revision_id"])
    details = CandidateDetails(
        name="Sample Candidate",
        email="sample@example.com",
        total_months=36,
        note="Confirmed API project responsibilities.",
    )
    with database.transaction() as connection:
        assert (
            list_cvs(connection, owner.tenant_id, CVCatalogQuery(needs_details=True))["total"] == 1
        )
    with pytest.raises(AppError, match="not found"):
        save_details(database, other, revision, details)
    corrected = save_details(database, owner, revision, details)["revision_id"]
    assert corrected != revision
    with database.transaction() as connection:
        new = cv_revision(connection, owner.tenant_id, corrected)
        old = cv_revision(connection, owner.tenant_id, revision)
        assert new["hr_details"]["total_months"] == 36
        assert new["hr_details"]["note"] == details.note
        assert new["facts"]["email"] == "sample@example.com"
        assert old["hr_details"] is None
        assert not old["indexed"]
        job = connection.execute(
            "SELECT status FROM frontdesk.workflow_jobs WHERE tenant_id=%s AND dedupe_key=%s",
            (owner.tenant_id, f"phase2:index-cv:{corrected}"),
        ).fetchone()
        assert job["status"] == "queued"


def test_catalogue_retrieval_and_grading_limits(database, tmp_path):
    owner = tenant()
    intake = BulkIntake(database, LocalAssets(tmp_path))
    intake.create(
        owner, CreateBatch(id=uuid4(), kind="cv", files=[FileInput(name="cv.pdf", size=1)])
    )
    target = uuid4()
    cv_facts = facts(employment=[employment("2021-01", "2024-01")])
    job_facts = data_payload(facts(), [])
    vector = padded_vector([1.0, *([0.0] * (NATIVE_DIMENSIONS - 1))])
    distractor = padded_vector([0.0, 1.0, *([0.0] * (NATIVE_DIMENSIONS - 2))])
    with database.transaction() as connection:
        openings = connection.execute(
            """INSERT INTO frontdesk.job_openings (tenant_id,title,status)
               SELECT %s,'Unrelated opening','open' FROM generate_series(1,999)
               RETURNING id""",
            (owner.tenant_id,),
        ).fetchall()
        wanted = connection.execute(
            """INSERT INTO frontdesk.job_openings (tenant_id,title,status)
               VALUES (%s,'Equivalent engineer','open') RETURNING id""",
            (owner.tenant_id,),
        ).fetchone()
        with connection.cursor() as cursor:
            cursor.executemany(
                """INSERT INTO frontdesk.job_revisions
                   (tenant_id,id,opening_id,authored_by_member_id,revision,description_text,
                    extracted_data,search_text,embedding,embedding_model,published_at,is_searchable)
                   VALUES (%s,%s,%s,%s,1,'Fictional JD',%s,%s,%s::vector,%s,now(),true)""",
                [
                    (
                        owner.tenant_id,
                        uuid4(),
                        row["id"],
                        owner.member_id,
                        Jsonb(job_facts),
                        "landscaping",
                        distractor,
                        EMBEDDING_VERSION,
                    )
                    for row in openings
                ]
                + [
                    (
                        owner.tenant_id,
                        target,
                        wanted["id"],
                        owner.member_id,
                        Jsonb(job_facts),
                        "software development engineer FastAPI",
                        vector,
                        EMBEDDING_VERSION,
                    )
                ],
            )
        candidates = connection.execute(
            """INSERT INTO frontdesk.candidates (tenant_id,email,full_name)
               SELECT %s, 'fictional-' || gen_random_uuid() || '@example.com', 'Fictional CV'
               FROM generate_series(1,100) RETURNING id""",
            (owner.tenant_id,),
        ).fetchall()
        source = connection.execute(
            """INSERT INTO frontdesk.assets
               (tenant_id,kind,storage_backend,bucket,object_key,mime_type,byte_length,sha256)
               VALUES (%s,'cv','local','test',%s,'application/pdf',4,%s) RETURNING id""",
            (owner.tenant_id, str(uuid4()), bytes(32)),
        ).fetchone()
        cv_ids = [uuid4() for _ in candidates]
        with connection.cursor() as cursor:
            cursor.executemany(
                """INSERT INTO frontdesk.resume_revisions
                   (tenant_id,id,candidate_id,source_asset_id,revision,extraction_status,
                    extracted_data,search_text,embedding,embedding_model,is_searchable)
                   VALUES (%s,%s,%s,%s,1,'ready',%s,'software engineer',%s::vector,%s,true)""",
                [
                    (
                        owner.tenant_id,
                        cv,
                        row["id"],
                        source["id"],
                        Jsonb(data_payload(cv_facts, [])),
                        vector,
                        EMBEDDING_VERSION,
                    )
                    for cv, row in zip(cv_ids, candidates, strict=True)
                ],
            )
        retrieved = retrieve(connection, owner.tenant_id, query_terms(cv_facts), vector, jobs=True)
    assert len(retrieved) == 30
    assert target in {row["id"] for row in retrieved}
    matcher = Matcher(database, Decisions(None, 1), Embeddings())
    exporter = InMemorySpanExporter()
    client = Langfuse(
        public_key="pk-ranked-retrieval-test",
        secret_key="sk-test",
        span_exporter=exporter,
        tracing_enabled=True,
    )
    first_cv, *remaining_cvs = cv_ids
    try:
        with trace_job(
            client,
            uuid4(),
            owner.tenant_id,
            {"action": "retrieve_cv", "revision": str(first_cv)},
            attempts=1,
            queue_delay_ms=0,
        ):
            _, first_finalists, uncertain = matcher.shortlist(
                owner.tenant_id, first_cv, reverse=False
            )
        client.flush()
        spans = {span.name: span for span in exporter.get_finished_spans()}
        retrieval = spans["phase2.hybrid_retrieval"]
        shortlist = spans["phase2.shortlist"]
        assert retrieval.parent.span_id == shortlist.context.span_id
        inputs = json.loads(retrieval.attributes[LangfuseOtelSpanAttributes.OBSERVATION_INPUT])
        result = json.loads(retrieval.attributes[LangfuseOtelSpanAttributes.OBSERVATION_OUTPUT])
        decision = json.loads(shortlist.attributes[LangfuseOtelSpanAttributes.OBSERVATION_OUTPUT])
        assert inputs["top_k"] == result["retrieved"] == 30
        assert [item["rank"] for item in result["documents"]] == list(range(1, 31))
        assert [item["revision_id"] for item in result["documents"]] == [
            str(row["id"]) for row in retrieved
        ]
        assert result["documents"][0]["score"] == float(retrieved[0]["retrieval_score"])
        assert [item["revision_id"] for item in decision["candidates"]] == [
            item["revision_id"] for item in result["documents"]
        ]
        assert decision["finalists"] == [str(jd) for _, jd, _ in first_finalists]
        assert target in {jd for _, jd, _ in first_finalists}
        assert not uncertain
    finally:
        client.shutdown()
    finalist_count = len(first_finalists)
    for cv in remaining_cvs:
        _, finalists, uncertain = matcher.shortlist(owner.tenant_id, cv, reverse=False)
        assert not uncertain
        assert target in {jd for _, jd, _ in finalists}
        finalist_count += len(finalists)
    assert finalist_count == 500


def test_openings_live_in_frontdesk_and_keep_their_state_through_publication(database):
    actor = tenant()
    openings = FrontdeskOpenings(database)
    details = JobDetails(
        department="Engineering",
        location="Ahmedabad, India",
        total_experience_years=3,
        candidate_requirements="Python and PostgreSQL",
    )
    payload = OpeningCreate(
        title="Backend Engineer",
        job_description="Build and run the hiring APIs for the recruitment team.",
        details=details,
        questions=["Why do you want this role?"],
    )
    created, is_new = openings.create(actor, payload, "request-key-0001")
    opening = created["id"]
    assert is_new
    assert (created["status"], created["revision"], created["source_revision"]) == ("active", 1, 1)
    assert created["details"]["department"] == "Engineering"
    assert created["questions"] == ["Why do you want this role?"]
    assert created["documents"] == []

    again, is_new = openings.create(actor, payload, "request-key-0001")
    assert not is_new and again["id"] == opening
    with pytest.raises(AppError) as conflict:
        openings.create(actor, payload.model_copy(update={"title": "Other"}), "request-key-0001")
    assert conflict.value.code == "IDEMPOTENCY_CONFLICT"

    listing = openings.list_openings(actor.tenant_id, 20, 0, None)
    assert [item["id"] for item in listing["items"]] == [opening]
    assert openings.list_openings(actor.tenant_id, 20, 0, "paused")["items"] == []
    assert openings.read(actor.tenant_id, opening)["title"] == "Backend Engineer"
    with database.transaction() as connection:
        queued = connection.execute(
            """SELECT count(*) AS total FROM frontdesk.workflow_jobs
               WHERE tenant_id=%s AND payload->>'action'='publish'""",
            (actor.tenant_id,),
        ).fetchone()
        assert queued["total"] == 1

    changed = OpeningUpdate(
        expected_revision=1,
        title="Senior Backend Engineer",
        job_description="Build and run the hiring APIs and lead the platform work.",
        details=details,
        questions=[],
    )
    edited = openings.update(actor, opening, changed)
    assert (edited["revision"], edited["source_revision"]) == (2, 2)
    with pytest.raises(AppError) as stale:
        openings.update(actor, opening, changed)
    assert stale.value.code == "OPENING_REVISION_CONFLICT"
    display_only = changed.model_copy(
        update={
            "expected_revision": 2,
            "details": details.model_copy(update={"location": "Remote"}),
        }
    )
    shown = openings.update(actor, opening, display_only)
    assert (shown["revision"], shown["source_revision"]) == (3, 2)
    assert shown["details"]["location"] == "Remote"

    paused = openings.action(actor, opening, OpeningAction(action="pause", expected_revision=3))
    assert (paused["status"], paused["revision"]) == ("paused", 4)
    with database.transaction() as connection:
        latest = connection.execute(
            """SELECT * FROM frontdesk.job_revisions WHERE tenant_id=%s AND opening_id=%s
               ORDER BY revision DESC LIMIT 1""",
            (actor.tenant_id, opening),
        ).fetchone()
        finish_publication(
            connection,
            actor.tenant_id,
            latest["id"],
            latest,
            "senior backend engineer",
            "[" + ",".join(["0.1"] * 1536) + "]",
        )
    assert openings.read(actor.tenant_id, opening)["status"] == "paused"
    with pytest.raises(AppError) as twice:
        openings.action(actor, opening, OpeningAction(action="pause", expected_revision=4))
    assert twice.value.code == "INVALID_OPENING_TRANSITION"
    resumed = openings.action(actor, opening, OpeningAction(action="continue", expected_revision=4))
    assert (resumed["status"], resumed["revision"]) == ("active", 5)
    with database.transaction() as connection:
        stored = connection.execute(
            "SELECT status FROM frontdesk.job_openings WHERE tenant_id=%s AND id=%s",
            (actor.tenant_id, opening),
        ).fetchone()
    assert stored["status"] == "open"
    closed = openings.action(actor, opening, OpeningAction(action="close", expected_revision=5))
    assert closed["status"] == "closed"
    with pytest.raises(AppError) as locked:
        openings.update(actor, opening, changed.model_copy(update={"expected_revision": 6}))
    assert locked.value.code == "OPENING_CLOSED"


def test_uploaded_jd_drafts_stay_out_of_the_openings_list(database):
    actor = tenant()
    opening, revision = uuid4(), uuid4()
    with database.transaction() as connection:
        member = ensure_member(connection, actor)
        connection.execute(
            """INSERT INTO frontdesk.job_openings (tenant_id,id,owner_member_id,title)
               VALUES (%s,%s,%s,'Uploaded role')""",
            (actor.tenant_id, opening, member),
        )
        connection.execute(
            """INSERT INTO frontdesk.job_revisions
               (tenant_id,id,opening_id,authored_by_member_id,revision,description_text,
                extracted_data,extractor_version,shortlist_threshold)
               VALUES (%s,%s,%s,%s,1,'Uploaded text','{}','document-facts-v1',75)""",
            (actor.tenant_id, revision, opening, member),
        )
    openings = FrontdeskOpenings(database)
    assert openings.list_openings(actor.tenant_id, 20, 0, None)["items"] == []
    with pytest.raises(AppError) as hidden:
        openings.read(actor.tenant_id, opening)
    assert hidden.value.status == 404


def test_opening_routes_validate_responses_and_enforce_the_edit_counter(database):
    import warnings

    # fastapi 0.162 emits an OpenTelemetry DeprecationWarning on import; the repo turns warnings
    # into errors, so import it here instead of failing collection of the whole module.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        from fastapi import FastAPI
        from fastapi.responses import JSONResponse
        from fastapi.testclient import TestClient

        from recruitment.common.api.dependencies import hr_identity
        from recruitment.modules.auth.routes.dependencies import principal
        from recruitment.modules.openings.routes import opening_routes

    actor = tenant()

    class Tenants:
        @contextmanager
        def scope(self, *_):
            yield None

    app = FastAPI()
    app.state.container = SimpleNamespace(tenants=Tenants())
    app.state.phase2 = SimpleNamespace(database=database)
    app.dependency_overrides[principal] = lambda: Principal(actor.user_id, UUID(int=0))
    app.dependency_overrides[hr_identity] = lambda: actor

    @app.exception_handler(AppError)
    async def application_error(request, exc):
        return JSONResponse({"code": exc.code}, status_code=exc.status)

    app.include_router(opening_routes.router)
    client = TestClient(app)
    root = f"/api/v1/tenants/{actor.tenant_id}/openings"
    body = {
        "title": "Platform Engineer",
        "job_description": "Own the platform that runs the recruitment product.",
        "details": {"department": "Engineering", "headcount": 2},
        "questions": ["Tell us about a system you ran."],
    }
    created = client.post(root, json=body, headers={"Idempotency-Key": "route-key-0001"})
    assert created.status_code == 201
    opening = created.json()
    assert (opening["status"], opening["revision"], opening["details"]["headcount"]) == (
        "active",
        1,
        2,
    )
    replay = client.post(root, json=body, headers={"Idempotency-Key": "route-key-0001"})
    assert replay.status_code == 200 and replay.json()["id"] == opening["id"]
    assert client.post(root, files={"files": ("jd.pdf", b"x", "application/pdf")}).status_code in {
        409,
        422,
    }

    listing = client.get(root, params={"status": "active"}).json()
    assert [item["id"] for item in listing["items"]] == [opening["id"]]
    assert client.get(f"{root}/{opening['id']}").json()["title"] == "Platform Engineer"
    assert client.get(f"{root}/{uuid4()}").status_code == 404
    assert client.get(f"{root}/{opening['id']}/documents").json() == {"items": []}

    edit = {**body, "expected_revision": 1, "title": "Staff Platform Engineer"}
    assert client.patch(f"{root}/{opening['id']}", json=edit).json()["revision"] == 2
    stale = client.patch(f"{root}/{opening['id']}", json=edit)
    assert (stale.status_code, stale.json()["code"]) == (409, "OPENING_REVISION_CONFLICT")
    paused = client.post(
        f"{root}/{opening['id']}/actions", json={"action": "pause", "expected_revision": 2}
    )
    assert (paused.status_code, paused.json()["status"]) == (200, "paused")
    documents = client.post(
        f"{root}/{opening['id']}/documents",
        files={"files": ("jd.pdf", b"x", "application/pdf")},
        data={"expected_revision": "3"},
    )
    assert (documents.status_code, documents.json()["code"]) == (
        409,
        "OPENING_DOCUMENTS_UNAVAILABLE",
    )
