import hmac
from ipaddress import ip_address
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from recruitment.common.api.services import Services
from recruitment.core.errors import AppError
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.company.models.access import allowed

bearer = HTTPBearer(auto_error=False)


def session_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> str:
    if not credentials:
        raise AppError("UNAUTHENTICATED", "Sign in to continue.", 401)
    return credentials.credentials


SessionToken = Annotated[str, Depends(session_token)]


def principal(services: Services, token: SessionToken, request: Request) -> Principal:
    actor = services.auth.authenticate(token)
    tenant = request.path_params.get("tenant_id")
    if tenant:
        role = services.tenants.role(actor, UUID(str(tenant)))
        resource = request.url.path.split(f"/tenants/{tenant}/", 1)[-1]
        if not allowed(role, request.method, resource):
            raise AppError("FORBIDDEN", "Your company role does not allow this action.", 403)
    return actor


Actor = Annotated[Principal, Depends(principal)]


# The web app sends the browser's address with the shared proxy secret. Without the secret the
# header is ignored, so a caller cannot pick its own rate-limit bucket.
CLIENT_HEADER = "x-frontdesk-client-ip"
PROXY_SECRET_HEADER = "x-frontdesk-proxy-secret"


def client_address(request: Request, services: Services) -> str | None:
    secret = services.auth.settings.proxy_secret
    stated = request.headers.get(CLIENT_HEADER, "").strip()
    presented = request.headers.get(PROXY_SECRET_HEADER, "")
    if (
        stated
        and secret
        and hmac.compare_digest(presented.encode(), secret.get_secret_value().encode())
    ):
        try:
            return str(ip_address(stated))
        except ValueError:
            return None
    return request.client.host if request.client else None


ClientAddress = Annotated[str | None, Depends(client_address)]
