from fastapi import APIRouter, Request, Response
from pydantic import Field

from recruitment.common.api.schemas import Credentials, MeRead, Registration, Schema, SessionRead
from recruitment.common.api.services import Services
from recruitment.core.errors import AppError
from recruitment.modules.auth.models.user import User
from recruitment.modules.auth.routes.dependencies import Actor
from recruitment.modules.auth.services import google_identity
from recruitment.modules.auth.services.tokens import ACCESS_SECONDS

router = APIRouter(prefix="/api/v1", tags=["Authentication"])


class RefreshInput(Schema):
    token: str = Field(min_length=32, max_length=128)


class GoogleCallback(Schema):
    code: str = Field(min_length=1, max_length=4096)
    state: str = Field(min_length=1, max_length=8192)
    expected_state: str = Field(min_length=1, max_length=8192)


def session_response(tokens: tuple[str, str]) -> SessionRead:
    return SessionRead(access_token=tokens[0], refresh_token=tokens[1], expires_in=ACCESS_SECONDS)


@router.post("/auth/users", response_model=SessionRead, status_code=201)
def register(payload: Registration, services: Services) -> SessionRead:
    password = payload.password.get_secret_value()
    services.auth.register(str(payload.email), password, payload.name)
    return session_response(services.auth.login(str(payload.email), password))


@router.post("/auth/sessions", response_model=SessionRead)
def login(payload: Credentials, services: Services) -> SessionRead:
    return session_response(
        services.auth.login(str(payload.email), payload.password.get_secret_value())
    )


@router.post("/auth/sessions/refresh", response_model=SessionRead)
def refresh(payload: RefreshInput, services: Services) -> SessionRead:
    return session_response(services.auth.refresh(payload.token))


@router.get("/auth/sessions/current")
def profile(actor: Actor, services: Services) -> dict[str, object]:
    with services.auth.db.transaction(services.auth.db.auth) as session:
        user = session.get(User, actor.user_id)
        if not user:
            raise AppError("UNAUTHENTICATED", "Sign in to continue.", 401)
        return {
            "id": str(user.id),
            "name": user.name,
            "email": user.email,
            "emailVerified": user.email_verified,
            "googleLinked": bool(user.google_subject),
        }


@router.post("/auth/google")
def google_start(services: Services) -> dict[str, str]:
    url, state = google_identity.start(services.auth, None)
    return {"url": url, "state": state}


@router.post("/auth/google/link")
def google_link(actor: Actor, services: Services) -> dict[str, str]:
    url, state = google_identity.start(services.auth, actor)
    return {"url": url, "state": state}


@router.post("/auth/google/callback", response_model=SessionRead)
def google_callback(payload: GoogleCallback, request: Request, services: Services) -> SessionRead:
    authorization = request.headers.get("authorization", "")
    actor = (
        services.auth.authenticate(authorization[7:])
        if authorization.startswith("Bearer ")
        else None
    )
    return session_response(
        google_identity.complete(
            services.auth, payload.code, payload.state, payload.expected_state, actor
        )
    )


@router.delete("/auth/sessions/current", status_code=204)
def logout(actor: Actor, services: Services) -> Response:
    services.auth.logout(actor)
    return Response(status_code=204)


@router.get("/me", response_model=MeRead)
def me(actor: Actor, services: Services) -> MeRead:
    return MeRead.model_validate(
        {"user_id": actor.user_id, "memberships": services.tenants.memberships(actor)}
    )
