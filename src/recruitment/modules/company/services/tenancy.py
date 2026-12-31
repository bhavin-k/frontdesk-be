import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from recruitment.common.models.tenant import Tenant
from recruitment.common.models.tenant_member import Member
from recruitment.common.services.persistence import advisory_lock, missing
from recruitment.common.services.sqlalchemy_database import Database
from recruitment.core.errors import AppError
from recruitment.modules.auth.models.user import User
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.company.models.workspace_rules import Role


class TenancyService:
    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def membership(session: Session, principal: Principal, tenant_id: UUID) -> Member:
        member = session.scalar(
            select(Member)
            .join(Tenant, Member.tenant_id == Tenant.id)
            .where(
                Member.tenant_id == tenant_id,
                Member.user_id == principal.user_id,
                Member.active,
                Tenant.status == "active",
            )
        )
        if member is None:
            raise missing()
        return member

    @contextmanager
    def scope(self, principal: Principal, tenant_id: UUID) -> Iterator[Session]:
        with self.db.transaction(self.db.auth, tenant_id, principal.user_id) as session:
            self.membership(session, principal, tenant_id)
            yield session

    def role(self, principal: Principal, tenant_id: UUID) -> Role:
        with self.scope(principal, tenant_id) as session:
            return cast(Role, self.membership(session, principal, tenant_id).role)

    def memberships(self, principal: Principal) -> list[dict[str, Any]]:
        with self.db.transaction(self.db.auth) as session:
            return self.memberships_in_session(session, principal)

    @staticmethod
    def memberships_in_session(session: Session, principal: Principal) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in session.execute(
                select(Tenant.id.label("tenant_id"), Tenant.name, Member.role)
                .join(Member, Member.tenant_id == Tenant.id)
                .where(
                    Member.user_id == principal.user_id, Member.active, Tenant.status == "active"
                )
                .order_by(Tenant.created_at, Tenant.id)
            ).mappings()
        ]

    def create(self, principal: Principal, name: str) -> dict[str, Any]:
        name = name.strip()
        if not name:
            raise AppError("INVALID_REQUEST", "Enter a business name.", 422)
        with self.db.transaction(self.db.auth) as session:
            advisory_lock(session, f"company:{principal.user_id}")
            existing = session.scalar(
                select(Tenant)
                .join(Member, Member.tenant_id == Tenant.id)
                .where(
                    Member.user_id == principal.user_id,
                    Member.active,
                    Member.role == "admin",
                    Tenant.status == "active",
                    text("lower(frontdesk.tenants.name) = lower(:name)"),
                )
                .params(name=name)
                .order_by(Tenant.created_at)
            )
            if existing is None:
                identity = uuid4()
                existing = Tenant(id=identity, name=name, slug=f"recruitment-{identity}")
                session.add(existing)
                session.flush()
                session.add(Member(tenant_id=identity, user_id=principal.user_id, role="admin"))
            return {
                "id": existing.id,
                "name": existing.name,
                "timezone": existing.timezone,
                "role": "admin",
            }

    def read(self, principal: Principal, tenant_id: UUID) -> dict[str, Any]:
        with self.scope(principal, tenant_id) as session:
            tenant = session.get(Tenant, tenant_id)
            assert tenant is not None
            return {
                "id": tenant.id,
                "name": tenant.name,
                "timezone": tenant.timezone,
                "role": self.membership(session, principal, tenant_id).role,
            }

    def members(self, principal: Principal, tenant_id: UUID) -> list[dict[str, Any]]:
        with self.scope(principal, tenant_id) as session:
            return [
                dict(row)
                for row in session.execute(
                    select(Member.user_id, Member.role, User.name, User.email)
                    .join(User, Member.user_id == User.id)
                    .where(Member.tenant_id == tenant_id, Member.active)
                    .order_by(Member.created_at)
                ).mappings()
            ]

    def admin(self, session: Session, principal: Principal, tenant_id: UUID) -> Member:
        advisory_lock(session, f"company-members:{tenant_id}")
        member = self.membership(session, principal, tenant_id)
        if member.role != "admin":
            raise AppError("FORBIDDEN", "Administrator access is required.", 403)
        return member

    @staticmethod
    def audit(
        session: Session, actor: Member, event: str, target: UUID, details: dict[str, Any]
    ) -> None:
        session.execute(
            text("""INSERT INTO frontdesk.audit_events
                 (tenant_id,actor_member_id,event_type,target_type,target_id,after_data)
                 VALUES (:tenant,:actor,:event,'workspace',:target,CAST(:details AS jsonb))"""),
            {
                "tenant": actor.tenant_id,
                "actor": actor.id,
                "event": event,
                "target": target,
                "details": json.dumps(details),
            },
        )

    def add_member(self, principal: Principal, tenant_id: UUID, user_id: UUID) -> dict[str, Any]:
        with self.scope(principal, tenant_id) as session:
            administrator = self.admin(session, principal, tenant_id)
            if session.get(User, user_id) is None:
                raise missing()
            member = session.scalar(
                select(Member).where(Member.tenant_id == tenant_id, Member.user_id == user_id)
            )
            if member is None:
                member = Member(tenant_id=tenant_id, user_id=user_id, role="recruiter")
                session.add(member)
            elif not member.active:
                member.active = True
                member.role = "recruiter"
            self.audit(session, administrator, "member.added", user_id, {"role": member.role})
            return {"user_id": user_id, "role": member.role}

    def change_member(
        self, principal: Principal, tenant_id: UUID, user_id: UUID, role: Role | None
    ) -> dict[str, Any]:
        with self.scope(principal, tenant_id) as session:
            administrator = self.admin(session, principal, tenant_id)
            member = session.scalar(
                select(Member).where(
                    Member.tenant_id == tenant_id, Member.user_id == user_id, Member.active
                )
            )
            if member is None:
                raise missing()
            if member.role == "admin" and role != "admin":
                another = session.scalar(
                    select(Member.id)
                    .where(
                        Member.tenant_id == tenant_id,
                        Member.active,
                        Member.role == "admin",
                        Member.user_id != user_id,
                    )
                    .limit(1)
                )
                if another is None:
                    raise AppError(
                        "LAST_ADMIN", "Keep at least one administrator in the company.", 409
                    )
            if role is None:
                member.active = False
                # Intake keeps running as the workspace, but HR should reconnect the mailbox.
                session.execute(
                    text("""INSERT INTO frontdesk.hr_alerts(tenant_id,label,mailbox_id)
                         SELECT tenant_id,'Mailbox connected by a removed member — reconnect',id
                         FROM frontdesk.mailbox_connections
                         WHERE tenant_id=:tenant AND connected_by_member_id=:member
                           AND status='active'"""),
                    {"tenant": tenant_id, "member": member.id},
                )
            else:
                member.role = role
            self.audit(session, administrator, "member.changed", user_id, {"role": role})
            return {"user_id": user_id, "role": member.role}

    def set_role(
        self, principal: Principal, tenant_id: UUID, user_id: UUID, role: Role
    ) -> dict[str, Any]:
        return self.change_member(principal, tenant_id, user_id, role)

    def remove_member(self, principal: Principal, tenant_id: UUID, user_id: UUID) -> None:
        self.change_member(principal, tenant_id, user_id, None)

    def screening_hours(
        self, principal: Principal, tenant_id: UUID, hours: dict[str, int] | None = None
    ) -> dict[str, int]:
        with self.scope(principal, tenant_id) as session:
            if hours is not None:
                actor = self.admin(session, principal, tenant_id)
                session.execute(
                    text("""UPDATE frontdesk.tenants SET settings=jsonb_set(settings,
                        '{screening_hours}',CAST(:hours AS jsonb)),
                        settings_version=settings_version+1,
                        updated_at=now() WHERE id=:tenant"""),
                    {"hours": json.dumps(hours), "tenant": tenant_id},
                )
                self.audit(session, actor, "screening.hours_changed", tenant_id, hours)
                return hours
            return (
                session.scalar(
                    text(
                        "SELECT settings->'screening_hours' FROM frontdesk.tenants WHERE id=:tenant"
                    ),
                    {"tenant": tenant_id},
                )
                or {}
            )

    def retention(
        self, principal: Principal, tenant_id: UUID, changes: dict[str, int] | None = None
    ) -> dict[str, int]:
        with self.scope(principal, tenant_id) as session:
            tenant = session.get(Tenant, tenant_id)
            assert tenant is not None
            if changes:
                administrator = self.admin(session, principal, tenant_id)
                if "rejected_retention_days" in changes:
                    tenant.rejected_retention_days = changes["rejected_retention_days"]
                if "other_candidate_retention_days" in changes:
                    tenant.candidate_retention_days = changes["other_candidate_retention_days"]
                self.audit(session, administrator, "retention.settings_changed", tenant_id, changes)
            return {
                "rejected_retention_days": tenant.rejected_retention_days,
                "other_candidate_retention_days": tenant.candidate_retention_days,
            }
