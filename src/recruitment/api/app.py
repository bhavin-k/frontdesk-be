import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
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

from recruitment.adapters.db.session import Database
from recruitment.adapters.file_storage import PostgresFileStorage
from recruitment.adapters.mail_runtime import MailboxRuntime
from recruitment.adapters.providers import Providers
from recruitment.api import (
    alerts,
    analytics,
    auth,
    careers,
    company_email,
    company_services,
    dashboard,
    intake,
    interviews,
    mail_webhooks,
    opening_routes,
    ranking,
    recruitment,
    screening,
    search,
    tenants,
    workspace,
)
from recruitment.api.dependencies import Container
from recruitment.api.schemas import ErrorResponse
from recruitment.core.config import Settings
from recruitment.core.errors import AppError, ProviderError
from recruitment.core.logging import configure_provider_logging
from recruitment.core.request_metrics import QUERY_WARNING_THRESHOLD, RequestMetrics, current
from recruitment.services.auth import AuthService
from recruitment.services.candidates import CandidateService
from recruitment.services.mail_notifications import MailNotifications
from recruitment.services.mailboxes import MailboxService
from recruitment.services.openings import OpeningService
from recruitment.services.overview import OverviewService
from recruitment.services.recruitment import RecruitmentService
from recruitment.services.screening_dashboard import ScreeningDashboard
from recruitment.services.tenancy import TenancyService


import utils.transport
import utils.session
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


def create_app(settings: Settings | None = None, providers: Providers | None = None) -> FastAPI:
    configure_provider_logging()
    settings = settings or Settings()  # type: ignore[call-arg]
    db = Database(settings)
    providers = providers or Providers.from_settings(settings)
    tenancy = TenancyService(db)
    providers.mailboxes = providers.mailboxes or MailboxRuntime(settings)
    services = Container(
        db,
        AuthService(db, settings),
        tenancy,
        RecruitmentService(tenancy, providers, PostgresFileStorage, settings),
        MailboxService(tenancy, providers.mailboxes),
        CandidateService(tenancy),
        MailNotifications(db, providers.mailboxes),
        OverviewService(tenancy),
        OpeningService(tenancy, providers),
        ScreeningDashboard(tenancy, settings),
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            started = perf_counter()
            await run_in_threadpool(db.warm)
            app.state.database_warmup_seconds = perf_counter() - started
            logging.getLogger("uvicorn.error").info(
                "Restricted database connections prepared in %.3fs",
                app.state.database_warmup_seconds,
            )
            yield
        finally:
            try:
                providers.close()
            finally:
                db.dispose()

    app = FastAPI(
        title="Frontdesk API",
        version="0.1.0",
        lifespan=lifespan,
        description="CV intake from uploads and new email, evidence matching and recruiter review.",
    )
    app.state.container = services
    app.state.performance_diagnostics = settings.environment == "development"
    app.add_middleware(RequestLimit)

    @app.middleware("http")
    async def request_headers(request: Request, call_next: Any) -> Any:
        request.state.request_id = str(uuid4())
        metrics = RequestMetrics()
        marker = current.set(metrics)
        started = perf_counter()
        try:
            response = await call_next(request)
        finally:
            current.reset(marker)
        total = perf_counter() - started
        if metrics.queries > QUERY_WARNING_THRESHOLD:
            logging.getLogger("recruitment.performance").warning(
                "%s %s ran %d queries in %d transactions (%.1f ms DB, %.1f ms total)",
                request.method,
                request.scope.get("route").path  # type: ignore[union-attr]
                if request.scope.get("route")
                else request.url.path,
                metrics.queries,
                metrics.transactions,
                metrics.db_seconds * 1000,
                total * 1000,
            )
        if app.state.performance_diagnostics:
            timing = (
                f'db;dur={metrics.db_seconds * 1000:.1f};desc="{metrics.queries} queries, '
                f'{metrics.transactions} transactions", app;dur={total * 1000:.1f}'
            )
            existing = response.headers.get("Server-Timing")
            response.headers["Server-Timing"] = f"{existing}, {timing}" if existing else timing
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(AppError)
    async def application_error(request: Request, exc: AppError) -> JSONResponse:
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
        return error_response(
            request, 409, "STATE_CONFLICT", "The request conflicts with current data."
        )

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request: Request, exc: SQLAlchemyError) -> JSONResponse:
        # The client gets a generic message; the cause goes to the server log only.
        # Engines use hide_parameters=True, so bound values are not printed.
        logging.getLogger("recruitment.database").error(
            "%s %s failed with %s: %s",
            request.method,
            request.url.path,
            type(exc).__name__,
            str(exc).splitlines()[0] if str(exc) else "",
        )
        return error_response(request, 503, "DATABASE_UNAVAILABLE", "The service is unavailable.")

    @app.exception_handler(ProviderError)
    async def provider_error(request: Request, exc: ProviderError) -> JSONResponse:
        logging.getLogger("recruitment.provider").warning(
            "%s %s failed with provider error %s", request.method, request.url.path, exc.code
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
        for engine in (db.api, db.auth, db.worker, db.dispatcher):
            with db.transaction(engine) as session:
                session.execute(text("SELECT 1"))
        with db.transaction(db.api) as session:
            session.execute(text("SELECT match_result FROM role_assessments LIMIT 0"))
            session.execute(text("SELECT id FROM screening_requests LIMIT 0"))
            session.execute(text("SELECT mailbox_connection_id FROM screening_threads LIMIT 0"))
            session.execute(text("SELECT id FROM mail_attachment_uploads LIMIT 0"))
        return {"status": "ok"}

    errors: dict[int | str, dict[str, Any]] = {
        status: {"model": ErrorResponse}
        for status in (401, 403, 404, 409, 410, 413, 415, 422, 429, 503)
    }
    for router in (
        auth.router,
        dashboard.router,
        tenants.router,
        recruitment.router,
        opening_routes.router,
        intake.router,
        intake.oauth,
        mail_webhooks.router,
        screening.router,
        workspace.router,
        careers.router,
        careers.public,
        company_services.router,
        company_email.router,
        interviews.router,
        analytics.router,
        ranking.router,
        search.router,
        alerts.router,
    ):
        app.include_router(router, responses=errors)
    return app
