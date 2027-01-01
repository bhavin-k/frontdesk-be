"""Prepare one private Docker configuration file per Frontdesk repository."""

import argparse
import base64
import json
import re
import secrets
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import unquote, urlsplit

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
DOCKER_ENV = ROOT / ".env.docker"
ROLES = ("AUTH",)
DATABASE_PASSWORDS = (
    "FRONTDESK_POSTGRES_PASSWORD",
    "FRONTDESK_PHASE2_PASSWORD",
    "FRONTDESK_VOICE_PASSWORD",
    *(f"RECRUITMENT_DB_{role}_PASSWORD" for role in ROLES),
)
BACKEND_OPTIONS = ("RECRUITMENT_LANGFUSE_PUBLIC_KEY", "RECRUITMENT_LANGFUSE_SECRET_KEY")
VOICE_OPTIONS = (
    "VOICE_AGENT_MODE",
    "VOICE_AGENT_PLIVO_AUTH_ID",
    "VOICE_AGENT_PLIVO_AUTH_TOKEN",
    "VOICE_AGENT_PLIVO_FROM_NUMBER",
    "VOICE_AGENT_TEST_NUMBERS",
    "VOICE_AGENT_PUBLIC_ORIGIN",
    "VOICE_AGENT_INTERNAL_TOKEN",
    "VOICE_AGENT_CREDENTIAL_KEY",
    "VOICE_AGENT_OPENAI_API_KEY",
    "VOICE_AGENT_CARTESIA_API_KEY",
)


def existing_ui_settings() -> dict[str, str]:
    state_path = ROOT / ".local" / "phase2-ui" / "environment.json"
    if not state_path.is_file():
        raise SystemExit("The saved Phase 2 UI database settings are unavailable.")
    state = json.loads(state_path.read_text(encoding="utf-8-sig"))
    backend, frontend = state["backend"], state["frontend"]
    owner = urlsplit(backend["RECRUITMENT_MIGRATION_DATABASE_URL"])
    phase2 = urlsplit(backend["RECRUITMENT_PHASE2_DATABASE_URL"])
    return {
        "POSTGRES_DB": owner.path.removeprefix("/"),
        "FRONTDESK_POSTGRES_PORT": str(owner.port),
        "FRONTDESK_POSTGRES_VOLUME": "frontdesk-phase2-ui-test-data",
        "FRONTDESK_POSTGRES_PASSWORD": unquote(owner.password or ""),
        "FRONTDESK_PHASE2_PASSWORD": unquote(phase2.password or ""),
        "FRONTDESK_AUTH_SECRET": frontend["BETTER_AUTH_SECRET"],
        "FRONTDESK_ASSET_DIR": Path(backend["RECRUITMENT_PHASE2_ASSET_DIR"]).as_posix(),
        "APP_BASE_URL": frontend["APP_BASE_URL"],
        **{
            f"RECRUITMENT_DB_{role}_PASSWORD": backend[f"RECRUITMENT_DB_{role}_PASSWORD"]
            for role in ROLES
        },
    }


def read_env(path: Path) -> dict[str, str]:
    return {
        key: value
        for key, value in dotenv_values(path, interpolate=False).items()
        if value is not None
    }


def copy_options(target: dict[str, str], source: dict[str, str], keys: tuple[str, ...]) -> None:
    for key in keys:
        if value := source.get(key):
            target.setdefault(key, value)


def portable_asset_path(value: str) -> str:
    directory = Path(value)
    if directory.is_absolute() and directory.is_relative_to(ROOT):
        return "./" + directory.relative_to(ROOT).as_posix()
    return value


def docker_observability_url(value: str) -> str:
    endpoint = urlsplit(value)
    if endpoint.hostname in {"localhost", "127.0.0.1", "::1"}:
        authority = (
            f"host.docker.internal:{endpoint.port}" if endpoint.port else "host.docker.internal"
        )
        return endpoint._replace(netloc=authority).geturl()
    return value


def write_private_env(path: Path, settings: dict[str, str]) -> None:
    if any("\r" in value or "\n" in value for value in settings.values()):
        raise SystemExit("Docker settings must be single-line values.")
    with NamedTemporaryFile(
        "w", encoding="utf-8", prefix=".env.docker.", dir=path.parent, delete=False
    ) as handle:
        for key, value in settings.items():
            escaped = value.replace("\\", "\\\\").replace("'", "\\'")
            handle.write(f"{key}='{escaped}'\n")
    Path(handle.name).replace(path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reuse-ui", action="store_true", help="Keep the saved Phase 2 UI data.")
    parser.add_argument("--frontend", type=Path, default=ROOT.parent / "frontdesk-fe")
    args = parser.parse_args()
    frontend = args.frontend.resolve()
    if not (frontend / "compose.yml").is_file():
        raise SystemExit("Pass --frontend with the Frontdesk frontend repository path.")

    voice = read_env(ROOT / "voice_agent" / ".env")
    backend = read_env(ROOT / ".env")
    settings = read_env(DOCKER_ENV)
    if args.reuse_ui and not settings:
        settings = existing_ui_settings()

    previous_auth_secret = settings.pop("FRONTDESK_AUTH_SECRET", "")
    for field in list(settings):
        if field.startswith(
            (
                "RECRUITMENT_GMAIL_",
                "RECRUITMENT_MICROSOFT_",
                "RECRUITMENT_IMAP_",
                "RECRUITMENT_CREDENTIAL_",
            )
        ) or field in {
            "RECRUITMENT_PUBLIC_WEBHOOK_URL",
            "RECRUITMENT_SCREENING_TEST_TENANT_ID",
            "RECRUITMENT_SCREENING_AVAILABILITY_FILE",
            "RECRUITMENT_SCREENING_EMAIL_LIMIT_PER_HOUR",
            "RECRUITMENT_MAILBOX_PROVIDER_MODE",
            "RECRUITMENT_ENABLED_MAILBOX_METHODS",
            "RECRUITMENT_DB_API_PASSWORD",
            "RECRUITMENT_DB_WORKER_PASSWORD",
            "RECRUITMENT_DB_DISPATCHER_PASSWORD",
        }:
            del settings[field]
    # A copied template leaves these blank, which Compose treats as unset.
    for field in ("FRONTDESK_AUTH_SIGNING_KEY", "FRONTDESK_PROXY_SECRET"):
        if not settings.get(field):
            settings[field] = secrets.token_urlsafe(32)
    settings.pop("FRONTDESK_POSTGRES_PASSWORD_URL", None)
    settings.setdefault("POSTGRES_DB", "frontdesk_voice_dev")
    settings.setdefault("APP_BASE_URL", "http://127.0.0.1:3100")
    settings["FRONTDESK_ASSET_DIR"] = portable_asset_path(
        settings.get("FRONTDESK_ASSET_DIR", "./.local/phase2-documents")
    )
    settings.setdefault("FRONTDESK_COMPOSIO_MODE", "fake")
    settings.setdefault("VOICE_AGENT_MODE", "fake")
    key = (
        settings.get("RECRUITMENT_SARVAM_API_KEY")
        or backend.get("RECRUITMENT_SARVAM_API_KEY")
        or voice.get("VOICE_AGENT_SARVAM_API_KEY")
    )
    if not key:
        raise SystemExit("Set RECRUITMENT_SARVAM_API_KEY in the backend .env.docker first.")
    settings["RECRUITMENT_SARVAM_API_KEY"] = key
    if not settings.get("FRONTDESK_SCREENING_LINK_SECRET"):
        settings["FRONTDESK_SCREENING_LINK_SECRET"] = previous_auth_secret or secrets.token_urlsafe(
            32
        )

    saved_voice = urlsplit(voice.get("VOICE_AGENT_DATABASE_URL", ""))
    saved_passwords = {
        "FRONTDESK_POSTGRES_PASSWORD": voice.get("VOICE_DEV_PG_PASSWORD", ""),
        "FRONTDESK_VOICE_PASSWORD": unquote(saved_voice.password or ""),
    }
    for field in DATABASE_PASSWORDS:
        password = settings.get(field) or saved_passwords.get(field) or secrets.token_urlsafe(32)
        if not re.fullmatch(r"[A-Za-z0-9._~-]+", password):
            raise SystemExit(f"{field} must be a URL-safe local database password.")
        settings[field] = password

    copy_options(settings, backend, BACKEND_OPTIONS)
    copy_options(settings, voice, VOICE_OPTIONS)
    if not settings.get("VOICE_AGENT_INTERNAL_TOKEN"):
        settings["VOICE_AGENT_INTERNAL_TOKEN"] = secrets.token_urlsafe(32)
    # Encrypts the provider keys companies save; a new value makes the saved ones unreadable.
    if not settings.get("VOICE_AGENT_CREDENTIAL_KEY"):
        settings["VOICE_AGENT_CREDENTIAL_KEY"] = base64.urlsafe_b64encode(
            secrets.token_bytes(32)
        ).decode()
    for field in ("PUBLIC_KEY", "SECRET_KEY"):
        if value := voice.get(f"VOICE_AGENT_LANGFUSE_{field}"):
            settings.setdefault(f"RECRUITMENT_LANGFUSE_{field}", value)
    if langfuse := backend.get("RECRUITMENT_LANGFUSE_BASE_URL") or voice.get(
        "VOICE_AGENT_LANGFUSE_BASE_URL"
    ):
        settings.setdefault("FRONTDESK_LANGFUSE_URL", docker_observability_url(langfuse))

    frontend_path = frontend / ".env.docker"
    frontend_settings = read_env(frontend_path)
    for field in ("BETTER_AUTH_SECRET", "RECRUITMENT_AUTH_DATABASE_URL"):
        frontend_settings.pop(field, None)
    frontend_settings["APP_BASE_URL"] = settings["APP_BASE_URL"]
    frontend_settings["FRONTDESK_PROXY_SECRET"] = settings["FRONTDESK_PROXY_SECRET"]
    copy_options(
        frontend_settings, settings, ("FRONTDESK_DOCKER_NETWORK", "FRONTDESK_PROVIDER_MODE")
    )

    write_private_env(frontend_path, frontend_settings)
    write_private_env(DOCKER_ENV, settings)
    (ROOT / settings["FRONTDESK_ASSET_DIR"]).mkdir(parents=True, exist_ok=True)
    sys.stdout.write("Prepared the backend and frontend .env.docker files.\n")


if __name__ == "__main__":
    main()
