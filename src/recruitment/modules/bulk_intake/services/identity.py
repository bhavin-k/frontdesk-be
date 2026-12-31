from dataclasses import dataclass
from uuid import UUID

from recruitment.common.models.database import Connection
from recruitment.common.models.tenant import Tenant
from recruitment.common.services.database import lock
from recruitment.core.errors import AppError
from recruitment.modules.auth.models.user import User
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.company.services.tenancy import TenancyService


@dataclass(frozen=True, slots=True)
class ActorIdentity:
    tenant_id: UUID
    tenant_name: str
    timezone: str
    user_id: UUID
    user_name: str
    email: str
    member_id: UUID
    role: str


def recruiter_identity(
    tenancy: TenancyService, actor: Principal, tenant_id: UUID, *, read_only: bool = False
) -> ActorIdentity:
    """Viewers may read; every change needs a recruiter or admin."""
    with tenancy.scope(actor, tenant_id) as session:
        tenant = session.get(Tenant, tenant_id)
        member = tenancy.membership(session, actor, tenant_id)
        user = session.get(User, actor.user_id)
        if not user or not tenant or (member.role == "viewer" and not read_only):
            raise AppError("FORBIDDEN", "Recruitment access is required.", 403)
        return ActorIdentity(
            tenant_id,
            tenant.name,
            tenant.timezone,
            user.id,
            user.name,
            user.email,
            member.id,
            member.role if member.role in {"admin", "viewer"} else "recruiter",
        )


def ensure_member(connection: Connection, identity: ActorIdentity) -> UUID:
    """Lock the workspace and return the actor's active membership that may make changes.

    The sign-in tables already hold the workspace, user and membership the identity came from.
    """
    lock(connection, f"phase2-tenant:{identity.tenant_id}")
    tenant = connection.execute(
        "SELECT status FROM frontdesk.tenants WHERE id = %s", (identity.tenant_id,)
    ).fetchone()
    if not tenant or tenant["status"] != "active":
        raise AppError("FORBIDDEN", "The workspace is inactive.", 403)
    member = connection.execute(
        """SELECT id FROM frontdesk.tenant_members
           WHERE tenant_id = %s AND user_id = %s AND active AND role <> 'viewer'""",
        (identity.tenant_id, identity.user_id),
    ).fetchone()
    if not member:
        raise AppError("FORBIDDEN", "The shared membership is inactive.", 403)
    member_id: UUID = member["id"]
    return member_id
