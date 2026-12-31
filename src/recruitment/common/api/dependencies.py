from typing import Annotated, cast
from uuid import UUID

from fastapi import Depends, Request

from recruitment.common.api.services import Services
from recruitment.core.errors import AppError
from recruitment.modules.auth.routes.dependencies import Actor
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, recruiter_identity
from recruitment.modules.phase2 import Phase2

READ_METHODS = {"GET", "HEAD", "OPTIONS"}


def phase2(request: Request) -> Phase2:
    feature = cast(Phase2, request.app.state.phase2)
    if not feature.database.enabled:
        raise AppError("PHASE2_DISABLED", "Bulk intake is unavailable.", 503)
    return feature


def hr_identity(
    request: Request, tenant_id: UUID, actor: Actor, services: Services
) -> ActorIdentity:
    return recruiter_identity(
        services.tenants, actor, tenant_id, read_only=request.method in READ_METHODS
    )


Feature = Annotated[Phase2, Depends(phase2)]
HR = Annotated[ActorIdentity, Depends(hr_identity)]
