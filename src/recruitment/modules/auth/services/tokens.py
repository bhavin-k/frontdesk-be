"""Signed access tokens and short-lived Google authorization state."""

from datetime import timedelta
from typing import Any

import jwt

from recruitment.core.config import Settings
from recruitment.core.errors import AppError
from recruitment.core.time import utcnow

ACCESS_SECONDS = 900
REFRESH_SECONDS = 7 * 24 * 3600
GOOGLE_STATE_SECONDS = 600
ISSUER = "frontdesk"


def signing_key(settings: Settings) -> str:
    key = settings.auth_signing_key
    if not key or len(key.get_secret_value()) < 32:
        raise AppError("AUTH_UNAVAILABLE", "Sign-in is temporarily unavailable.", 503)
    return key.get_secret_value()


def issue(settings: Settings, audience: str, seconds: int, data: dict[str, Any]) -> str:
    now = utcnow()
    return jwt.encode(
        {
            **data,
            "iat": now,
            "exp": now + timedelta(seconds=seconds),
            "iss": ISSUER,
            "aud": audience,
        },
        signing_key(settings),
        algorithm="HS256",
    )


def claims(settings: Settings, audience: str, token: str) -> dict[str, Any]:
    if len(token) > 8192:
        raise AppError("UNAUTHENTICATED", "Sign in to continue.", 401)
    try:
        return jwt.decode(
            token,
            signing_key(settings),
            algorithms=["HS256"],
            audience=audience,
            issuer=ISSUER,
            options={"require": ["exp", "iat", "iss", "aud"]},
        )
    except jwt.InvalidTokenError:
        raise AppError("UNAUTHENTICATED", "Sign in to continue.", 401) from None
