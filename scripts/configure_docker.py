"""Write the ignored local Docker settings without printing credentials."""

import argparse
import json
import re
import secrets
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
DOCKER_ENV = ROOT / ".env.docker"
ROLES = ("API", "AUTH", "WORKER", "DISPATCHER")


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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reuse-ui", action="store_true", help="Keep the saved Phase 2 UI data.")
    args = parser.parse_args()
    if DOCKER_ENV.exists():
        print(".env.docker already exists. Keeping its saved settings.")
        return

    backend_env = dotenv_values(ROOT / ".env")
    voice_env = dotenv_values(ROOT / "voice_agent" / ".env")
    sarvam_key = backend_env.get("RECRUITMENT_SARVAM_API_KEY") or voice_env.get(
        "VOICE_AGENT_SARVAM_API_KEY"
    )
    if not sarvam_key:
        raise SystemExit("Set RECRUITMENT_SARVAM_API_KEY in the backend .env first.")

    if args.reuse_ui:
        settings = existing_ui_settings()
    else:
        settings = {
            "FRONTDESK_POSTGRES_PASSWORD": voice_env.get("VOICE_DEV_PG_PASSWORD")
            or secrets.token_urlsafe(32),
            "FRONTDESK_PHASE2_PASSWORD": secrets.token_urlsafe(32),
            "FRONTDESK_AUTH_SECRET": secrets.token_urlsafe(32),
            **{f"RECRUITMENT_DB_{role}_PASSWORD": secrets.token_urlsafe(32) for role in ROLES},
        }
    settings["FRONTDESK_POSTGRES_PASSWORD_URL"] = quote(
        settings["FRONTDESK_POSTGRES_PASSWORD"], safe=""
    )
    settings["RECRUITMENT_SARVAM_API_KEY"] = sarvam_key

    for key in (
        "FRONTDESK_PHASE2_PASSWORD",
        *(f"RECRUITMENT_DB_{role}_PASSWORD" for role in ROLES),
    ):
        if not re.fullmatch(r"[A-Za-z0-9._~-]+", settings[key]):
            raise SystemExit(f"{key} must be a URL-safe local role password.")
    if any("\r" in value or "\n" in value for value in settings.values()):
        raise SystemExit("Docker settings must be single-line values.")
    with DOCKER_ENV.open("x", encoding="utf-8") as handle:
        for key, value in settings.items():
            escaped = value.replace("\\", "\\\\").replace("'", "\\'")
            handle.write(f"{key}='{escaped}'\n")
    Path(settings.get("FRONTDESK_ASSET_DIR", ROOT / ".local" / "phase2-documents")).mkdir(
        parents=True, exist_ok=True
    )
    print(
        "Created .env.docker for the existing Phase 2 UI database."
        if args.reuse_ui
        else "Created .env.docker for the shared voice database."
    )


if __name__ == "__main__":
    main()
