"""Require the standalone bearer token for internal API operations."""

from hmac import compare_digest
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from voice_agent.core.config import Settings


def internal_router(settings: Settings) -> APIRouter | None:
    """Keep internal routes disabled until an application bearer token is set."""
    token = settings.internal_token
    if token is None:
        return None
    bearer = HTTPBearer(auto_error=False)
    expected = token.get_secret_value().encode()

    async def authorize(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> None:
        if credentials is None or not compare_digest(credentials.credentials.encode(), expected):
            raise HTTPException(
                401, "Invalid internal token.", headers={"WWW-Authenticate": "Bearer"}
            )

    return APIRouter(prefix="/internal", dependencies=[Depends(authorize)])
