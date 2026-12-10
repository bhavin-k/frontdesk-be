"""Load active templates and resolve prompt versions stored on screenings."""

from hashlib import sha256
from importlib.resources import files
from typing import Literal

type PromptName = Literal[
    "voice_guardrails",
    "outbound_screening_flows",
    "frp_acknowledgements",
    "grade_screening",
    "summarize_screening",
    "translate_screening",
]

PROMPT_FILES: dict[PromptName, str] = {
    "voice_guardrails": "voice_guardrails.md",
    "outbound_screening_flows": "live.md",
    "frp_acknowledgements": "frp_acknowledgements.md",
    "grade_screening": "grade_screening.md",
    "summarize_screening": "summarize_screening.md",
    "translate_screening": "translate_screening.md",
}


def _version(content: str) -> str:
    return sha256(content.encode()).hexdigest()[:16]


def load_prompt(name: PromptName) -> str:
    """Read an active Markdown template from the installed package."""
    return files(__package__).joinpath(PROMPT_FILES[name]).read_text(encoding="utf-8")


def versions() -> dict[str, str]:
    """Return the active fingerprints for new screening snapshots."""
    return {name: _version(load_prompt(name)) for name in PROMPT_FILES}


def frozen_prompt(name: PromptName, expected: dict[str, str]) -> str:
    """Resolve a pinned template or fail before using different instructions."""
    content = load_prompt(name)
    fingerprint = expected.get(name)
    if _version(content) == fingerprint:
        return content

    prefix = PROMPT_FILES[name].removesuffix(".md") + ".v"
    for resource in files(__package__).joinpath("history").iterdir():
        if resource.name.startswith(prefix) and resource.name.endswith(".md"):
            prior = resource.read_text(encoding="utf-8")
            if _version(prior) == fingerprint:
                return prior
    raise ValueError(f"Frozen prompt version unavailable for {name}.")


def screening_prompt(name: PromptName, expected: dict[str, str]) -> str:
    """Allow the active template for optional pins absent from older screenings."""
    if name == "voice_guardrails" or name in expected:
        return frozen_prompt(name, expected)
    return load_prompt(name)


def validate_screening_prompts(expected: dict[str, str]) -> None:
    """Confirm that the Flows prompt and its support templates can load before dialing."""
    screening_prompt("voice_guardrails", expected)
    screening_prompt("outbound_screening_flows", expected)
    screening_prompt("summarize_screening", expected)
    screening_prompt("translate_screening", expected)
