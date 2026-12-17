"""Exercise the screening file boundary for local CLI submissions."""

import json
from pathlib import Path

import pytest
from pydantic import SecretStr

from voice_agent.cli import read_fixture
from voice_agent.core.config import Settings
from voice_agent.prompts.loader import frozen_prompt, load_prompt, versions

FIXTURE = Path(__file__).parent / "fixtures" / "screening_five_questions.json"


def test_voice_docker_host_requires_local_docker_opt_in() -> None:
    url = "postgresql://frontdesk_voice:fictional@frontdesk-postgres/frontdesk_voice_dev"
    settings = Settings.model_construct(database_url=SecretStr(url))
    with pytest.raises(ValueError, match="dedicated local"):
        settings.secret_database_url()
    assert settings.model_copy(update={"local_docker": True}).secret_database_url() == url


def test_seed_fixture_accepts_windows_utf8_bom(tmp_path: Path) -> None:
    path = tmp_path / "screening.json"
    path.write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8-sig")

    fixture = read_fixture(path)

    assert fixture == read_fixture(FIXTURE)
    assert len(fixture.questions) == 5


def test_fixture_error_reports_field_without_input_value(tmp_path: Path) -> None:
    path = tmp_path / "screening.json"
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    payload["questions"][0]["category"] = "private applicant text"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match=r"questions\.0\.category") as error:
        read_fixture(path)

    assert "private applicant text" not in str(error.value)


def test_prompt_loader_preserves_the_version_of_a_booked_screening() -> None:
    current = versions()
    saved = {"outbound_screening_flows": "0c1642caebb98a94"}

    assert frozen_prompt("outbound_screening_flows", current) == load_prompt(
        "outbound_screening_flows"
    )
    assert frozen_prompt("outbound_screening_flows", saved) != load_prompt(
        "outbound_screening_flows"
    )
    assert "outbound_screening" not in current

    with pytest.raises(ValueError, match="Frozen prompt version unavailable"):
        frozen_prompt("outbound_screening_flows", {"outbound_screening_flows": "removed"})
