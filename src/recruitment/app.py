import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from time import perf_counter
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from recruitment.common.api.schemas import ErrorResponse
from recruitment.common.api.services import Container
from recruitment.common.services.observability import connect, shutdown
from recruitment.common.services.providers import Providers
from recruitment.common.services.sqlalchemy_database import Database
from recruitment.core.config import Settings
from recruitment.core.errors import AppError, ProviderError
from recruitment.core.logging import configure_provider_logging, database_error
from recruitment.modules.ats.routes import router as ats_router
from recruitment.modules.auth.routes import auth
from recruitment.modules.auth.services.accounts import AccountService
from recruitment.modules.auth.services.auth import AuthService
from recruitment.modules.auth.services.platform_mail import PlatformMail, auth_tenant_accounts
from recruitment.modules.bulk_intake.routes import router as bulk_router
from recruitment.modules.company.routes import invites, tenants
from recruitment.modules.company.services.invites import InviteService
from recruitment.modules.company.services.tenancy import TenancyService
from recruitment.modules.hr_review.routes import router as phase2_review_router
from recruitment.modules.jd_indexing.routes import router as jd_index_router
from recruitment.modules.phase2 import Phase2
from recruitment.modules.screening.routes import screening

logger = logging.getLogger(__name__)


class RequestLimit:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        size = 0

        async def limited_receive() -> Message:
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            path = scope.get("path", "")
            headers = dict(scope.get("headers", []))
            document_request = path.endswith("/openings") or path.endswith("/documents")
            maximum = (
                51 * 1024 * 1024
                if document_request and b"multipart/form-data" in headers.get(b"content-type", b"")
                else 11 * 1024 * 1024
            )
            if size > maximum:
                raise HTTPException(413, "Request body is too large.")
            return message

        await self.app(scope, limited_receive, send)


def error_response(
    request: Request,
    status: int,
    code: str,
    message: str,
    details: list[dict[str, Any]] | None = None,
) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else {}
    return JSONResponse(
        status_code=status,
        headers=headers,
        content={
            "error": {
                "code": code,
                "message": message,
                "details": details or [],
                "request_id": getattr(request.state, "request_id", str(uuid4())),
            }
        },
    )


def route(request: Request) -> str:
    # The route template, not the path: public booking paths carry the candidate's token.
    return str(getattr(request.scope.get("route"), "path", "unmatched"))


def create_app(settings: Settings | None = None, providers: Providers | None = None) -> FastAPI:
    configure_provider_logging()
    settings = settings or Settings()  # type: ignore[call-arg]
    db = Database(settings)
    providers = providers or Providers.from_settings(settings)
    tenancy = TenancyService(db)
    authentication = AuthService(db, settings)
    platform_mail = PlatformMail(settings, auth_tenant_accounts(db))
    services = Container(
        authentication,
        tenancy,
        AccountService(authentication, platform_mail),
        InviteService(tenancy, platform_mail),
    )
    phase2 = Phase2.configured(settings, providers.scanner, providers.converter)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        telemetry = None
        try:
            started = perf_counter()
            await run_in_threadpool(db.warm)
            app.state.database_warmup_seconds = perf_counter() - started
            logging.getLogger("uvicorn.error").info(
                "Restricted database connections prepared in %.3fs",
                app.state.database_warmup_seconds,
            )
            if settings.environment == "production":
                # Fail fast instead of on the first signup when the mailbox is not connected.
                await run_in_threadpool(platform_mail.mailbox)
            if phase2.database.enabled:
                telemetry = connect(
                    settings.langfuse_public_key,
                    settings.langfuse_secret_key,
                    settings.langfuse_base_url,
                    settings.langfuse_environment or settings.environment,
                )
                app.state.phase2 = replace(phase2, telemetry=telemetry)
            yield
        finally:
            try:
                await run_in_threadpool(shutdown, telemetry)
            finally:
                db.dispose()

    app = FastAPI(
        title="Frontdesk API",
        version="0.1.0",
        lifespan=lifespan,
        description="CV intake from uploads and new email, evidence matching and recruiter review.",
    )
    app.state.container = services
    app.state.phase2 = phase2
    app.state.performance_diagnostics = settings.environment == "development"
    app.add_middleware(RequestLimit)

    @app.middleware("http")
    async def request_headers(request: Request, call_next: Any) -> Any:
        request.state.request_id = str(uuid4())
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(AppError)
    async def application_error(request: Request, exc: AppError) -> JSONResponse:
        if exc.status >= 500:
            logger.error(
                "api.app_error code=%s status=%s route=%s request_id=%s",
                exc.code,
                exc.status,
                route(request),
                getattr(request.state, "request_id", None),
                exc_info=exc,
            )
        return error_response(request, exc.status, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Pydantic's raw errors include submitted passwords and document content; omit inputs.
        details = [
            {"field": ".".join(str(x) for x in err["loc"]), "type": err["type"]}
            for err in exc.errors()
        ]
        return error_response(request, 422, "INVALID_REQUEST", "Check the request fields.", details)

    @app.exception_handler(IntegrityError)
    async def integrity_error(request: Request, exc: IntegrityError) -> JSONResponse:
        # No traceback: the constraint detail quotes the conflicting values.
        logger.warning(
            "api.state_conflict %s route=%s request_id=%s",
            database_error(exc),
            route(request),
            getattr(request.state, "request_id", None),
        )
        return error_response(
            request, 409, "STATE_CONFLICT", "The request conflicts with current data."
        )

    @app.exception_handler(SQLAlchemyError)
    async def unavailable_database(request: Request, exc: SQLAlchemyError) -> JSONResponse:
        # The engine hides bound parameters, so the traceback carries no row values.
        logger.error(
            "api.database_unavailable %s route=%s request_id=%s",
            database_error(exc),
            route(request),
            getattr(request.state, "request_id", None),
            exc_info=exc,
        )
        return error_response(request, 503, "DATABASE_UNAVAILABLE", "The service is unavailable.")

    @app.exception_handler(ProviderError)
    async def provider_error(request: Request, exc: ProviderError) -> JSONResponse:
        logger.warning(
            "api.provider_error code=%s retryable=%s route=%s request_id=%s",
            exc.code,
            exc.retryable,
            route(request),
            getattr(request.state, "request_id", None),
            exc_info=exc,
        )
        return error_response(request, 503, exc.code, "The provider is unavailable.")

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        return error_response(
            request, exc.status_code, "HTTP_ERROR", "The request could not complete."
        )

    @app.get("/health/live", tags=["Health"])
    def live(response: Response) -> dict[str, str]:
        if settings.environment == "development" and hasattr(app.state, "database_warmup_seconds"):
            response.headers["Server-Timing"] = (
                f"startup_db;dur={app.state.database_warmup_seconds * 1000:.1f}"
            )
        return {"status": "ok"}

    @app.get("/health/ready", tags=["Health"])
    def ready() -> dict[str, str]:
        with db.transaction(db.auth) as session:
            session.execute(text("SELECT id FROM frontdesk.auth_sessions LIMIT 0"))
        if phase2.database.enabled:
            with phase2.database.transaction() as connection:
                connection.execute("SELECT id FROM assets LIMIT 0")
        return {"status": "ok"}

    errors: dict[int | str, dict[str, Any]] = {
        status: {"model": ErrorResponse}
        for status in (401, 403, 404, 409, 410, 413, 415, 422, 429, 503)
    }
    for router in (
        auth.router,
        tenants.router,
        invites.router,
        bulk_router,
        jd_index_router,
        phase2_review_router,
        ats_router,
        screening.router,
        screening.public_router,
    ):
        app.include_router(router, responses=errors)
    return app
