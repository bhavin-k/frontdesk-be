"""Describe Sarvam's call voices in the terms an admin chooses by."""

from typing import Literal

from voice_agent.adapters.voices import (
    BULBUL_V3_VOICES,
    OPENAI_VOICES,
    TTS_MODELS,
    VoiceOption,
    built_in_voices,
)
from voice_agent.core.config import TTS_MODEL, ProviderName
from voice_agent.modules.screening.contracts import Contract, Language

type Gender = Literal["female", "male"]
DEFAULT_VOICE = "ishita_enhi_customer"
DEFAULT_VOICE_NAME = "Ishita"
ENGLISH: list[Language] = ["en-IN"]
ENGLISH_HINDI: list[Language] = ["en-IN", "hi-IN"]
# Calls start in English, so Hindi-only personas are left out.
PERSONA_LANGUAGES = {"en": ENGLISH, "enhi": ENGLISH_HINDI}
# Persona styles that suit a screening call; kids, devotional, sports and similar are left out.
STYLES = {
    "customer": "friendly",
    "customer_expressive": "lively",
    "companion": "warm",
    "conversation": "conversational",
    "conversational": "conversational",
    "banking": "formal",
    "banking_expressive": "lively",
    "insurance": "formal",
    "medical": "calm",
    "therapist": "calm",
    "edtech": "clear",
    "recovery": "firm",
    "sales": "lively",
}
# Sarvam publishes the gender of its v3 speakers only. These follow that list where the name
# matches and otherwise the pitch measured on 2027-01-01. dev, deven and kalpit were unclear.
FEMALE = frozenset(
    {
        "amelia",
        "aparna",
        "ishita",
        "neha",
        "payal",
        "ritu",
        "roopa",
        "sanchita",
        "shabana",
        "shalini",
        "simran",
        "sophia",
        "zarina",
    }
)
MALE = frozenset({"rohan", "shubh", "sunny"})
# Sarvam's own labels for its v3 speakers; the other v3 speakers are male.
V3_FEMALE = frozenset(
    {
        "ishita",
        "kavitha",
        "kavya",
        "neha",
        "pooja",
        "priya",
        "ritu",
        "roopa",
        "rupali",
        "shreya",
        "shruti",
        "simran",
        "suhani",
        "tanya",
    }
)
V3_MODEL = "bulbul:v3"
# In display order: the default first, then a mix that includes Sarvam's own English picks.
RECOMMENDED = (
    DEFAULT_VOICE,
    "simran_enhi_customer",
    "shalini_enhi_customer",
    "sanchita_enhi_companion",
    "shubh_enhi_companion",
    "sunny_enhi_customer",
    "shubh_enhi_banking",
    "aparna_en_companion",
    "sanchita_en_insurance",
    "rohan_en_recovery",
)


def is_male(voice: str) -> bool:
    """Tell which Hindi verb forms a call voice needs; an unlabelled voice uses the female ones."""
    # shortcut: only Sarvam IDs name the speaker, store the gender before offering Cartesia.
    if voice in BULBUL_V3_VOICES:
        return voice not in V3_FEMALE
    return voice.split("_")[0] in MALE


def voice_model(provider: ProviderName, voice: str) -> str:
    """Return the model that speaks a voice; Sarvam's v3 and v4 voice IDs never overlap."""
    if provider == "sarvam" and voice in BULBUL_V3_VOICES:
        return V3_MODEL
    return TTS_MODELS[provider][0]


class CatalogueVoice(Contract):
    """A voice with the details shown on its card."""

    id: str
    name: str
    model: str
    gender: Gender | None = None
    style: str | None = None
    languages: list[Language]
    recommended: bool = False


def persona(voice: str) -> CatalogueVoice | None:
    """Read a Sarvam v4 ID such as ishita_enhi_customer, or None when it does not suit calls."""
    name, language, style = voice.split("_", 2)
    if language not in PERSONA_LANGUAGES or style not in STYLES:
        return None
    return CatalogueVoice(
        id=voice,
        name=name.title(),
        model=TTS_MODEL,
        gender="female" if name in FEMALE else "male" if name in MALE else None,
        style=STYLES[style],
        languages=PERSONA_LANGUAGES[language],
        recommended=voice in RECOMMENDED,
    )


def sarvam_voices() -> list[CatalogueVoice]:
    """List the suitable v4 personas, recommended ones first, then the v3 speakers."""
    voices = [voice for name in built_in_voices("sarvam", TTS_MODEL) if (voice := persona(name))]
    v3 = [
        CatalogueVoice(
            id=name,
            name=name.title(),
            model=V3_MODEL,
            gender="female" if name in V3_FEMALE else "male",
            languages=ENGLISH_HINDI,
        )
        for name in BULBUL_V3_VOICES
    ]
    return [
        *sorted(
            voices,
            key=lambda voice: (
                RECOMMENDED.index(voice.id) if voice.recommended else len(RECOMMENDED),
                voice.id,
            ),
        ),
        *v3,
    ]


def openai_voices() -> list[CatalogueVoice]:
    """OpenAI voices speak both languages; it publishes no gender for them."""
    return [
        CatalogueVoice(
            id=name,
            name=name.title(),
            model=TTS_MODELS["openai"][0],
            languages=ENGLISH_HINDI,
        )
        for name in OPENAI_VOICES
    ]


def cartesia_voice(option: VoiceOption) -> CatalogueVoice:
    """Cartesia's Hindi voices also speak the English part of a call."""
    genders: dict[str | None, Gender] = {"feminine": "female", "masculine": "male"}
    return CatalogueVoice(
        id=option.id,
        name=option.name,
        model=TTS_MODELS["cartesia"][0],
        gender=genders.get(option.gender),
        languages=ENGLISH_HINDI if option.language == "hi" else ENGLISH,
    )
