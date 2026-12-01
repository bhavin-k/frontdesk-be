from fastapi import APIRouter

from recruitment.api.dependencies import Actor, Services
from recruitment.api.schemas import MeRead

router = APIRouter(prefix="/api/v1", tags=["Authentication"])

# Sign-up, sign-in and sign-out are handled by Better Auth in the web app. The former
# /auth/users and /auth/sessions routes bypassed its rate limits and have been removed.


@router.get("/me", response_model=MeRead)
def me(actor: Actor, services: Services) -> MeRead:
    return MeRead.model_validate(
        {"user_id": actor.user_id, "memberships": services.tenants.memberships(actor)}
    )
