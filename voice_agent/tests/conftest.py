"""Point integration tests at the disposable database from scripts/test_database.py."""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlsplit

import psycopg
import pytest
from psycopg import sql

REPOSITORY = Path(__file__).resolve().parents[2]
TEST_DATABASE_STATE = REPOSITORY / ".local" / "test-database.json"
VOICE_TEST_DATABASE = "frontdesk_voice_test"


@dataclass(frozen=True)
class SharedDatabase:
    """Owner and restricted voice logins for the fully migrated shared schema."""

    owner: str = field(repr=False)
    runtime: str = field(repr=False)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Keep plain pytest offline; live and database runs are opt-in."""
    live = os.environ.get("FRONTDESK_LIVE_LLM") == "1"
    database = TEST_DATABASE_STATE.exists()
    for item in items:
        if "live_llm" in item.keywords and not live:
            item.add_marker(pytest.mark.skip(reason="Set FRONTDESK_LIVE_LLM=1 to run."))
        elif "integration" in item.keywords and not database:
            item.add_marker(
                pytest.mark.skip(reason="Run `uv run python scripts/test_database.py start`.")
            )


def load_test_environment() -> dict[str, str]:
    environment: dict[str, str] = json.loads(TEST_DATABASE_STATE.read_text("utf-8"))["environment"]
    return environment


@pytest.fixture(scope="session")
def shared_database() -> SharedDatabase:
    """The shared Frontdesk schema, including HR alerts, as used by ATS dialing."""
    environment = load_test_environment()
    owner = environment["FRONTDESK_PHASE2_TEST_OWNER"]
    parsed = urlsplit(owner)
    password = quote(environment["FRONTDESK_VOICE_PASSWORD"], safe="")
    runtime = parsed._replace(
        netloc=f"frontdesk_voice:{password}@{parsed.hostname}:{parsed.port}"
    ).geturl()
    return SharedDatabase(owner, runtime)


@pytest.fixture
def voice_test_database(shared_database: SharedDatabase, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give each test an empty standalone voice database next to the shared one."""
    with psycopg.connect(shared_database.owner, autocommit=True) as connection:
        name = sql.Identifier(VOICE_TEST_DATABASE)
        connection.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(name))
        connection.execute(sql.SQL("CREATE DATABASE {}").format(name))
    for key, dsn in (
        ("VOICE_AGENT_MIGRATION_DATABASE_URL", shared_database.owner),
        ("VOICE_AGENT_DATABASE_URL", shared_database.runtime),
    ):
        monkeypatch.setenv(key, urlsplit(dsn)._replace(path=f"/{VOICE_TEST_DATABASE}").geturl())
