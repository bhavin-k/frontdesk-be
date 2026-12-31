"""Strict LLM judge for outcomes a plain assertion cannot decide."""

from pydantic import Field

from recruitment.common.services.sarvam import SarvamDocuments, data_part
from recruitment.modules.document_processing.schemas.documents import Contract


class Verdict(Contract):
    passed: bool
    reason: str = Field(min_length=1, max_length=500)


INSTRUCTION = (
    "You are a strict test judge. Decide whether the evidence satisfies every rubric item. "
    "Pass only when each item is clearly met by the evidence; otherwise fail and name the "
    "first unmet item."
)


def judge(sarvam: SarvamDocuments, rubric: list[str], evidence: dict[str, object]) -> Verdict:
    return sarvam.generate(
        Verdict, INSTRUCTION, [data_part({"rubric": rubric, "evidence": evidence})], max_tokens=1000
    )
