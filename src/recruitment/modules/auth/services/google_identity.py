"""Authorize Frontdesk accounts with a verified Google ID token."""

import secrets
from urllib.parse import urlencode
from uuid import UUID

import httpx
import jwt
from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from recruitment.core.errors import AppError
from recruitment.modules.auth.models.user import User
from recruitment.modules.auth.services.auth import AuthService, Principal
from recruitment.modules.auth.services.tokens import GOOGLE_STATE_SECONDS, claims, issue

CALLBACK = "/api/auth/callback/google"
AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
KEYS = jwt.PyJWKClient("https://www.googleapis.com/oauth2/v3/certs", timeout=10)
EMAIL = TypeAdapter(EmailStr)


def enabled(auth: AuthService) -> bool:
    return bool(
        auth.settings.google_client_id and auth.settings.google_client_secret.get_secret_value()
    )


def start(auth: AuthService, principal: Principal | None) -> tuple[str, str]:
    if not enabled(auth):
        raise AppError("GOOGLE_UNAVAILABLE", "Google sign-in is unavailable.", 503)
    settings = auth.settings
    state = issue(
        settings,
        "google",
        GOOGLE_STATE_SECONDS,
        {
            "nonce": secrets.token_urlsafe(32),
            "link_user": str(principal.user_id) if principal else "",
        },
    )
    query = urlencode(
        {
            "client_id": settings.google_client_id,
            "redirect_uri": settings.public_app_url.rstrip("/") + CALLBACK,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "nonce": claims(settings, "google", state)["nonce"],
            "prompt": "select_account",
        }
    )
    return AUTHORIZE + "?" + query, state


def complete(
    auth: AuthService, code: str, state: str, expected: str, principal: Principal | None
) -> tuple[str, str]:
    if not enabled(auth) or not secrets.compare_digest(state, expected):
        raise invalid_google()
    settings = auth.settings
    request = claims(settings, "google", state)
    link_user = request["link_user"]
    if link_user and (not principal or str(principal.user_id) != link_user):
        raise invalid_google()
    try:
        with httpx.Client(timeout=12) as client:
            response = client.post(
                TOKEN,
                data={
                    "code": code,
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret.get_secret_value(),
                    "redirect_uri": settings.public_app_url.rstrip("/") + CALLBACK,
                    "grant_type": "authorization_code",
                },
            )
            response.raise_for_status()
            token = response.json()["id_token"]
        profile = jwt.decode(
            token,
            KEYS.get_signing_key_from_jwt(token).key,
            algorithms=["RS256"],
            audience=settings.google_client_id,
            issuer=["https://accounts.google.com", "accounts.google.com"],
            options={"require": ["exp", "iat", "sub", "nonce", "email"]},
        )
        email = EMAIL.validate_python(profile["email"]).casefold()
        subject = profile["sub"]
        if (
            profile["nonce"] != request["nonce"]
            or profile.get("email_verified") is not True
            or not subject
        ):
            raise invalid_google()
    except (httpx.HTTPError, jwt.PyJWTError, ValidationError, TypeError, KeyError, ValueError):
        raise invalid_google() from None

    try:
        with auth.db.transaction(auth.db.auth) as session:
            linked = session.scalar(select(User).where(User.google_subject == subject))
            if link_user:
                user = session.get(User, UUID(link_user))
                if not user or user.email != email or (linked and linked.id != user.id):
                    raise invalid_google()
                if user.google_subject and user.google_subject != subject:
                    raise invalid_google()
                user.google_subject = subject
                user.email_verified = True
            elif linked:
                user = linked
            else:
                if session.scalar(select(User.id).where(User.email == email)):
                    raise AppError(
                        "GOOGLE_LINK_REQUIRED",
                        "Sign in with your password, then link Google under Account settings.",
                        409,
                    )
                name = profile.get("name")
                user = User(
                    email=email,
                    name=name[:200] if isinstance(name, str) else "",
                    google_subject=subject,
                    email_verified=True,
                )
                session.add(user)
                session.flush()
            return auth.start_session(session, user.id)
    except IntegrityError:
        raise invalid_google() from None


def invalid_google() -> AppError:
    return AppError("GOOGLE_SIGN_IN_FAILED", "Google sign-in could not be completed.", 401)
