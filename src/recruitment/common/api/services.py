from dataclasses import dataclass
from typing import Annotated, cast

from fastapi import Depends, Request

from recruitment.common.services.sqlalchemy_database import Database
from recruitment.modules.auth.services.auth import AuthService
from recruitment.modules.candidates.services.candidates import CandidateService
from recruitment.modules.company.services.tenancy import TenancyService
from recruitment.modules.dashboard.services.overview import OverviewService
from recruitment.modules.intake.services.recruitment import RecruitmentService
from recruitment.modules.openings.services.openings import OpeningService


@dataclass
class Container:
    db: Database
    auth: AuthService
    tenants: TenancyService
    recruitment: RecruitmentService
    candidates: CandidateService
    overview: OverviewService
    openings: OpeningService


def container(request: Request) -> Container:
    return cast(Container, request.app.state.container)


Services = Annotated[Container, Depends(container)]
