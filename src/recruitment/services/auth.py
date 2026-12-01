from dataclasses import dataclass, replace
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from recruitment.adapters.db.better_auth import BetterAuthSession
from recruitment.adapters.db.session import Database
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.core.time import utcnow


@dataclass(frozen=True)
class Principal:
    user_id: UUID
    session_id: UUID
    # Set by the request dependency after it confirmed membership of this tenant in the
    # same transaction as the token check. TenancyService.scope then skips its own lookup.
    verified_tenant: UUID | None = None


class AuthService:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db, self.settings = db, settings

    def authenticate(self, token: str) -> Principal:
        if not 32 <= len(token) <= 256:
            raise AppError("UNAUTHENTICATED", "Sign in to continue.", 401)
        with self.db.transaction(self.db.auth) as session:
            return self.authenticate_in_session(session, token)

    def authenticate_in_session(self, session: Session, token: str) -> Principal:
        if not 32 <= len(token) <= 256:
            raise AppError("UNAUTHENTICATED", "Sign in to continue.", 401)
        web_session = session.scalar(
            select(BetterAuthSession).where(
                BetterAuthSession.token == token,
                BetterAuthSession.expires_at > utcnow(),
            )
        )
        if not web_session:
            raise AppError("UNAUTHENTICATED", "Sign in to continue.", 401)
        return Principal(web_session.user_id, web_session.id)

    def authorize(self, token: str, tenant_id: UUID | None) -> tuple[Principal, str | None]:
        """Check the token and, for tenant routes, the caller's role in one transaction."""
        if not 32 <= len(token) <= 256:
            raise AppError("UNAUTHENTICATED", "Sign in to continue.", 401)
        with self.db.transaction(self.db.auth) as session:
            actor = self.authenticate_in_session(session, token)
            if tenant_id is None:
                return actor, None
            role = session.scalar(
                text("SELECT role FROM my_memberships(:actor) WHERE tenant_id = :tenant"),
                {"actor": actor.user_id, "tenant": tenant_id},
            )
        if role not in {"admin", "manager", "recruiter", "viewer"}:
            raise AppError("RESOURCE_NOT_FOUND", "The requested record was not found.", 404)
        return replace(actor, verified_tenant=tenant_id), role
