"""Company hiring workflows with tenant authorization, locking and audit history."""

from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from recruitment.common.models.application import Application
from recruitment.common.models.candidate import Candidate
from recruitment.common.models.opening import Opening
from recruitment.common.models.resume import Resume
from recruitment.common.services.persistence import (
    advisory_lock,
    existing_request,
    missing,
    remember_request,
)
from recruitment.core.errors import AppError
from recruitment.core.time import utcnow
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.company.models.workspace import (
    ApplicationProgress,
    CandidateNote,
    CandidateTags,
    DictionaryEntry,
    PoolMember,
    StageEvent,
    TalentPool,
    WorkspaceAudit,
)
from recruitment.modules.company.models.workspace_rules import (
    PoolCreate,
    PoolUpdate,
    StageChange,
    TagsUpdate,
    can_transition,
)
from recruitment.modules.company.services.tenancy import TenancyService
from recruitment.modules.document_processing.models.resume_file import ResumeFile
from recruitment.modules.intake.models.cv_upload import CVUpload
from recruitment.modules.intake.services.intake import store_cv
from recruitment.modules.intake.services.recruitment import RecruitmentService
from recruitment.modules.retention.models.retention import deadline
from recruitment.modules.retention.models.retention_setting import RetentionSetting
from recruitment.modules.scoring.models.matching import RoleAssessment


def audit(
    session: Session,
    actor: Principal,
    tenant: UUID,
    action: str,
    subject: UUID,
    details: dict[str, Any] | None = None,
) -> None:
    session.add(
        WorkspaceAudit(
            tenant_id=tenant,
            actor_id=actor.user_id,
            action=action,
            subject_id=subject,
            details=details or {},
        )
    )


def stage_for(app: Application, progress: ApplicationProgress | None) -> str:
    if app.rejected_at:
        return "withdrawn" if progress and progress.stage == "withdrawn" else "rejected"
    if (
        app.status == "shortlisted"
        and progress
        and progress.stage in {"review", "rejected", "withdrawn"}
    ):
        return "shortlisted"
    if progress:
        return progress.stage
    return "shortlisted" if app.status == "shortlisted" else "review"


def application_rows(
    session: Session, candidate_id: UUID | None = None, limit: int = 100, offset: int = 0
) -> list[dict[str, Any]]:
    query = (
        select(Application, Candidate, Opening, ApplicationProgress, Resume, RoleAssessment)
        .join(Candidate, Candidate.id == Application.candidate_id)
        .join(Opening, Opening.id == Application.opening_id)
        .outerjoin(ApplicationProgress, ApplicationProgress.application_id == Application.id)
        .outerjoin(Resume, Resume.id == Application.current_resume_id)
        .outerjoin(
            RoleAssessment,
            (RoleAssessment.evaluation_id == Application.latest_evaluation_id)
            & (RoleAssessment.opening_id == Application.opening_id),
        )
        .order_by(Application.created_at.desc(), Application.id)
    )
    if candidate_id:
        query = query.where(Application.candidate_id == candidate_id)
    rows = session.execute(query.offset(offset).limit(limit))
    return [
        {
            "id": app.id,
            "candidate_id": candidate.id,
            "candidate_name": candidate.profile.get("name"),
            "opening_id": opening.id,
            "opening_title": opening.title,
            "status": app.status,
            "stage": stage_for(app, progress),
            "revision": progress.revision if progress else 0,
            "score": float(role.score) if role and role.score is not None else None,
            "upload_id": resume.upload_id if resume else None,
            "created_at": app.created_at,
            "updated_at": progress.updated_at if progress else app.last_activity_at,
        }
        for app, candidate, opening, progress, resume, role in rows
    ]


class WorkspaceService:
    def __init__(self, tenants: TenancyService) -> None:
        self.tenants = tenants

    def applications(
        self, actor: Principal, tenant: UUID, candidate: UUID | None, limit: int, offset: int
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as session:
            if candidate and not session.get(Candidate, candidate):
                raise missing()
            return {
                "items": application_rows(session, candidate, limit, offset),
                "limit": limit,
                "offset": offset,
            }

    def add_application(
        self, actor: Principal, tenant: UUID, candidate_id: UUID, opening_id: UUID, key: str
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as session:
            advisory_lock(session, f"tenant:{tenant}")
            if not session.get(Candidate, candidate_id):
                raise missing()
            payload = {"candidate": str(candidate_id), "opening": str(opening_id)}
            previous = existing_request(session, tenant, "candidate.application", key, payload)
            if previous:
                return RecruitmentService._upload(session, previous)
            source = session.scalar(
                select(CVUpload)
                .outerjoin(Application, Application.id == CVUpload.application_id)
                .where(
                    or_(
                        Application.candidate_id == candidate_id,
                        CVUpload.resolved_candidate_id == candidate_id,
                    )
                )
                .order_by(CVUpload.source_received_at.desc(), CVUpload.id)
                .limit(1)
            )
            if not source:
                raise AppError("CV_REQUIRED", "Upload a CV for this candidate first.", 409)
            file = session.get(ResumeFile, source.file_id)
            if not file:
                raise missing()
            upload, created = store_cv(session, tenant, opening_id, file.content, file.mime_type)
            if created:
                upload.resolved_candidate_id = candidate_id
                upload.identity_choice = "existing"
                audit(session, actor, tenant, "application.created", upload.id)
            remember_request(session, tenant, "candidate.application", key, payload, upload.id)
            session.flush()
            return RecruitmentService._upload(session, upload.id)

    def change_stage(
        self, actor: Principal, tenant: UUID, app_id: UUID, payload: StageChange, key: str
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as session:
            advisory_lock(session, f"tenant:{tenant}")
            fingerprint = {"application": str(app_id), **payload.model_dump()}
            previous = existing_request(session, tenant, "stage", key, fingerprint)
            if previous:
                event = session.get(StageEvent, previous)
                if not event:
                    raise missing()
                return {"id": event.id, "stage": event.stage}
            app = session.get(Application, app_id)
            if not app:
                raise missing()
            progress = session.scalar(
                select(ApplicationProgress).where(ApplicationProgress.application_id == app_id)
            )
            if payload.expected_revision != (progress.revision if progress else 0):
                raise AppError(
                    "STALE_REVISION", "Refresh the pipeline before moving this application.", 409
                )
            current = stage_for(app, progress)
            if not can_transition(current, payload.stage):
                raise AppError(
                    "INVALID_TRANSITION", "This hiring stage change is not allowed.", 409
                )
            if (
                current == "review"
                and payload.stage == "shortlisted"
                and app.status != "shortlisted"
            ):
                raise AppError(
                    "REVIEW_REQUIRED",
                    "Shortlist this application from its evidence review first.",
                    409,
                )
            if current in {"rejected", "withdrawn"}:
                other = session.scalar(
                    select(Application.id).where(
                        Application.candidate_id == app.candidate_id,
                        Application.opening_id == app.opening_id,
                        Application.rejected_at.is_(None),
                        Application.id != app.id,
                    )
                )
                if other:
                    raise AppError(
                        "ACTIVE_APPLICATION_EXISTS",
                        "This candidate already has an active application for the job.",
                        409,
                    )
            now = utcnow()
            event = StageEvent(
                id=uuid4(),
                tenant_id=tenant,
                application_id=app_id,
                actor_id=actor.user_id,
                previous_stage=current,
                stage=payload.stage,
                reason=payload.reason,
            )
            session.add(event)
            if not progress:
                progress = ApplicationProgress(
                    tenant_id=tenant,
                    application_id=app_id,
                    stage=payload.stage,
                    revision=1,
                    updated_at=now,
                )
                session.add(progress)
            else:
                progress.stage, progress.revision, progress.updated_at = (
                    payload.stage,
                    progress.revision + 1,
                    now,
                )
            # Persist the actor's explicit decision before the guarded application update.
            # This flush and the update commit atomically in the same tenant transaction.
            session.flush()
            if payload.stage in {"rejected", "withdrawn"}:
                app.status, app.rejected_at = "rejected", now
            elif payload.stage == "review":
                app.status, app.rejected_at = "needs_review", None
            app.lock_version += 1
            app.last_activity_at = now
            policy = session.scalar(select(RetentionSetting))
            assert policy is not None
            app.retention_expires_at = deadline(
                now,
                app.rejected_at,
                policy.rejected_retention_days,
                policy.other_candidate_retention_days,
            )
            session.execute(
                update(CVUpload)
                .where(CVUpload.application_id == app.id)
                .values(retention_expires_at=app.retention_expires_at)
            )
            remember_request(session, tenant, "stage", key, fingerprint, event.id)
            audit(session, actor, tenant, "application.stage_changed", app_id)
            return {"id": event.id, "stage": payload.stage, "revision": progress.revision}

    def activity(self, actor: Principal, tenant: UUID, candidate_id: UUID) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as session:
            if not session.get(Candidate, candidate_id):
                raise missing()
            notes = session.scalars(
                select(CandidateNote)
                .where(CandidateNote.candidate_id == candidate_id)
                .order_by(CandidateNote.created_at.desc())
                .limit(100)
            )
            events = session.scalars(
                select(StageEvent)
                .join(Application, Application.id == StageEvent.application_id)
                .where(Application.candidate_id == candidate_id)
                .order_by(StageEvent.created_at.desc())
                .limit(100)
            )
            tags = session.scalar(
                select(CandidateTags).where(CandidateTags.candidate_id == candidate_id)
            )
            return {
                "notes": [
                    {
                        "id": n.id,
                        "body": n.body,
                        "author_id": n.author_id,
                        "created_at": n.created_at,
                    }
                    for n in notes
                ],
                "events": [
                    {
                        "id": e.id,
                        "application_id": e.application_id,
                        "from": e.previous_stage,
                        "to": e.stage,
                        "reason": e.reason,
                        "created_at": e.created_at,
                    }
                    for e in events
                ],
                "tags": tags.tags if tags else [],
                "tags_revision": tags.revision if tags else 0,
            }

    def note(
        self, actor: Principal, tenant: UUID, candidate: UUID, body: str, key: str
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as session:
            if not session.get(Candidate, candidate):
                raise missing()
            payload = {"candidate": str(candidate), "body": body}
            previous = existing_request(session, tenant, "note", key, payload)
            if previous:
                return {"id": previous}
            note = CandidateNote(
                id=uuid4(),
                tenant_id=tenant,
                candidate_id=candidate,
                author_id=actor.user_id,
                body=body,
            )
            session.add(note)
            remember_request(session, tenant, "note", key, payload, note.id)
            audit(session, actor, tenant, "candidate.note_added", candidate)
            return {"id": note.id}

    def tags(
        self, actor: Principal, tenant: UUID, candidate: UUID, payload: TagsUpdate
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as session:
            advisory_lock(session, f"candidate:{candidate}")
            if not session.get(Candidate, candidate):
                raise missing()
            row = session.scalar(
                select(CandidateTags).where(CandidateTags.candidate_id == candidate)
            )
            if payload.expected_revision != (row.revision if row else 0):
                raise AppError("STALE_REVISION", "Refresh the candidate tags.", 409)
            if row:
                row.tags, row.revision = payload.tags, row.revision + 1
            else:
                row = CandidateTags(
                    tenant_id=tenant, candidate_id=candidate, tags=payload.tags, revision=1
                )
                session.add(row)
            audit(session, actor, tenant, "candidate.tags_changed", candidate)
            return {"tags": row.tags, "revision": row.revision}

    @staticmethod
    def pool_read(pool: TalentPool, count: int = 0) -> dict[str, Any]:
        return {
            "id": pool.id,
            "name": pool.name,
            "description": pool.description,
            "archived": pool.archived,
            "revision": pool.revision,
            "members": count,
        }

    def pools(self, actor: Principal, tenant: UUID, limit: int, offset: int) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as session:
            rows = session.execute(
                select(TalentPool, func.count(PoolMember.id))
                .outerjoin(PoolMember, PoolMember.pool_id == TalentPool.id)
                .group_by(TalentPool.id)
                .order_by(TalentPool.created_at.desc(), TalentPool.id)
                .offset(offset)
                .limit(limit)
            )
            return {
                "items": [self.pool_read(p, count) for p, count in rows],
                "limit": limit,
                "offset": offset,
            }

    def save_pool(
        self,
        actor: Principal,
        tenant: UUID,
        payload: PoolCreate,
        key: str | None = None,
        pool_id: UUID | None = None,
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as session:
            advisory_lock(session, f"tenant:{tenant}")
            previous = (
                existing_request(session, tenant, "pool", key, payload.model_dump())
                if not pool_id
                else None
            )
            if previous:
                pool = session.get(TalentPool, previous)
                if not pool:
                    raise missing()
                return self.pool_read(pool)
            pool = session.get(TalentPool, pool_id) if pool_id else None
            if pool_id and not pool:
                raise missing()
            if pool and isinstance(payload, PoolUpdate):
                if pool.revision != payload.expected_revision:
                    raise AppError("STALE_REVISION", "Refresh this pool before editing.", 409)
                pool.name, pool.description, pool.archived, pool.revision = (
                    payload.name,
                    payload.description,
                    payload.archived,
                    pool.revision + 1,
                )
            else:
                pool = TalentPool(
                    id=uuid4(),
                    tenant_id=tenant,
                    name=payload.name,
                    description=payload.description,
                    archived=False,
                    revision=1,
                )
                session.add(pool)
                remember_request(session, tenant, "pool", key, payload.model_dump(), pool.id)
            audit(session, actor, tenant, "pool.saved", pool.id)
            return self.pool_read(pool)

    def pool_members(
        self, actor: Principal, tenant: UUID, pool_id: UUID, limit: int, offset: int
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as session:
            if not session.get(TalentPool, pool_id):
                raise missing()
            rows = session.scalars(
                select(Candidate)
                .join(PoolMember, PoolMember.candidate_id == Candidate.id)
                .where(PoolMember.pool_id == pool_id)
                .order_by(PoolMember.created_at.desc(), PoolMember.id)
                .offset(offset)
                .limit(limit)
            )
            return {
                "items": [
                    {"id": c.id, "name": c.profile.get("name"), "email": c.profile.get("email")}
                    for c in rows
                ],
                "limit": limit,
                "offset": offset,
            }

    def pool_member(
        self,
        actor: Principal,
        tenant: UUID,
        pool_id: UUID,
        candidate_id: UUID,
        remove: bool = False,
    ) -> None:
        with self.tenants.scope(actor, tenant) as session:
            advisory_lock(session, f"pool:{pool_id}")
            pool = session.get(TalentPool, pool_id)
            if not pool or not session.get(Candidate, candidate_id):
                raise missing()
            if pool.archived and not remove:
                raise AppError("POOL_ARCHIVED", "Restore the pool before adding candidates.", 409)
            query = select(PoolMember).where(
                PoolMember.pool_id == pool_id, PoolMember.candidate_id == candidate_id
            )
            row = session.scalar(query)
            if remove and row:
                session.execute(delete(PoolMember).where(PoolMember.id == row.id))
            elif not row and not remove:
                session.add(
                    PoolMember(tenant_id=tenant, pool_id=pool_id, candidate_id=candidate_id)
                )
            audit(
                session,
                actor,
                tenant,
                "pool.member_removed" if remove else "pool.member_added",
                candidate_id,
            )

    def dictionaries(self, actor: Principal, tenant: UUID) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as session:
            rows = session.scalars(
                select(DictionaryEntry)
                .order_by(DictionaryEntry.category, DictionaryEntry.label)
                .limit(1000)
            )
            return {
                "items": [
                    {"id": r.id, "category": r.category, "label": r.label, "archived": r.archived}
                    for r in rows
                ]
            }

    def dictionary_add(
        self, actor: Principal, tenant: UUID, category: str, label: str
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as session:
            advisory_lock(session, f"dictionary:{tenant}")
            row = session.scalar(
                select(DictionaryEntry).where(
                    DictionaryEntry.category == category, DictionaryEntry.label == label
                )
            )
            if not row:
                row = DictionaryEntry(
                    id=uuid4(), tenant_id=tenant, category=category, label=label, archived=False
                )
                session.add(row)
            else:
                row.archived = False
            audit(session, actor, tenant, "dictionary.saved", row.id)
            return {"id": row.id}

    def dictionary_archive(self, actor: Principal, tenant: UUID, item_id: UUID) -> None:
        with self.tenants.scope(actor, tenant) as session:
            row = session.get(DictionaryEntry, item_id)
            if not row:
                raise missing()
            row.archived = True
            audit(session, actor, tenant, "dictionary.archived", row.id)
