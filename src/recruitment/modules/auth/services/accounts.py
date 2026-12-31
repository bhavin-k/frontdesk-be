"""Signup email codes and password reset links, sent from the platform mailbox."""

import hmac
import logging
import secrets
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from recruitment.common.services.persistence import advisory_lock
from recruitment.core.errors import AppError, ProviderError
from recruitment.core.time import utcnow
from recruitment.modules.auth.models.auth_session import AuthSession
from recruitment.modules.auth.models.auth_token import AuthToken
from recruitment.modules.auth.models.login_attempt import LoginAttempt
from recruitment.modules.auth.models.user import User
from recruitment.modules.auth.services.auth import (
    AuthService,
    attempts,
    client_digest,
    digest,
)
from recruitment.modules.auth.services.platform_mail import PlatformMail
from recruitment.modules.auth.services.tokens import signing_key

logger = logging.getLogger(__name__)
SIGNUP_CODE, PASSWORD_RESET = "signup_code", "password_reset"
CODE_TTL = timedelta(minutes=10)
RESET_TTL = timedelta(minutes=30)
CODE_GUESSES = 5
SEND_WINDOW = timedelta(hours=1)
SENDS_PER_EMAIL = 5
SENDS_PER_CLIENT = 20


class AccountService:
    def __init__(self, auth: AuthService, mail: PlatformMail) -> None:
        self.auth, self.db, self.mail = auth, auth.db, mail

    def code_hash(self, token_id: UUID, code: str) -> str:
        key = signing_key(self.auth.settings).encode()
        return hmac.new(key, f"signup-code:{token_id}:{code}".encode(), "sha256").hexdigest()

    def limit_client(self, kind: str, email: str, client: str | None) -> None:
        origin = client_digest(client)
        with self.db.transaction(self.db.auth) as session:
            advisory_lock(session, f"{kind}:{origin}")
            if attempts(session, kind, origin, SEND_WINDOW) >= SENDS_PER_CLIENT:
                raise AppError("RATE_LIMITED", "Try again later.", 429)
            session.add(
                LoginAttempt(
                    kind=kind, identity_hash=digest(email.strip().casefold()), client_hash=origin
                )
            )

    def issue(self, session: Session, user_id: UUID, kind: str) -> str | None:
        """Replace the user's open code or link, unless this email reached its hourly limit."""
        advisory_lock(session, f"auth-token:{user_id}")
        now = utcnow()
        session.execute(delete(AuthToken).where(AuthToken.created_at < now - timedelta(days=1)))
        sent = session.scalar(
            select(func.count())
            .select_from(AuthToken)
            .where(
                AuthToken.user_id == user_id,
                AuthToken.kind == kind,
                AuthToken.created_at > now - SEND_WINDOW,
            )
        )
        if (sent or 0) >= SENDS_PER_EMAIL:
            return None
        session.execute(
            update(AuthToken)
            .where(
                AuthToken.user_id == user_id, AuthToken.kind == kind, AuthToken.used_at.is_(None)
            )
            .values(used_at=now)
        )
        token_id = uuid4()
        if kind == SIGNUP_CODE:
            secret = f"{secrets.randbelow(10**6):06d}"
            hashed, ttl = self.code_hash(token_id, secret), CODE_TTL
        else:
            secret = secrets.token_urlsafe(32)
            hashed, ttl = digest(secret), RESET_TTL
        session.add(
            AuthToken(
                id=token_id, kind=kind, token_hash=hashed, user_id=user_id, expires_at=now + ttl
            )
        )
        return secret

    def prepare(self, email: str, kind: str) -> tuple[str, str] | None:
        with self.db.transaction(self.db.auth) as session:
            user = session.scalar(select(User).where(User.email == email.strip().casefold()))
            if not user or (kind == SIGNUP_CODE and user.email_verified):
                return None
            secret = self.issue(session, user.id, kind)
            return (user.email, secret) if secret else None

    def send_code(self, email: str) -> None:
        if prepared := self.prepare(email, SIGNUP_CODE):
            address, code = prepared
            self.deliver(
                address,
                f"Your Frontdesk code is {code}",
                f"Your Frontdesk verification code is {code}.\n\n"
                "It expires in 10 minutes. If you did not sign up, ignore this email.",
            )

    def send_reset(self, email: str) -> None:
        if prepared := self.prepare(email, PASSWORD_RESET):
            address, token = prepared
            link = f"{self.auth.settings.public_app_url.rstrip('/')}/reset-password?token={token}"
            self.deliver(
                address,
                "Reset your Frontdesk password",
                "Use this link to choose a new password. It works once and expires in 30 minutes."
                f"\n\n{link}\n\nIf you did not ask for this, ignore this email.",
            )

    def deliver(self, to: str, subject: str, body: str) -> None:
        # Runs after the response; a failure is logged and the user can ask again.
        try:
            self.mail.send(to, subject, body)
        except (AppError, ProviderError) as exc:
            logger.warning("platform_mail.failed code=%s", getattr(exc, "code", type(exc)))

    def verify_code(self, email: str, code: str) -> tuple[str, str]:
        tokens: tuple[str, str] | None = None
        with self.db.transaction(self.db.auth) as session:
            user = session.scalar(select(User).where(User.email == email.strip().casefold()))
            token = (
                session.scalar(
                    select(AuthToken)
                    .where(
                        AuthToken.user_id == user.id,
                        AuthToken.kind == SIGNUP_CODE,
                        AuthToken.used_at.is_(None),
                        AuthToken.expires_at > utcnow(),
                        AuthToken.attempts < CODE_GUESSES,
                    )
                    .order_by(AuthToken.created_at.desc())
                    .limit(1)
                    .with_for_update()
                )
                if user and not user.email_verified
                else None
            )
            if user and token:
                if hmac.compare_digest(token.token_hash, self.code_hash(token.id, code)):
                    token.used_at, user.email_verified = utcnow(), True
                    tokens = self.auth.start_session(session, user.id)
                else:
                    token.attempts += 1
        if tokens is None:
            raise AppError(
                "CODE_INVALID", "That code is incorrect or expired. Request a new code.", 400
            )
        return tokens

    def reset_password(self, token: str, password: str) -> None:
        with self.db.transaction(self.db.auth) as session:
            record = session.scalar(
                select(AuthToken)
                .where(
                    AuthToken.token_hash == digest(token),
                    AuthToken.kind == PASSWORD_RESET,
                    AuthToken.used_at.is_(None),
                    AuthToken.expires_at > utcnow(),
                )
                .with_for_update()
            )
            user = session.get(User, record.user_id) if record else None
            if not user:
                raise AppError("RESET_LINK_INVALID", "This reset link is invalid or expired.", 400)
            now = utcnow()
            # The link proves the mailbox, so it also verifies the email address.
            user.password_hash, user.email_verified = self.auth.hasher.hash(password), True
            session.execute(
                update(AuthToken)
                .where(
                    AuthToken.user_id == user.id,
                    AuthToken.kind == PASSWORD_RESET,
                    AuthToken.used_at.is_(None),
                )
                .values(used_at=now)
            )
            session.execute(
                update(AuthSession)
                .where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
                .values(revoked_at=now)
            )

    def require_verified(self, user_id: UUID, message: str) -> None:
        with self.db.transaction(self.db.auth) as session:
            user = session.get(User, user_id)
            if not user or not user.email_verified:
                raise AppError("EMAIL_UNVERIFIED", message, 403)
