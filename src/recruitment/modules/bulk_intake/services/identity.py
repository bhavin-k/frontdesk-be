from dataclasses import dataclass
from uuid import UUID

from psycopg.types.json import Jsonb
from sqlalchemy import select

from recruitment.common.models.database import Connection
from recruitment.common.models.tenant import Tenant
from recruitment.common.models.tenant_member import Member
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


def legacy_identity(tenancy: TenancyService, actor: Principal, tenant_id: UUID) -> ActorIdentity:
    with tenancy.scope(actor, tenant_id) as session:
        tenant = session.get(Tenant, tenant_id)
        member = session.scalar(
            select(Member).where(Member.tenant_id == tenant_id, Member.user_id == actor.user_id)
        )
        with tenancy.db.transaction(tenancy.db.auth) as auth_session:
            user = auth_session.get(User, actor.user_id)
            if not user or not tenant or not member or member.role == "viewer":
                raise AppError("FORBIDDEN", "Recruitment access is required.", 403)
            return ActorIdentity(
                tenant_id,
                tenant.name,
                tenant.timezone,
                user.id,
                user.name,
                user.email,
                member.id,
                "admin" if member.role == "admin" else "recruiter",
            )


def ensure_member(connection: Connection, identity: ActorIdentity) -> UUID:
    lock(connection, f"phase2-tenant:{identity.tenant_id}")
    tenant = connection.execute(
        "SELECT name, settings FROM frontdesk.tenants WHERE id = %s", (identity.tenant_id,)
    ).fetchone()
    if tenant and tenant["settings"].get("legacy_tenant_id") != str(identity.tenant_id):
        raise AppError("PHASE2_IDENTITY_COLLISION", "Review the shared tenant mapping.", 409)
    if not tenant:
        connection.execute(
            """INSERT INTO frontdesk.tenants (id, name, slug, timezone, settings)
               VALUES (%s, %s, %s, %s, %s)""",
            (
                identity.tenant_id,
                identity.tenant_name,
                f"recruitment-{identity.tenant_id}",
                identity.timezone,
                Jsonb({"legacy_tenant_id": str(identity.tenant_id)}),
            ),
        )
    connection.execute(
        """INSERT INTO frontdesk.users (id, email, name) VALUES (%s, %s, %s)
           ON CONFLICT (id) DO NOTHING""",
        (identity.user_id, identity.email, identity.user_name),
    )
    user = connection.execute(
        "SELECT email FROM frontdesk.users WHERE id = %s", (identity.user_id,)
    ).fetchone()
    if not user or user["email"].casefold() != identity.email.casefold():
        raise AppError("PHASE2_IDENTITY_COLLISION", "Review the shared user mapping.", 409)
    connection.execute(
        """INSERT INTO frontdesk.tenant_members (tenant_id, id, user_id, role)
           VALUES (%s, %s, %s, %s) ON CONFLICT (tenant_id, user_id) DO NOTHING""",
        (identity.tenant_id, identity.member_id, identity.user_id, identity.role),
    )
    member = connection.execute(
        """SELECT id FROM frontdesk.tenant_members
           WHERE tenant_id = %s AND user_id = %s AND active""",
        (identity.tenant_id, identity.user_id),
    ).fetchone()
    if not member:
        raise AppError("FORBIDDEN", "The shared membership is inactive.", 403)
    member_id: UUID = member["id"]
    return member_id
