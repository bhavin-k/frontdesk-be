from dataclasses import dataclass
from typing import Annotated, cast

from fastapi import Depends, Request

from recruitment.modules.auth.services.accounts import AccountService
from recruitment.modules.auth.services.auth import AuthService
from recruitment.modules.company.services.invites import InviteService
from recruitment.modules.company.services.tenancy import TenancyService


@dataclass
class Container:
    auth: AuthService
    tenants: TenancyService
    accounts: AccountService
    invites: InviteService


def container(request: Request) -> Container:
    return cast(Container, request.app.state.container)


Services = Annotated[Container, Depends(container)]
