from fastapi import APIRouter, BackgroundTasks, Response
from pydantic import EmailStr, Field, SecretStr

from recruitment.common.api.schemas import Credentials, MeRead, Registration, Schema, SessionRead
from recruitment.common.api.services import Services
from recruitment.core.errors import AppError
from recruitment.modules.auth.models.user import User
from recruitment.modules.auth.routes.dependencies import Actor, ClientAddress
from recruitment.modules.auth.services.tokens import ACCESS_SECONDS

router = APIRouter(prefix="/api/v1", tags=["Authentication"])
ACCEPTED = {"accepted": True}


class RefreshInput(Schema):
    token: str = Field(min_length=32, max_length=128)


class EmailInput(Schema):
    email: EmailStr


class CodeInput(EmailInput):
    code: str = Field(pattern=r"^[0-9]{6}$")


class ResetInput(Schema):
    token: str = Field(min_length=32, max_length=128)
    password: SecretStr = Field(min_length=8, max_length=128)


def session_response(tokens: tuple[str, str]) -> SessionRead:
    return SessionRead(access_token=tokens[0], refresh_token=tokens[1], expires_in=ACCESS_SECONDS)


@router.post("/auth/users", status_code=202)
def register(
    payload: Registration, client: ClientAddress, services: Services, background: BackgroundTasks
) -> dict[str, str]:
    email = str(payload.email)
    services.auth.register(email, payload.password.get_secret_value(), payload.name, client)
    background.add_task(services.accounts.send_code, email)
    return {"email": email.strip().casefold()}


# Codes and reset links go out after the response, so unknown emails answer identically.
@router.post("/auth/email-codes", status_code=202)
def resend_code(
    payload: EmailInput, client: ClientAddress, services: Services, background: BackgroundTasks
) -> dict[str, bool]:
    services.accounts.limit_client("code", str(payload.email), client)
    background.add_task(services.accounts.send_code, str(payload.email))
    return ACCEPTED


@router.post("/auth/email-codes/verify", response_model=SessionRead)
def verify_code(payload: CodeInput, services: Services) -> SessionRead:
    return session_response(services.accounts.verify_code(str(payload.email), payload.code))


@router.post("/auth/password-resets", status_code=202)
def forgot_password(
    payload: EmailInput, client: ClientAddress, services: Services, background: BackgroundTasks
) -> dict[str, bool]:
    services.accounts.limit_client("reset", str(payload.email), client)
    background.add_task(services.accounts.send_reset, str(payload.email))
    return ACCEPTED


@router.post("/auth/password-resets/confirm", status_code=204)
def reset_password(payload: ResetInput, services: Services) -> Response:
    services.accounts.reset_password(payload.token, payload.password.get_secret_value())
    return Response(status_code=204)


@router.post("/auth/sessions", response_model=SessionRead)
def login(payload: Credentials, client: ClientAddress, services: Services) -> SessionRead:
    return session_response(
        services.auth.login(str(payload.email), payload.password.get_secret_value(), client)
    )


@router.post("/auth/sessions/refresh", response_model=SessionRead)
def refresh(payload: RefreshInput, services: Services) -> SessionRead:
    return session_response(services.auth.refresh(payload.token))


# No rotation and the same 204 for unknown tokens, so this cannot test whether a token is live.
@router.post("/auth/sessions/revoke", status_code=204)
def revoke(payload: RefreshInput, client: ClientAddress, services: Services) -> Response:
    services.auth.revoke(payload.token, client)
    return Response(status_code=204)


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
        }


@router.delete("/auth/sessions/current", status_code=204)
def logout(actor: Actor, services: Services) -> Response:
    services.auth.logout(actor)
    return Response(status_code=204)


@router.get("/me", response_model=MeRead)
def me(actor: Actor, services: Services) -> MeRead:
    return MeRead.model_validate(
        {
            "user_id": actor.user_id,
            "memberships": services.tenants.memberships(actor),
            "invites": services.invites.received(actor),
        }
    )
