import hashlib
import hmac
import secrets
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from datetime import timedelta
from unicodedata import normalize
from uuid import UUID

from pwdlib import PasswordHash
from sqlalchemy import and_, delete, func, or_, select, update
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
from recruitment.modules.auth.services.tokens import (
    ACCESS_SECONDS,
    REFRESH_SECONDS,
    claims,
    issue,
    signing_key,
)

LOGIN_WINDOW = timedelta(minutes=15)
# Failed sign-ins from one address across emails, and for one email across addresses. The
# per-email ceiling bounds guessing from many addresses without one address locking a user out.
CLIENT_LOGIN_LIMIT = 50
EMAIL_LOGIN_LIMIT = 100
SIGNUP_WINDOW = timedelta(hours=1)
SIGNUP_LIMIT = 5
REFRESH_GRACE = timedelta(seconds=30)
# Sign-outs from one address; generous because an office can share one address.
REVOKE_WINDOW = timedelta(minutes=15)
REVOKE_LIMIT = 60


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def client_digest(client: str | None) -> str:
    return digest("client:" + (client or "unknown"))


def attempts(session: Session, kind: str, client: str, since: timedelta) -> int:
    return (
        session.scalar(
            select(func.count())
            .select_from(LoginAttempt)
            .where(
                LoginAttempt.kind == kind,
                LoginAttempt.client_hash == client,
                LoginAttempt.created_at > utcnow() - since,
            )
        )
        or 0
    )


@dataclass(frozen=True)
class Principal:
    user_id: UUID
    session_id: UUID


class AuthService:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db, self.settings = db, settings
        self.hasher = PasswordHash.recommended()
        self.dummy_hash = self.hasher.hash(secrets.token_urlsafe(32))

    def register(
        self, email: str, password: str, name: str = "", client: str | None = None
    ) -> UUID:
        email = email.strip().casefold()
        origin = client_digest(client)
        with self.db.transaction(self.db.auth) as session:
            advisory_lock(session, f"signup:{origin}")
            if attempts(session, "signup", origin, SIGNUP_WINDOW) >= SIGNUP_LIMIT:
                raise AppError("RATE_LIMITED", "Try creating an account again later.", 429)
            session.add(
                LoginAttempt(kind="signup", identity_hash=digest(email), client_hash=origin)
            )
        try:
            with self.db.transaction(self.db.auth) as session:
                user = User(
                    email=email,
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

    def login(self, email: str, password: str, client: str | None = None) -> tuple[str, str]:
        email = email.strip().casefold()
        identity, origin = digest(email), client_digest(client)
        error: AppError | None = None
        tokens: tuple[str, str] | None = None
        with self.db.transaction(self.db.auth) as session:
            advisory_lock(session, f"login:{identity}")
            now = utcnow()
            session.execute(
                delete(LoginAttempt).where(LoginAttempt.created_at < now - timedelta(days=1))
            )
            pair, from_client, for_email = session.execute(
                select(
                    func.count().filter(
                        LoginAttempt.identity_hash == identity, LoginAttempt.client_hash == origin
                    ),
                    func.count().filter(LoginAttempt.client_hash == origin),
                    func.count().filter(LoginAttempt.identity_hash == identity),
                ).where(
                    LoginAttempt.kind == "login",
                    LoginAttempt.created_at > now - LOGIN_WINDOW,
                    or_(LoginAttempt.identity_hash == identity, LoginAttempt.client_hash == origin),
                )
            ).one()
            if (
                pair >= self.settings.login_attempt_limit
                or from_client >= CLIENT_LOGIN_LIMIT
                or for_email >= EMAIL_LOGIN_LIMIT
            ):
                error = AppError("RATE_LIMITED", "Try signing in again later.", 429)
            else:
                user = session.scalar(select(User).where(User.email == email))
                stored = user.password_hash if user and user.password_hash else self.dummy_hash
                valid = self.verify_password(password, stored)
                if not user or not user.password_hash or not valid:
                    session.add(LoginAttempt(identity_hash=identity, client_hash=origin))
                    error = AppError("INVALID_CREDENTIALS", "Email or password is incorrect.", 401)
                elif not user.email_verified:
                    # Only a correct password reveals the account; the code step follows.
                    error = AppError("EMAIL_UNVERIFIED", "Enter the code we emailed you.", 403)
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
            token_hash=digest(refresh),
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

    def successor(self, token: str) -> str:
        key = signing_key(self.settings).encode()
        mac = hmac.digest(key, b"refresh:" + token.encode(), "sha256")
        return urlsafe_b64encode(mac).rstrip(b"=").decode()

    def refresh(self, token: str) -> tuple[str, str]:
        presented, rotated = digest(token), self.successor(token)
        now = utcnow()
        with self.db.transaction(self.db.auth) as session:
            record = session.scalar(
                select(AuthSession)
                .where(
                    or_(
                        AuthSession.token_hash == presented,
                        and_(
                            AuthSession.previous_token_hash == presented,
                            AuthSession.rotated_at > now - REFRESH_GRACE,
                        ),
                    ),
                    AuthSession.revoked_at.is_(None),
                    AuthSession.expires_at > now,
                )
                .with_for_update()
            )
            if not record:
                raise AppError("UNAUTHENTICATED", "Sign in to continue.", 401)
            # Rotation is derived from the presented token, so parallel refreshes that lost the
            # race still receive the same new pair instead of signing the user out.
            if record.token_hash == presented:
                record.previous_token_hash, record.rotated_at = presented, now
                record.token_hash = digest(rotated)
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

    def revoke(self, token: str, client: str | None = None) -> None:
        """Revoke the session holding this refresh token, answering alike for unknown tokens."""
        presented, origin = digest(token), client_digest(client)
        now = utcnow()
        with self.db.transaction(self.db.auth) as session:
            advisory_lock(session, f"revoke:{origin}")
            if attempts(session, "revoke", origin, REVOKE_WINDOW) >= REVOKE_LIMIT:
                raise AppError("RATE_LIMITED", "Try signing out again later.", 429)
            session.add(LoginAttempt(kind="revoke", identity_hash=origin, client_hash=origin))
            session.execute(
                update(AuthSession)
                .where(
                    or_(
                        AuthSession.token_hash == presented,
                        and_(
                            AuthSession.previous_token_hash == presented,
                            AuthSession.rotated_at > now - REFRESH_GRACE,
                        ),
                    ),
                    AuthSession.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )

    def logout(self, principal: Principal) -> None:
        with self.db.transaction(self.db.auth) as session:
            session.execute(
                update(AuthSession)
                .where(
                    AuthSession.id == principal.session_id, AuthSession.user_id == principal.user_id
                )
                .values(revoked_at=utcnow())
            )
