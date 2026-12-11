"""Lease only Phase 2 jobs in the queue shared with the voice agent."""

import hashlib
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Event, Thread
from typing import Literal
from uuid import UUID, uuid4
from zipfile import BadZipFile

from langfuse import Langfuse

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.database import LocalAssets, SharedDatabase, lock
from recruitment.common.services.observability import Observation, annotate, observe
from recruitment.core.errors import AppError, ProviderError
from recruitment.modules.bulk_intake.models.records import read_asset, update_asset
from recruitment.modules.bulk_intake.services.archive import purge_document
from recruitment.modules.bulk_intake.services.job_tracing import trace_job
from recruitment.modules.cv_matching.adapters.embeddings import SarvamEmbeddings
from recruitment.modules.cv_matching.models.embedding_refresh import (
    legacy_embedding_source,
    replace_legacy_embedding,
)
from recruitment.modules.cv_matching.models.match_runs import record_progress, resume_selection
from recruitment.modules.cv_matching.models.revisions import mark_grading_complete, revision_row
from recruitment.modules.cv_matching.services.matching import (
    Matcher,
    facts_for,
    indexed_cv,
    save_grade,
    save_pairs,
    search_content,
)
from recruitment.modules.document_processing.services.processor import DocumentProcessor
from recruitment.modules.jd_indexing.services.publication import create_draft, finish_publication

logger = logging.getLogger(__name__)
JOB_TYPES = ("index_jd", "match_cv", "match_new_jd")
LEASE_SECONDS = 300
FILE_REJECTIONS = {
    "EMPTY_DOCUMENT",
    "WRONG_DOCUMENT_TYPE",
    "UNSUPPORTED_FILE",
    "FILE_SIZE",
    "INVALID_DOCUMENT",
    "ACTIVE_DOCUMENT_CONTENT",
    "DOCUMENT_RENDER_FAILED",
    "UNSAFE_DOCUMENT_PATH",
    "INVALID_CONVERTED_DOCUMENT",
    "UNSAFE_FILE",
    "PDF_SANITIZATION_FAILED",
    "DOCUMENT_PAGE_LIMIT",
    "DOCUMENT_PIXEL_LIMIT",
    "INVALID_FILE",
    "CONVERSION_FAILED",
    "CONVERTED_FILE_TOO_LARGE",
    "EXTRACTED_TEXT_TOO_LARGE",
}
FILE_REVIEW = {
    "HIDDEN_DOCUMENT_CONTENT",
    "POSSIBLE_PROMPT_INJECTION",
    "TEXT_LAYER_DISAGREEMENT",
    "UNREADABLE_DOCUMENT",
    "UNREADABLE_DOCUMENT_PAGE",
    "DOCUMENT_TYPE_UNCERTAIN",
}


@dataclass(frozen=True, slots=True)
class Lease:
    id: UUID
    tenant: UUID
    token: UUID
    payload: Row
    attempts: int
    limit: int
    queue_delay_ms: int | None = None


class LeaseLost(Exception):
    """A stale worker must discard its result."""


class JobWorker:
    def __init__(
        self,
        database: SharedDatabase,
        storage: LocalAssets,
        documents: DocumentProcessor,
        embeddings: SarvamEmbeddings,
        matcher: Matcher,
    ) -> None:
        self.database = database
        self.storage = storage
        self.documents = documents
        self.embeddings = embeddings
        self.matcher = matcher
        self.telemetry: Langfuse | None = None

    def claim(self) -> Lease | None:
        token = uuid4()
        with self.database.transaction() as connection:
            exhausted = connection.execute(
                """UPDATE frontdesk.workflow_jobs SET status='failed',lease_token=NULL,
                         leased_until=NULL,last_error_code='LEASE_EXHAUSTED',completed_at=now()
                   WHERE dedupe_key LIKE 'phase2:%%' AND job_type=ANY(%s)
                     AND status='leased' AND leased_until <= now() AND attempt_count>=max_attempts
                   RETURNING tenant_id,payload""",
                (list(JOB_TYPES),),
            ).fetchall()
            for job in exhausted:
                self.record_failure(
                    connection,
                    job["tenant_id"],
                    job["payload"],
                    "LEASE_EXHAUSTED",
                    True,
                    terminal=True,
                )
            row = connection.execute(
                """WITH next_job AS (
                      SELECT tenant_id,id FROM frontdesk.workflow_jobs
                      WHERE dedupe_key LIKE 'phase2:%%' AND job_type=ANY(%s)
                      AND attempt_count<max_attempts AND
                          ((status='queued' AND run_at<=now()) OR
                           (status='leased' AND leased_until<=now()))
                      ORDER BY run_at,id LIMIT 1 FOR UPDATE SKIP LOCKED
                   )
                   UPDATE frontdesk.workflow_jobs j SET status='leased',lease_token=%s,
                     leased_until=now()+%s * interval '1 second',
                     attempt_count=j.attempt_count+1,updated_at=now()
                   FROM next_job n WHERE (j.tenant_id,j.id)=(n.tenant_id,n.id)
                   RETURNING j.*, GREATEST(
                     0, EXTRACT(EPOCH FROM (statement_timestamp()-j.run_at))*1000
                   )::bigint AS queue_delay_ms""",
                (list(JOB_TYPES), token, LEASE_SECONDS),
            ).fetchone()
        if row is None:
            return None
        return Lease(
            row["id"],
            row["tenant_id"],
            token,
            row["payload"],
            row["attempt_count"],
            row["max_attempts"],
            row["queue_delay_ms"],
        )

    @contextmanager
    def owned(self, lease: Lease) -> Iterator[Connection]:
        with self.database.transaction() as connection:
            lock(connection, f"phase2-tenant:{lease.tenant}")
            token = connection.execute(
                """SELECT id FROM frontdesk.workflow_jobs WHERE tenant_id=%s AND id=%s
                   AND lease_token=%s AND status='leased' AND leased_until>now() FOR UPDATE""",
                (lease.tenant, lease.id, lease.token),
            ).fetchone()
            if not token:
                raise LeaseLost()
            yield connection

    @contextmanager
    def heartbeat(self, lease: Lease) -> Iterator[None]:
        stop = Event()

        def renew() -> None:
            while not stop.wait(LEASE_SECONDS / 3):
                try:
                    with self.owned(lease) as connection:
                        connection.execute(
                            """UPDATE frontdesk.workflow_jobs SET leased_until =
                               now()+%s * interval '1 second' WHERE tenant_id=%s AND id=%s""",
                            (LEASE_SECONDS, lease.tenant, lease.id),
                        )
                except (LeaseLost, AppError):
                    return

        thread = Thread(target=renew, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=6)

    def run_once(self) -> bool:
        lease = self.claim()
        if lease is None:
            return False
        with trace_job(
            self.telemetry,
            lease.id,
            lease.tenant,
            lease.payload,
            attempts=lease.attempts,
            queue_delay_ms=lease.queue_delay_ms,
        ) as observation:
            if observation is not None:
                logger.info("phase2.trace job_id=%s trace_id=%s", lease.id, observation.trace_id)
            self.execute(lease, observation)
        return True

    def execute(self, lease: Lease, observation: Observation | None) -> None:
        try:
            with self.heartbeat(lease):
                self.process(lease)
            with self.owned(lease) as connection:
                connection.execute(
                    """UPDATE frontdesk.workflow_jobs SET status='succeeded',lease_token=NULL,
                       leased_until=NULL,completed_at=now(),updated_at=now(),last_error_code=NULL
                       WHERE tenant_id=%s AND id=%s""",
                    (lease.tenant, lease.id),
                )
        except LeaseLost:
            annotate(
                observation,
                level="WARNING",
                status="LEASE_LOST",
                output={"outcome": "lease_lost"},
                outcome="lease_lost",
            )
            logger.warning("phase2.lease_lost job_id=%s", lease.id)
        except (ProviderError, AppError, BadZipFile, OSError) as error:
            self.failed(lease, error, observation)
        except Exception:
            logger.error("phase2.unexpected_job_failure job_id=%s", lease.id)
            self.failed(
                lease, ProviderError("PHASE2_PROCESSING_FAILED", retryable=True), observation
            )
        else:
            annotate(observation, output={"outcome": "succeeded"}, outcome="succeeded")

    def process(self, lease: Lease) -> None:
        tenant, payload = lease.tenant, lease.payload
        action = payload["action"]
        if action == "parse":
            self.parse(lease, UUID(payload["file"]))
        elif action == "purge_document":
            with self.owned(lease) as connection:
                files = purge_document(
                    connection,
                    tenant,
                    payload["kind"],
                    UUID(payload["document"]),
                    payload.get("matches", 0),
                    payload.get("applications", 0),
                )
            for file in files:
                self.storage.path(tenant, file).unlink(missing_ok=True)
        elif action in {"publish", "index_cv"}:
            revision = UUID(payload["revision"])
            with self.owned(lease) as connection:
                row = revision_row(connection, tenant, revision, cv=action == "index_cv")
            search = search_content(facts_for(row))
            vector = self.embeddings.embed_document(search)
            with self.owned(lease) as connection:
                if action == "publish":
                    finish_publication(connection, tenant, revision, row, search, vector)
                else:
                    indexed_cv(connection, tenant, row, search, vector)
        elif action in {"reindex_cv", "reindex_jd"}:
            self.reindex(lease, UUID(payload["revision"]), cv=action == "reindex_cv")
        elif action in {"retrieve_cv", "retrieve_jd"}:
            revision = UUID(payload["revision"])
            reverse = action == "retrieve_jd"
            new_pairs_only = bool(payload.get("rematch"))
            if lease.attempts > 1:
                with self.owned(lease) as connection:
                    if resume_selection(
                        connection, tenant, lease.id, revision, lease.attempts, cv=not reverse
                    ):
                        return

            def report_checked(count: int) -> None:
                with self.owned(lease) as connection:
                    record_progress(
                        connection,
                        tenant,
                        lease.id,
                        revision,
                        lease.attempts,
                        "started",
                        {"checked": count},
                        cv=not reverse,
                    )

            row, pairs, uncertain = self.matcher.shortlist(
                tenant,
                revision,
                reverse=reverse,
                on_retrieved=report_checked,
                new_pairs_only=new_pairs_only,
            )
            with self.owned(lease) as connection:
                targets = save_pairs(
                    connection,
                    tenant,
                    pairs,
                    uncertain,
                    reverse=reverse,
                    new_pairs_only=new_pairs_only,
                )
                record_progress(
                    connection,
                    tenant,
                    lease.id,
                    revision,
                    lease.attempts,
                    "selected",
                    {
                        "targets": [str(target) for target in targets],
                        "uncertain": len(uncertain),
                        "uncertain_targets": [
                            str(cv if reverse else jd) for cv, jd, _context in uncertain
                        ],
                    },
                    cv=not reverse,
                )
                if not reverse and row["source_asset_id"]:
                    update_asset(
                        connection,
                        tenant,
                        row["source_asset_id"],
                        status="matching",
                        code="MATCH_REQUIREMENTS_UNCERTAIN" if uncertain else None,
                    )
                    mark_grading_complete(connection, tenant, row["id"])
        elif action == "grade":
            cv, jd = UUID(payload["cv"]), UUID(payload["jd"])
            grade = self.matcher.grade(tenant, cv, jd)
            with observe(
                "phase2.grade_persistence",
                input_fields={"cv_revision_id": str(cv), "jd_revision_id": str(jd)},
            ) as persistence:
                with self.owned(lease) as connection:
                    routing = save_grade(connection, tenant, cv, jd, grade)
                    mark_grading_complete(connection, tenant, cv)
                annotate(
                    persistence,
                    output={"routing": routing, "score": str(grade.score) if grade else None},
                    routing=routing,
                )
        else:
            raise ProviderError("INVALID_PHASE2_JOB")

    def reindex(self, lease: Lease, revision: UUID, *, cv: bool) -> None:
        with self.owned(lease) as connection:
            row = legacy_embedding_source(connection, lease.tenant, revision, cv=cv)
        if row is None:
            return
        vector = self.embeddings.embed_document(search_content(facts_for(row)))
        with self.owned(lease) as connection:
            replace_legacy_embedding(connection, lease.tenant, revision, vector, cv=cv)

    def parse(self, lease: Lease, file: UUID) -> None:
        with self.owned(lease) as connection:
            asset = read_asset(connection, lease.tenant, file, for_update=True)
            if asset["metadata"]["status"] not in {"queued", "processing", "failed"}:
                return
            update_asset(connection, lease.tenant, file, status="processing")
        content = self.storage.read(lease.tenant, file)
        if (
            len(content) != asset["byte_length"]
            or hashlib.sha256(content).digest() != asset["sha256"]
        ):
            raise ProviderError("ASSET_INTEGRITY")
        facts, pages = self.documents.read(content, asset["mime_type"], asset["kind"])
        if not any(page.text.strip() for page in pages):
            raise ProviderError("EMPTY_DOCUMENT")
        metadata = {
            "member_id": asset["metadata"]["member_id"],
            "facts": facts.model_dump(mode="json"),
            "pages": [
                {**page.model_dump(mode="json"), "status": "readable" if page.text else "blank"}
                for page in pages
            ],
            "code": None,
            "retryable": False,
        }
        with self.owned(lease) as connection:
            if asset["kind"] == "jd":
                create_draft(connection, lease.tenant, file, metadata, facts)
            else:
                update_asset(connection, lease.tenant, file, **metadata, status="identity_review")

    def failed(
        self, lease: Lease, error: Exception, observation: Observation | None = None
    ) -> None:
        if isinstance(error, ProviderError):
            code, retryable = error.code, error.retryable
        elif isinstance(error, AppError):
            code, retryable = error.code, error.status >= 500
        elif isinstance(error, BadZipFile):
            code, retryable = "INVALID_DOCUMENT", False
        else:
            code, retryable = "ASSET_STORAGE", True
        terminal = not retryable or lease.attempts >= lease.limit
        try:
            with self.owned(lease) as connection:
                self.record_failure(
                    connection, lease.tenant, lease.payload, code, retryable, terminal=terminal
                )
                connection.execute(
                    """UPDATE frontdesk.workflow_jobs
                       SET status=%s,lease_token=NULL,leased_until=NULL,last_error_code=%s,
                         run_at=now()+%s * interval '1 second',
                         updated_at=now(),completed_at=CASE WHEN %s THEN now() ELSE NULL END
                       WHERE tenant_id=%s AND id=%s""",
                    (
                        "failed" if terminal else "queued",
                        code,
                        5 * (2**lease.attempts),
                        terminal,
                        lease.tenant,
                        lease.id,
                    ),
                )
        except LeaseLost:
            annotate(
                observation,
                level="WARNING",
                status="LEASE_LOST",
                output={"outcome": "lease_lost"},
                outcome="lease_lost",
            )
            logger.warning("phase2.lease_lost job_id=%s", lease.id)
        else:
            level: Literal["WARNING", "ERROR"]
            if code in FILE_REVIEW:
                level, outcome = "WARNING", "needs_review"
            elif code in FILE_REJECTIONS:
                level, outcome = "WARNING", "rejected"
            else:
                level, outcome = "ERROR", "failed" if terminal else "retry_scheduled"
            annotate(
                observation,
                level=level,
                status=code,
                output={"outcome": outcome, "code": code},
                outcome=outcome,
            )

    @staticmethod
    def record_failure(
        connection: Connection,
        tenant: UUID,
        payload: Row,
        code: str,
        retryable: bool,
        *,
        terminal: bool,
    ) -> None:
        action = payload["action"]
        if action == "parse":
            status = (
                "needs_review"
                if code in FILE_REVIEW
                else "rejected"
                if code in FILE_REJECTIONS
                else "failed"
                if terminal
                else "queued"
            )
            update_asset(
                connection,
                tenant,
                UUID(payload["file"]),
                status=status,
                code=code,
                retryable=terminal and retryable,
            )
        elif terminal and action == "grade":
            connection.execute(
                """UPDATE frontdesk.cv_matches SET status='failed', reason=%s
                   WHERE tenant_id=%s AND resume_revision_id=%s AND job_revision_id=%s
                     AND status='queued'""",
                (code, tenant, UUID(payload["cv"]), UUID(payload["jd"])),
            )
            mark_grading_complete(connection, tenant, UUID(payload["cv"]))
        elif terminal and action in {"publish", "index_cv", "retrieve_cv"}:
            row = revision_row(
                connection, tenant, UUID(payload["revision"]), cv=action != "publish"
            )
            if row["source_asset_id"]:
                if action == "publish":
                    current = read_asset(connection, tenant, row["source_asset_id"])
                    if current["metadata"].get("revision_id") != payload["revision"]:
                        return
                prefix = {
                    "publish": "publish",
                    "index_cv": "index-cv",
                    "retrieve_cv": "retrieve-cv",
                }[action]
                failed_job = f"{prefix}:{payload['revision']}"
                if action == "retrieve_cv" and payload.get("rematch"):
                    failed_job = f"rematch-cv:{payload['revision']}:{payload['rematch']}"
                update_asset(
                    connection,
                    tenant,
                    row["source_asset_id"],
                    status="draft" if action == "publish" else "failed",
                    code=code,
                    retryable=retryable,
                    failed_job=failed_job,
                )
