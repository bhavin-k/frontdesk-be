"""LLM role-player that answers the screening agent in character for a persona card."""

from dataclasses import dataclass

from pydantic import BaseModel, Field

from voice_agent.adapters.sarvam import Sarvam
from voice_agent.core.config import GRADING_MODEL


@dataclass(frozen=True)
class Persona:
    name: str
    background: str
    goal: str
    behaviour: str = "Polite, natural and brief, as on a real phone call."


class SpokenReply(BaseModel):
    reply: str = Field(min_length=1, max_length=600)


INSTRUCTION = (
    "You role-play the person described in the card on a phone call from a recruiting "
    "company's AI interviewer. Read the call so far and say only your next line, in one to "
    "three short spoken sentences. Follow the goal and behaviour exactly, stay in character, "
    "never mention that you are an AI and never narrate actions."
)


async def speak(sarvam: Sarvam, persona: Persona, call: list[tuple[str, str]]) -> str:
    card = {
        "name": persona.name,
        "background": persona.background,
        "goal": persona.goal,
        "behaviour": persona.behaviour,
        "call_so_far": [{"speaker": speaker, "text": text} for speaker, text in call],
    }
    return (await sarvam.generate(GRADING_MODEL, INSTRUCTION, card, SpokenReply)).reply
