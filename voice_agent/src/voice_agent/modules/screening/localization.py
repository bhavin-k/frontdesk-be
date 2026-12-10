"""Translate approved screening text for the selected call language."""

import asyncio
import json

from openai import APIError
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.services.llm_service import LLMService

from voice_agent.modules.screening.contracts import Language

TRANSLATION_TIMEOUT_SECONDS = 6.0
MAX_TRANSLATION_TOKENS = 640
MAX_TRANSLATION_CHARACTERS = 1000


async def translate_text(
    model: LLMService, prompt: str, original: str, language: Language
) -> str | None:
    """Return only the localized wording, with a bounded provider request."""
    context = LLMContext(
        messages=[
            {
                "role": "user",
                "content": json.dumps({"language": language, "text": original}, ensure_ascii=False),
            }
        ]
    )
    try:
        async with asyncio.timeout(TRANSLATION_TIMEOUT_SECONDS):
            result = await model.run_inference(
                context, max_tokens=MAX_TRANSLATION_TOKENS, system_instruction=prompt
            )
    except (APIError, TimeoutError):
        return None
    text = result.strip() if result else ""
    return text if 0 < len(text) <= MAX_TRANSLATION_CHARACTERS else None
