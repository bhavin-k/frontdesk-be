import re
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

from email_validator import EmailNotValidError, validate_email
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from recruitment.common.models.application import Application
from recruitment.common.models.candidate import Candidate
from recruitment.common.models.opening import Opening
from recruitment.common.models.tenant import Tenant
from recruitment.common.services.persistence import (
    advisory_lock,
    emit,
    existing_request,
    fingerprint,
    missing,
    remember_request,
)
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.core.time import utcnow
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.company.services.tenancy import TenancyService
from recruitment.modules.company.services.workspace import audit
from recruitment.modules.email.models.communications import (
    ContactPreference,
    EmailTemplate,
    OutgoingNotification,
)
from recruitment.modules.email.models.communications_rules import (
    EmailPreference,
    EmailPreview,
    EmailQueue,
    TemplateCreate,
    TemplateUpdate,
)


def email_blocked(s: Session, candidate_id: UUID) -> bool:
    return bool(
        s.scalar(
            select(ContactPreference.email_blocked).where(
                ContactPreference.candidate_id == candidate_id
            )
        )
    )


class CompanyEmailService:
    def __init__(self, tenants: TenancyService, settings: Settings):
        self.tenants, self.settings = tenants, settings

    @staticmethod
    def template(row: EmailTemplate) -> dict[str, Any]:
        return {
            key: getattr(row, key)
            for key in ("id", "name", "subject", "body", "revision", "archived")
        }

    def templates(self, actor: Principal, tenant: UUID, limit: int, offset: int) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            rows = s.scalars(
                select(EmailTemplate)
                .order_by(EmailTemplate.created_at.desc(), EmailTemplate.id)
                .offset(offset)
                .limit(limit)
            )
            return {"items": [self.template(r) for r in rows], "limit": limit, "offset": offset}

    def save_template(
        self,
        actor: Principal,
        tenant: UUID,
        payload: TemplateCreate | TemplateUpdate,
        key: str | None = None,
        id: UUID | None = None,
    ) -> dict[str, Any]:
        data = payload.model_dump(mode="json")
        with self.tenants.scope(actor, tenant) as s:
            if id:
                advisory_lock(s, f"email-template:{id}")
                row = s.get(EmailTemplate, id)
                if not row:
                    raise missing()
                assert isinstance(payload, TemplateUpdate)
                if row.revision != payload.expected_revision:
                    raise AppError("STALE_TEMPLATE", "Refresh this template before editing.", 409)
                row.name, row.subject, row.body = (
                    payload.name.strip(),
                    payload.subject,
                    payload.body,
                )
                row.archived, row.revision = payload.archived, row.revision + 1
            else:
                previous = existing_request(s, tenant, "email-template", key, data)
                if previous:
                    row = s.get(EmailTemplate, previous)
                    if not row:
                        raise missing()
                    return self.template(row)
                row = EmailTemplate(
                    id=uuid4(),
                    tenant_id=tenant,
                    name=payload.name.strip(),
                    subject=payload.subject,
                    body=payload.body,
                    revision=1,
                    archived=False,
                )
                s.add(row)
                remember_request(s, tenant, "email-template", key, data, row.id)
            audit(s, actor, tenant, "email-template.saved", row.id)
            return self.template(row)

    @staticmethod
    def render(s: Session, payload: EmailPreview) -> dict[str, Any]:
        app = s.get(Application, payload.application_id)
        if not app:
            raise missing()
        person, job, company = (
            s.get(Candidate, app.candidate_id),
            s.get(Opening, app.opening_id),
            s.get(Tenant, app.tenant_id),
        )
        if not person or not job or not company:
            raise missing()
        if email_blocked(s, person.id):
            raise AppError(
                "EMAIL_BLOCKED", "This candidate has opted out of company recruitment email.", 409
            )
        try:
            recipient = validate_email(
                str(person.profile.get("email") or ""),
                check_deliverability=False,
                test_environment=True,
            ).normalized
        except EmailNotValidError:
            raise AppError(
                "INVALID_CANDIDATE_EMAIL", "Review and save a valid candidate email first.", 409
            ) from None
        values = {
            "candidate_name": str(person.profile.get("name") or "Candidate"),
            "job_title": job.title,
            "company_name": company.name,
        }

        def render(text: str) -> str:
            return re.sub(r"\{\{(.*?)\}\}", lambda match: values[match.group(1).strip()], text)

        subject, body = render(payload.subject), render(payload.body)
        if len(subject) > 200 or "\r" in subject or "\n" in subject:
            raise AppError(
                "INVALID_SUBJECT",
                "Keep the rendered subject on one line, up to 200 characters.",
                422,
            )
        result = {
            "application_id": str(app.id),
            "recipient": recipient,
            "subject": subject,
            "body": body,
        }
        return {**result, "fingerprint": fingerprint(result)}

    def preview(self, actor: Principal, tenant: UUID, payload: EmailPreview) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            return {**self.render(s, payload), "smtp_configured": self.settings.smtp_configured()}

    def queue(
        self, actor: Principal, tenant: UUID, payload: EmailQueue, key: str
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            data = payload.model_dump(mode="json")
            previous = existing_request(s, tenant, "company-email", key, data)
            if previous:
                row = s.get(OutgoingNotification, previous)
                if not row:
                    raise missing()
                return {"id": row.id, "state": row.state}
            if not self.settings.smtp_configured():
                raise AppError(
                    "SMTP_NOT_CONFIGURED", "Configure company SMTP before queuing email.", 409
                )
            advisory_lock(s, f"company-email:{tenant}")
            preview = self.render(s, payload)
            if preview["fingerprint"] != payload.expected_preview:
                raise AppError(
                    "STALE_EMAIL_PREVIEW",
                    "Candidate or job details changed. Preview the email again.",
                    409,
                )
            count = (
                s.scalar(
                    select(func.count())
                    .select_from(OutgoingNotification)
                    .where(OutgoingNotification.created_at >= utcnow() - timedelta(hours=1))
                )
                or 0
            )
            if count >= 100:
                raise AppError(
                    "EMAIL_RATE_LIMIT",
                    "The company email limit is 100 queued messages per hour.",
                    429,
                )
            row = OutgoingNotification(
                id=uuid4(),
                tenant_id=tenant,
                application_id=payload.application_id,
                recipient=preview["recipient"],
                subject=preview["subject"],
                body=preview["body"],
                state="queued",
            )
            s.add(row)
            remember_request(s, tenant, "company-email", key, data, row.id)
            emit(s, tenant, "notification.send", row.id, f"notification.send:{row.id}")
            audit(s, actor, tenant, "email.queued", row.id)
            return {"id": row.id, "state": row.state}

    def preference(
        self,
        actor: Principal,
        tenant: UUID,
        candidate_id: UUID,
        payload: EmailPreference | None = None,
    ) -> dict[str, Any]:
        with self.tenants.scope(actor, tenant) as s:
            if not s.get(Candidate, candidate_id):
                raise missing()
            advisory_lock(s, f"contact-preference:{candidate_id}")
            row = s.scalar(
                select(ContactPreference).where(ContactPreference.candidate_id == candidate_id)
            )
            if payload:
                if payload.expected_revision != (row.revision if row else 0):
                    raise AppError(
                        "STALE_PREFERENCE", "Refresh the candidate's preference before saving.", 409
                    )
                if row:
                    row.email_blocked, row.reason, row.revision, row.updated_at = (
                        payload.blocked,
                        payload.reason.strip(),
                        row.revision + 1,
                        utcnow(),
                    )
                else:
                    row = ContactPreference(
                        id=uuid4(),
                        tenant_id=tenant,
                        candidate_id=candidate_id,
                        email_blocked=payload.blocked,
                        reason=payload.reason.strip(),
                        revision=1,
                        updated_at=utcnow(),
                    )
                    s.add(row)
                audit(
                    s,
                    actor,
                    tenant,
                    "candidate.email-preference",
                    candidate_id,
                    details={"blocked": payload.blocked},
                )
            return {
                "blocked": row.email_blocked if row else False,
                "reason": row.reason if row else None,
                "revision": row.revision if row else 0,
                "updated_at": row.updated_at if row else None,
            }
