import hashlib
import secrets
from dataclasses import dataclass
from datetime import timedelta
from unicodedata import normalize
from uuid import UUID

from pwdlib import PasswordHash
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from recruitment.common.services.persistence import advisory_lock
from recruitment.common.services.sqlalchemy_database import Database
from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.core.time import utcnow
from recruitment.modules.auth.models.auth_session import AuthSession
from recruitment.modules.auth.models.login_attempt import LoginAttempt
from recruitment.modules.auth.models.user import User
from recruitment.modules.auth.services.tokens import ACCESS_SECONDS, REFRESH_SECONDS, claims, issue


@dataclass(frozen=True)
class Principal:
    user_id: UUID
    session_id: UUID


class AuthService:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db, self.settings = db, settings
        self.hasher = PasswordHash.recommended()
        self.dummy_hash = self.hasher.hash(secrets.token_urlsafe(32))

    def register(self, email: str, password: str, name: str = "") -> UUID:
        try:
            with self.db.transaction(self.db.auth) as session:
                user = User(
                    email=email.strip().casefold(),
                    password_hash=self.hasher.hash(password),
                    name=name.strip(),
                )
                session.add(user)
                session.flush()
                return user.id
        except IntegrityError as exc:
            raise AppError(
                "ACCOUNT_CONFLICT", "An account cannot be created with these details.", 409
            ) from exc

    def login(self, email: str, password: str) -> tuple[str, str]:
        identity = hashlib.sha256(email.strip().casefold().encode()).hexdigest()
        error: AppError | None = None
        tokens: tuple[str, str] | None = None
        with self.db.transaction(self.db.auth) as session:
            advisory_lock(session, f"login:{identity}")
            now = utcnow()
            session.execute(
                delete(LoginAttempt).where(LoginAttempt.created_at < now - timedelta(days=1))
            )
            count = (
                session.scalar(
                    select(func.count())
                    .select_from(LoginAttempt)
                    .where(
                        LoginAttempt.identity_hash == identity,
                        LoginAttempt.created_at > now - timedelta(minutes=15),
                    )
                )
                or 0
            )
            if count >= self.settings.login_attempt_limit:
                error = AppError("RATE_LIMITED", "Try signing in again later.", 429)
            else:
                session.add(LoginAttempt(identity_hash=identity))
                user = session.scalar(select(User).where(User.email == email.strip().casefold()))
                stored = user.password_hash if user and user.password_hash else self.dummy_hash
                valid = self.verify_password(password, stored)
                if not user or not user.password_hash or not valid:
                    error = AppError("INVALID_CREDENTIALS", "Email or password is incorrect.", 401)
                else:
                    if not stored.startswith("$"):
                        user.password_hash = self.hasher.hash(password)
                    tokens = self.start_session(session, user.id)
        if error:
            raise error
        assert tokens is not None
        return tokens

    def verify_password(self, password: str, stored: str) -> bool:
        if stored.startswith("$"):
            return self.hasher.verify(password, stored)
        salt, separator, value = stored.partition(":")
        if separator != ":" or len(salt) != 32 or len(value) != 128:
            return False
        computed = hashlib.scrypt(
            normalize("NFKC", password).encode(),
            salt=salt.encode(),
            n=16_384,
            r=16,
            p=1,
            dklen=64,
            maxmem=64 * 1024 * 1024,
        )
        return secrets.compare_digest(computed.hex(), value)

    def start_session(self, session: Session, user_id: UUID) -> tuple[str, str]:
        advisory_lock(session, f"session:{user_id}")
        now = utcnow()
        active = session.scalars(
            select(AuthSession)
            .where(
                AuthSession.user_id == user_id,
                AuthSession.revoked_at.is_(None),
                AuthSession.expires_at > now,
            )
            .order_by(AuthSession.created_at)
        ).all()
        for old in active[: max(0, len(active) - self.settings.session_limit + 1)]:
            old.revoked_at = now
        refresh = secrets.token_urlsafe(48)
        record = AuthSession(
            user_id=user_id,
            token_hash=hashlib.sha256(refresh.encode()).hexdigest(),
            expires_at=now + timedelta(seconds=REFRESH_SECONDS),
        )
        session.add(record)
        session.flush()
        return self.access_token(record), refresh

    def access_token(self, record: AuthSession) -> str:
        return issue(
            self.settings,
            "access",
            ACCESS_SECONDS,
            {"sub": str(record.user_id), "sid": str(record.id)},
        )

    def refresh(self, token: str) -> tuple[str, str]:
        with self.db.transaction(self.db.auth) as session:
            record = session.scalar(
                select(AuthSession)
                .where(
                    AuthSession.token_hash == hashlib.sha256(token.encode()).hexdigest(),
                    AuthSession.revoked_at.is_(None),
                    AuthSession.expires_at > utcnow(),
                )
                .with_for_update()
            )
            if not record:
                raise AppError("UNAUTHENTICATED", "Sign in to continue.", 401)
            rotated = secrets.token_urlsafe(48)
            record.token_hash = hashlib.sha256(rotated.encode()).hexdigest()
            return self.access_token(record), rotated

    def authenticate(self, token: str) -> Principal:
        with self.db.transaction(self.db.auth) as session:
            return self.authenticate_in_session(session, token)

    def authenticate_in_session(self, session: Session, token: str) -> Principal:
        payload = claims(self.settings, "access", token)
        try:
            user_id, session_id = UUID(payload["sub"]), UUID(payload["sid"])
        except (AttributeError, KeyError, TypeError, ValueError):
            raise AppError("UNAUTHENTICATED", "Sign in to continue.", 401) from None
        record = session.scalar(
            select(AuthSession).where(
                AuthSession.id == session_id,
                AuthSession.user_id == user_id,
                AuthSession.revoked_at.is_(None),
                AuthSession.expires_at > utcnow(),
            )
        )
        if not record:
            raise AppError("UNAUTHENTICATED", "Sign in to continue.", 401)
        return Principal(record.user_id, record.id)

    def logout(self, principal: Principal) -> None:
        with self.db.transaction(self.db.auth) as session:
            session.execute(
                update(AuthSession)
                .where(
                    AuthSession.id == principal.session_id, AuthSession.user_id == principal.user_id
                )
                .values(revoked_at=utcnow())
            )
