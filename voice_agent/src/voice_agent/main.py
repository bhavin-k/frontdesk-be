"""Assemble the standalone FastAPI service and its queue workers."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial
from time import monotonic
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from langfuse import Langfuse
from psycopg import Error as DatabaseError
from pydantic import SecretStr

from voice_agent.adapters.attempts import Attempts
from voice_agent.adapters.company_voice import CompanyVoice
from voice_agent.adapters.database import Database
from voice_agent.adapters.jobs import DIAL_JOBS, GRADE_JOBS, Jobs
from voice_agent.adapters.openai_text import OpenAIText
from voice_agent.adapters.plivo import Plivo
from voice_agent.adapters.sarvam import Sarvam
from voice_agent.adapters.screenings import Screenings
from voice_agent.adapters.streams import DIAL_STREAM, GRADE_STREAM, ScreeningDispatch
from voice_agent.adapters.voice_settings import VoiceSettings
from voice_agent.api.calls import routes as call_routes
from voice_agent.api.company_voice import routes as company_voice_routes
from voice_agent.api.models import routes as model_routes
from voice_agent.api.plivo import routes as plivo_routes
from voice_agent.core.config import MAX_CALL_SECONDS, ProviderName, Settings
from voice_agent.core.observability import connect, shutdown
from voice_agent.modules.screening.pool import StreamPool
from voice_agent.modules.screening.worker import Worker
from voice_agent.modules.screening_flows.carrier import FlowsCallService

logger = logging.getLogger(__name__)
# One dial task always listens so a booked call never waits for the pool to wake.
DIAL_WORKERS_MIN = 1


def build_worker(
    settings: Settings, client: httpx.AsyncClient, telemetry: Langfuse | None = None
) -> tuple[Database, Worker]:
    """Build the worker and storage shared by the app and the CLI."""
    database = Database(settings.secret_database_url())
    screenings = Screenings(database)
    plivo = (
        Plivo(settings, client, total_call_seconds=MAX_CALL_SECONDS)
        if settings.mode == "live"
        else None
    )
    voice = VoiceSettings(database, settings)
    attempts = Attempts(
        database, ats_enabled=settings.ats_enabled, max_dial_attempts=settings.max_dial_attempts
    )
    # Only the shared Frontdesk database has company voice settings.
    company = CompanyVoice(database, settings, client, voice) if settings.ats_enabled else None
    calls = FlowsCallService(settings, attempts, screenings, plivo, voice, company)
    calls.telemetry = telemetry

    async def grader(provider: ProviderName) -> Sarvam | OpenAIText | None:
        if settings.mode != "live":
            return None
        key = voice.key(await voice.read(), provider)
        if key is None:
            raise ValueError(f"Configure the selected {provider} key before grading live calls.")
        if provider == "openai":
            return OpenAIText(key.get_secret_value(), client)
        return Sarvam(key.get_secret_value(), client)

    return database, Worker(
        Jobs(database, ats_enabled=settings.ats_enabled), calls, screenings, grader, telemetry
    )


def stream_pools(
    settings: Settings, worker: Worker, redis_url: SecretStr
) -> tuple[list[StreamPool], list[ScreeningDispatch]]:
    """Dial and grade get separate pools so a grading backlog never delays a call."""
    url = redis_url.get_secret_value()
    dial = ScreeningDispatch(url, DIAL_STREAM, "dial-monitor")
    grade = ScreeningDispatch(url, GRADE_STREAM, "grade-monitor")
    pools = [
        StreamPool(
            "dial",
            DIAL_WORKERS_MIN,
            settings.max_concurrent_calls,
            settings.worker_idle_seconds,
            partial(worker.stream_consumer, DIAL_JOBS, url, DIAL_STREAM),
            dial.backlog,
        ),
        StreamPool(
            "grade",
            settings.grade_workers_min,
            settings.grade_workers_max,
            settings.worker_idle_seconds,
            partial(worker.stream_consumer, GRADE_JOBS, url, GRADE_STREAM),
            grade.backlog,
        ),
    ]
    return pools, [dial, grade]


def connect_observability(settings: Settings) -> Langfuse | None:
    return connect(
        settings.langfuse_public_key,
        settings.langfuse_secret_key,
        settings.langfuse_base_url,
        settings.langfuse_environment or settings.mode,
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    """Serve health checks, signed carrier callbacks and optional fixture submission."""
    settings = settings or Settings()
    client = httpx.AsyncClient(timeout=10.0, trust_env=False)
    db, worker = build_worker(settings, client)
    tasks: list[asyncio.Task[None]] = []
    monitors: list[ScreeningDispatch] = []

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            if not await db.ready():
                raise RuntimeError("Apply the local frontdesk voice baseline before starting.")
            worker.telemetry = worker.calls.telemetry = connect_observability(settings)
            tasks.append(asyncio.create_task(worker.sweep_calls()))
            if settings.redis_url:
                pools, opened = stream_pools(settings, worker, settings.redis_url)
                monitors.extend(opened)
                tasks.extend(asyncio.create_task(pool.run()) for pool in pools)
            else:
                tasks.extend(
                    asyncio.create_task(worker.run(types)) for types in (DIAL_JOBS, GRADE_JOBS)
                )
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for monitor in monitors:
                await monitor.redis.aclose()
            await client.aclose()
            await asyncio.to_thread(shutdown, worker.telemetry)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(plivo_routes(settings, worker.calls))
    app.include_router(call_routes(settings, worker.calls.attempts))
    app.include_router(model_routes(settings, worker.calls.voice, client))
    app.include_router(
        company_voice_routes(settings, CompanyVoice(db, settings, client, worker.calls.voice))
    )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, error: RequestValidationError) -> JSONResponse:
        # Validation errors can contain the submitted credential as raw input.
        return JSONResponse(
            {"detail": [{k: item[k] for k in ("loc", "type", "msg")} for item in error.errors()]},
            status_code=422,
        )

    @app.middleware("http")
    async def request_log(
        request: Request,
        next_request: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        started, request_id = monotonic(), str(uuid4())
        response = await next_request(request)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        logger.info(
            "voice_http_request",
            extra={
                "request_id": request_id,
                "method": request.method,
                "route": getattr(request.scope.get("route"), "path", "unmatched"),
                "status": response.status_code,
                "duration_ms": round((monotonic() - started) * 1000),
            },
        )
        return response

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok", "pipeline": "pipecat_flows"}

    @app.get("/readyz")
    async def ready() -> JSONResponse:
        try:
            healthy = bool(tasks) and all(not task.done() for task in tasks) and await db.ready()
        except DatabaseError:
            healthy = False
        return JSONResponse(
            {"status": "ready" if healthy else "unavailable", "pipeline": "pipecat_flows"},
            status_code=200 if healthy else 503,
        )

    return app
