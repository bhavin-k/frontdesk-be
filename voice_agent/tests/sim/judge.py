"""Strict LLM judge for call outcomes a plain assertion cannot decide."""

from pydantic import BaseModel, Field

from voice_agent.adapters.sarvam import Sarvam

# The same fast reasoning model the backend simulation judge uses.
JUDGE_MODEL = "glm5.3-flash"


class Check(BaseModel):
    number: int
    quote: str = Field(max_length=400)
    met: bool


class Verdict(BaseModel):
    checks: list[Check]

    def unmet(self, rubric: list[str]) -> list[str]:
        """Rubric items the judge did not clearly confirm, including any it skipped."""
        confirmed = {check.number for check in self.checks if check.met}
        return [item for number, item in enumerate(rubric, 1) if number not in confirmed]


INSTRUCTION = (
    "You check a test transcript. For each numbered statement in `statements`, quote the exact "
    "evidence lines that decide it, then set `met` to true only if that quote shows the "
    "statement is true."
)


async def judge(sarvam: Sarvam, rubric: list[str], evidence: dict[str, object]) -> list[str]:
    """Return the rubric items the evidence does not meet; an empty list is a pass."""
    verdict = await sarvam.generate(
        JUDGE_MODEL,
        INSTRUCTION,
        {"statements": dict(enumerate(rubric, 1)), "evidence": evidence},
        Verdict,
        reasoning="low",
    )
    return verdict.unmet(rubric)
