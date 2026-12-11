from dataclasses import dataclass
from typing import Annotated, cast

from fastapi import Depends, Request

from recruitment.common.services.sqlalchemy_database import Database
from recruitment.modules.auth.services.auth import AuthService
from recruitment.modules.candidates.services.candidates import CandidateService
from recruitment.modules.company.services.tenancy import TenancyService
from recruitment.modules.dashboard.services.overview import OverviewService
from recruitment.modules.email.services.mail_notifications import MailNotifications
from recruitment.modules.email.services.mailboxes import MailboxService
from recruitment.modules.intake.services.recruitment import RecruitmentService
from recruitment.modules.openings.services.openings import OpeningService
from recruitment.modules.screening.services.screening_dashboard import ScreeningDashboard


@dataclass
class Container:
    db: Database
    auth: AuthService
    tenants: TenancyService
    recruitment: RecruitmentService
    mailboxes: MailboxService
    candidates: CandidateService
    notifications: MailNotifications
    overview: OverviewService
    openings: OpeningService
    screening: ScreeningDashboard


def container(request: Request) -> Container:
    return cast(Container, request.app.state.container)


Services = Annotated[Container, Depends(container)]
