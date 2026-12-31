"""LLM role-player that writes emails in character for a persona card."""

from dataclasses import dataclass, field

from pydantic import Field

from recruitment.common.services.sarvam import SarvamDocuments, data_part
from recruitment.modules.document_processing.schemas.documents import Contract


@dataclass(frozen=True)
class Persona:
    name: str
    email: str
    phone: str
    city: str
    title: str
    employer: str
    start: str
    end: str
    skills: list[str] = field(default_factory=list)
    goal: str = "Apply for the open backend role."
    behaviour: str = "Polite and brief."


class PersonaEmail(Contract):
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=4000)


INSTRUCTION = (
    "You role-play the person described in the card and write one realistic email to a "
    "company's recruiting inbox. Follow the goal and behaviour exactly, stay in character, "
    "never mention that you are an AI, and do not invent attachments beyond those listed."
)


def write_email(sarvam: SarvamDocuments, persona: Persona, attachments: list[str]) -> PersonaEmail:
    card = {
        "name": persona.name,
        "title": persona.title,
        "employer": persona.employer,
        "city": persona.city,
        "goal": persona.goal,
        "behaviour": persona.behaviour,
        "attachments": attachments,
    }
    return sarvam.generate(PersonaEmail, INSTRUCTION, [data_part(card)], max_tokens=2000)
