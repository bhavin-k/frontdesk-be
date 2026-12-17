"""Local control commands for the standalone voice agent."""

import argparse
import asyncio
import json
import logging
import sys
from collections.abc import Sequence
from decimal import Decimal
from os import environ
from pathlib import Path
from uuid import UUID

import httpx
import uvicorn
from loguru import logger as provider_logger
from psycopg import Error as DatabaseError
from pydantic import ValidationError

from voice_agent.adapters.attempts import Attempts
from voice_agent.adapters.database import Database, initialize_database
from voice_agent.adapters.fixtures import seed
from voice_agent.adapters.jobs import DIAL_JOBS, GRADE_JOBS
from voice_agent.adapters.openai_text import OpenAIText
from voice_agent.adapters.sarvam import Sarvam
from voice_agent.adapters.screenings import Screenings
from voice_agent.adapters.voice_settings import VoiceSettings
from voice_agent.adapters.voices import ExternalSpeech
from voice_agent.core.config import (
    MAX_CALL_SECONDS,
    SECONDS_PER_MINUTE,
    SERVICE_ROOT,
    Settings,
    india_phone,
)
from voice_agent.core.observability import shutdown
from voice_agent.main import build_worker, connect_observability, create_app
from voice_agent.modules.screening.acknowledgement import (
    PhraseDraft,
    ProposedPhrases,
    load_bundle,
    publish,
)
from voice_agent.modules.screening.contracts import ScreeningFixture
from voice_agent.modules.screening_flows.console import EventFormatter, FlowsConsoleFormatter
from voice_agent.prompts.loader import load_prompt

BASELINE = SERVICE_ROOT.parent / "database" / "frontdesk" / "001_initial.sql"
FIXTURE = SERVICE_ROOT / "tests" / "fixtures" / "screening.json"
FAKE_NUMBER = "+910000000000"
WS_MAX_MESSAGE_BYTES = 64 * 1024


def json_default(value: object) -> float | str:
    """Preserve numeric scores while serializing IDs and timestamps."""
    return float(value) if isinstance(value, Decimal) else str(value)


def parser() -> argparse.ArgumentParser:
    """Describe the local operations available without a public control API."""
    root = argparse.ArgumentParser(description=__doc__)
    actions = root.add_subparsers(dest="command", required=True)
    actions.add_parser("bootstrap", help="Apply the baseline to the dedicated local database.")
    fixture = actions.add_parser("seed", help="Create a fictional screening and current booking.")
    fixture.add_argument("--destination", help="Explicitly opted-in Indian test number.")
    fixture.add_argument("--fixture", type=Path, default=FIXTURE, help="Screening JSON payload.")
    fixture.add_argument(
        "--duration-minutes",
        type=int,
        choices=range(1, MAX_CALL_SECONDS // SECONDS_PER_MINUTE + 1),
        metavar="1..30",
        help="Override the screening duration in minutes.",
    )
    fixture.add_argument(
        "--consent", action="store_true", help="Confirm consent to the selected test capture."
    )
    fixture.add_argument(
        "--record-audio", action="store_true", help="Save a WAV locally after spoken consent."
    )
    start = actions.add_parser(
        "start-call", help="Queue one outbound attempt for the fixture booking."
    )
    start.add_argument("screening_id", type=UUID)
    start.add_argument("booking_id", type=UUID)
    result = actions.add_parser("show-result", help="Read the transcript, answers, and outcome.")
    result.add_argument("screening_id", type=UUID)
    run = actions.add_parser("run", help="Start the local listener and workers.")
    run.add_argument("--host", choices=("127.0.0.1", "0.0.0.0"), default="127.0.0.1")
    run.add_argument("--port", type=int, default=8080)
    actions.add_parser("run-offline", help="Drain queued fake jobs without opening a listener.")
    actions.add_parser("frp-draft", help="Generate acknowledgement JSON for human review.")
    approve = actions.add_parser("frp-publish", help="Synthesize and activate reviewed phrases.")
    approve.add_argument("approved_json", type=Path)
    return root


def write_result(result: object) -> None:
    """Write local command output as JSON."""
    sys.stdout.write(json.dumps(result, ensure_ascii=True, indent=2, default=json_default) + "\n")


def read_fixture(path: Path) -> ScreeningFixture:
    """Read UTF-8 screening JSON, including files written by Windows PowerShell."""
    try:
        return ScreeningFixture.model_validate_json(path.read_text(encoding="utf-8-sig"))
    except UnicodeDecodeError:
        raise ValueError("Save the screening fixture as UTF-8 JSON.") from None
    except ValidationError as error:
        details = []
        for issue in error.errors(include_input=False, include_context=False, include_url=False)[
            :3
        ]:
            field = ".".join(map(str, issue["loc"])) or "JSON"
            details.append(f"{field} ({issue['type']})")
        raise ValueError(f"Invalid screening fixture: {', '.join(details)}.") from None


async def seed_fixture(settings: Settings, args: argparse.Namespace) -> None:
    """Freeze the fictional scenario and verify any explicit live test destination."""
    live = settings.mode == "live"
    destination = india_phone(args.destination or FAKE_NUMBER, live=live)
    if live and (not args.consent or destination not in settings.allowed_destinations()):
        raise ValueError("Live seeding requires an opted-in allowlisted number and --consent.")
    if args.record_audio and (not live or not args.consent):
        raise ValueError("Local recordings require a live test with --consent.")
    voice = VoiceSettings(Database(settings.secret_database_url()), settings)
    stored = await voice.read()
    models = voice.models(stored)
    if live:
        for provider in set(models.stage_providers().values()):
            if voice.key(stored, provider) is None:
                raise ValueError(f"Configure the selected {provider} API key before seeding.")
    active = settings.acknowledgement_dir / "active"
    version = active.read_text(encoding="utf-8").strip() if active.exists() else None
    bundle = load_bundle(settings.acknowledgement_dir, version)
    if bundle and (
        bundle.voice != models.voice
        or bundle.tts_model != models.tts
        or bundle.pace != models.pace
        or bundle.tts_provider != models.tts_provider
    ):
        version = None
    fixture = read_fixture(args.fixture)
    if args.duration_minutes is not None:
        fixture.duration_seconds = args.duration_minutes * SECONDS_PER_MINUTE
    screening, booking = await seed(
        Database(settings.secret_database_url(owner=True)),
        fixture,
        destination,
        models.voice,
        version,
        accepted=args.consent or not live,
        record_audio=args.record_audio,
        models=models,
    )
    write_result({"screening_id": screening, "booking_id": booking})


async def frp(settings: Settings, args: argparse.Namespace) -> None:
    """Generate a draft or publish an explicitly reviewed audio bundle."""
    voice = VoiceSettings(Database(settings.secret_database_url()), settings)
    stored = await voice.read()
    models = voice.models(stored)
    async with httpx.AsyncClient(timeout=25, trust_env=False) as client:
        if args.command == "frp-draft":
            key = voice.key(stored, models.frp_provider)
            if key is None:
                raise ValueError("Configure the selected FRP API key for acknowledgement drafts.")
            generator = (
                OpenAIText(key.get_secret_value(), client)
                if models.frp_provider == "openai"
                else Sarvam(key.get_secret_value(), client)
            )
            proposed = await generator.generate(
                models.frp,
                load_prompt("frp_acknowledgements"),
                {"tool": "resolve_screening_question", "languages": ["en-IN", "hi-IN"]},
                ProposedPhrases,
                reasoning=models.frp_reasoning,
            )
            write_result(proposed.for_tool("resolve_screening_question").model_dump(mode="json"))
        else:
            draft = PhraseDraft.model_validate_json(args.approved_json.read_bytes())
            key = voice.key(stored, models.tts_provider)
            if key is None:
                raise ValueError("Configure the selected TTS API key to publish acknowledgements.")
            raw_key = key.get_secret_value()
            provider = (
                Sarvam(raw_key, client, models.tts, models.pace)
                if models.tts_provider == "sarvam"
                else ExternalSpeech(client, models.tts_provider, raw_key, models.tts, models.pace)
            )
            version = await publish(
                settings.acknowledgement_dir,
                draft,
                models.voice,
                provider,
                tts_model=models.tts,
                tts_provider=models.tts_provider,
                pace=models.pace,
            )
            write_result({"active_acknowledgement_version": version})


async def execute(args: argparse.Namespace, settings: Settings) -> None:
    """Run one operational command in the selected environment."""
    match args.command:
        case "bootstrap":
            await initialize_database(settings, BASELINE)
            write_result({"status": "ready"})
        case "seed":
            await seed_fixture(settings, args)
        case "start-call":
            attempts = Attempts(Database(settings.secret_database_url()))
            write_result({"attempt_id": await attempts.queue(args.screening_id, args.booking_id)})
        case "show-result":
            screenings = Screenings(Database(settings.secret_database_url()))
            write_result(await screenings.result(args.screening_id))
        case "run":
            server = uvicorn.Server(
                uvicorn.Config(
                    create_app(settings),
                    host=args.host,
                    port=args.port,
                    ws_max_size=WS_MAX_MESSAGE_BYTES,
                    access_log=False,
                )
            )
            await server.serve()
        case "run-offline":
            if settings.mode != "fake":
                raise ValueError("run-offline requires VOICE_AGENT_MODE=fake.")
            telemetry = connect_observability(settings)
            try:
                async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
                    _, worker = build_worker(settings, client, telemetry)
                    while await worker.one(DIAL_JOBS):
                        continue
                    while await worker.one(GRADE_JOBS):
                        continue
            finally:
                await asyncio.to_thread(shutdown, telemetry)
            write_result({"status": "processed_due_fake_jobs"})
        case "frp-draft" | "frp-publish":
            await frp(settings, args)


def main(argv: Sequence[str] | None = None) -> None:
    """Launch the local CLI with the selector loop required by psycopg on Windows."""
    args = parser().parse_args(argv)
    handler = logging.StreamHandler()
    if args.command == "run":
        handler.setFormatter(
            FlowsConsoleFormatter(color=sys.stderr.isatty() and "NO_COLOR" not in environ)
        )
    else:
        handler.setFormatter(EventFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    provider_logger.disable("pipecat")
    try:
        asyncio.run(execute(args, Settings()), loop_factory=asyncio.SelectorEventLoop)
    except (DatabaseError, OSError, httpx.HTTPError) as error:
        raise SystemExit(f"Voice command failed ({type(error).__name__}).") from None
    except ValueError as error:
        if type(error) is ValueError:
            raise SystemExit(str(error)) from None
        raise SystemExit("Invalid voice agent settings or command input.") from None
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
