"""Email invites to join a company, claimed by signing in with the invited address."""

import logging
from datetime import timedelta
from typing import Any
from urllib.parse import quote
from uuid import UUID

from sqlalchemy import select, update

from recruitment.common.models.tenant import Tenant
from recruitment.common.models.tenant_member import Member
from recruitment.common.services.persistence import advisory_lock, missing
from recruitment.core.errors import AppError, ProviderError
from recruitment.core.time import utcnow
from recruitment.modules.auth.models.user import User
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.auth.services.platform_mail import PlatformMail
from recruitment.modules.company.models.member_invite import MemberInvite
from recruitment.modules.company.models.workspace_rules import Role
from recruitment.modules.company.services.tenancy import TenancyService

logger = logging.getLogger(__name__)
INVITE_TTL = timedelta(days=7)
HISTORY_LIMIT = 100
ROLE_NAMES: dict[Role, str] = {"admin": "an Administrator", "recruiter": "a Recruiter / HR member"}


def summary(invite: MemberInvite) -> dict[str, Any]:
    expired = invite.status == "pending" and invite.expires_at <= utcnow()
    return {
        "id": invite.id,
        "email": invite.email,
        "role": invite.role,
        "status": "expired" if expired else invite.status,
        "sent_at": invite.sent_at,
        "expires_at": invite.expires_at,
    }


class InviteService:
    def __init__(self, tenants: TenancyService, mail: PlatformMail) -> None:
        self.tenants, self.db, self.mail = tenants, tenants.db, mail

    def history(self, principal: Principal, tenant_id: UUID) -> list[dict[str, Any]]:
        with self.tenants.scope(principal, tenant_id) as session:
            self.tenants.admin(session, principal, tenant_id)
            return [
                summary(invite)
                for invite in session.scalars(
                    select(MemberInvite)
                    .where(MemberInvite.tenant_id == tenant_id)
                    .order_by(MemberInvite.sent_at.desc())
                    .limit(HISTORY_LIMIT)
                )
            ]

    def send(self, principal: Principal, tenant_id: UUID, email: str, role: Role) -> dict[str, Any]:
        """Save or renew the invite for this address, then email it."""
        email = email.strip().casefold()
        with self.tenants.scope(principal, tenant_id) as session:
            administrator = self.tenants.admin(session, principal, tenant_id)
            user = session.scalar(select(User).where(User.email == email))
            if user and session.scalar(
                select(Member.id).where(
                    Member.tenant_id == tenant_id, Member.user_id == user.id, Member.active
                )
            ):
                raise AppError("ALREADY_MEMBER", "This person is already in your company.", 409)
            invite = session.scalar(
                select(MemberInvite).where(
                    MemberInvite.tenant_id == tenant_id, MemberInvite.email == email
                )
            )
            if invite is None:
                invite = MemberInvite(tenant_id=tenant_id, email=email)
                session.add(invite)
            invite.role, invite.status, invite.sent_at = role, "pending", utcnow()
            invite.expires_at = invite.sent_at + INVITE_TTL
            session.flush()
            self.tenants.audit(session, administrator, "member.invited", invite.id, {"role": role})
            tenant = session.get(Tenant, tenant_id)
            assert tenant is not None
            # A line break in the name must not reach the email subject.
            company, result = " ".join(tenant.name.split()), summary(invite)
        page = "login" if user else "signup"
        link = f"{self.mail.settings.public_app_url.rstrip('/')}/{page}?email={quote(email)}"
        try:
            self.mail.send(
                email,
                f"Join {company} on Frontdesk",
                f"You have been invited to join {company} on Frontdesk as {ROLE_NAMES[role]}.\n\n"
                f"{'Log in' if user else 'Create your account'} with this email address, "
                f"{email}, then choose Join {company}:\n\n{link}\n\n"
                "The invite expires in 7 days. If you did not expect it, ignore this email.",
            )
        except (AppError, ProviderError) as exc:
            logger.warning("member_invite.email_failed code=%s", getattr(exc, "code", type(exc)))
            raise AppError(
                "INVITE_NOT_SENT",
                "The invite is saved, but its email could not be sent. Resend it in a minute.",
                503,
            ) from exc
        return result

    def cancel(self, principal: Principal, tenant_id: UUID, invite_id: UUID) -> None:
        with self.tenants.scope(principal, tenant_id) as session:
            administrator = self.tenants.admin(session, principal, tenant_id)
            cancelled = session.scalar(
                update(MemberInvite)
                .where(
                    MemberInvite.tenant_id == tenant_id,
                    MemberInvite.id == invite_id,
                    MemberInvite.status == "pending",
                )
                .values(status="cancelled")
                .returning(MemberInvite.id)
            )
            if cancelled is None:
                raise missing()
            self.tenants.audit(session, administrator, "member.invite_cancelled", invite_id, {})

    def received(self, principal: Principal) -> list[dict[str, Any]]:
        """List the open invites for the signed-in person's verified email address."""
        with self.db.transaction(self.db.auth) as session:
            return [
                dict(row)
                for row in session.execute(
                    select(MemberInvite.id, Tenant.name, MemberInvite.role)
                    .join(Tenant, MemberInvite.tenant_id == Tenant.id)
                    .join(User, User.email == MemberInvite.email)
                    .where(
                        User.id == principal.user_id,
                        User.email_verified,
                        MemberInvite.status == "pending",
                        MemberInvite.expires_at > utcnow(),
                        Tenant.status == "active",
                    )
                    .order_by(MemberInvite.created_at)
                ).mappings()
            ]

    def accept(self, principal: Principal, invite_id: UUID) -> dict[str, Any]:
        with self.db.transaction(self.db.auth) as session:
            tenant_id = session.scalar(
                select(MemberInvite.tenant_id).where(MemberInvite.id == invite_id)
            )
            if tenant_id:
                # The lock that role changes and removals take, so they cannot interleave.
                advisory_lock(session, f"company-members:{tenant_id}")
            invite = session.scalar(
                select(MemberInvite)
                .join(Tenant, MemberInvite.tenant_id == Tenant.id)
                .join(User, User.email == MemberInvite.email)
                .where(
                    MemberInvite.id == invite_id,
                    MemberInvite.status == "pending",
                    MemberInvite.expires_at > utcnow(),
                    User.id == principal.user_id,
                    User.email_verified,
                    Tenant.status == "active",
                )
            )
            if invite is None:
                raise AppError(
                    "INVITE_INVALID",
                    "This invite was cancelled or has expired. Ask for a new one.",
                    404,
                )
            member = session.scalar(
                select(Member).where(
                    Member.tenant_id == invite.tenant_id, Member.user_id == principal.user_id
                )
            )
            if member is None:
                member = Member(
                    tenant_id=invite.tenant_id, user_id=principal.user_id, role=invite.role
                )
                session.add(member)
            elif not member.active:
                member.active, member.role = True, invite.role
            invite.status = "joined"
            session.flush()
            self.tenants.audit(
                session, member, "member.added", principal.user_id, {"role": member.role}
            )
            return {"tenant_id": member.tenant_id, "role": member.role}
