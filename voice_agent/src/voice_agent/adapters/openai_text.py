"""Run structured FRP drafts and post-call grading with OpenAI Responses."""

from json import dumps
from time import monotonic
from typing import TypeVar

import httpx
from pydantic import BaseModel, Field

from voice_agent.core.config import ReasoningEffort
from voice_agent.modules.screening.contracts import ProposedGrades

T = TypeVar("T", bound=BaseModel)


class ResponseText(BaseModel):
    type: str
    text: str | None = None


class ResponseItem(BaseModel):
    type: str
    content: list[ResponseText] = Field(default_factory=list)


class StructuredOutput(BaseModel):
    id: str | None = None
    output: list[ResponseItem]
    usage: dict[str, object] | None = None


class OpenAIText:
    """Keep output typed and collect the provider's request usage."""

    def __init__(self, key: str, client: httpx.AsyncClient) -> None:
        self.client = client
        self.headers = {"Authorization": f"Bearer {key}"}

    async def _generate(
        self,
        model: str,
        prompt: str,
        data: object,
        result: type[T],
        *,
        careful: bool,
        reasoning: ReasoningEffort | None,
    ) -> tuple[T, dict[str, object]]:
        started = monotonic()
        response = await self.client.post(
            "https://api.openai.com/v1/responses",
            headers=self.headers,
            timeout=55.0 if careful else 25.0,
            json={
                "model": model,
                "store": False,
                "instructions": prompt,
                "input": dumps(data, ensure_ascii=False),
                **({"reasoning": {"effort": reasoning}} if reasoning is not None else {}),
                "max_output_tokens": 8192 if careful else 2048,
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": result.__name__,
                        "schema": result.model_json_schema(),
                        "strict": True,
                    }
                },
            },
        )
        response.raise_for_status()
        body = StructuredOutput.model_validate_json(response.content)
        output = "".join(
            block.text or ""
            for item in body.output
            if item.type == "message"
            for block in item.content
            if block.type == "output_text"
        )
        trace: dict[str, object] = {
            "provider": "openai",
            "model": model,
            "reasoning_effort": reasoning,
            "provider_request_id": body.id,
            "latency_ms": round((monotonic() - started) * 1000),
            "usage": body.usage,
        }
        return result.model_validate_json(output), trace

    async def generate(
        self,
        model: str,
        prompt: str,
        data: object,
        result: type[T],
        *,
        reasoning: ReasoningEffort | None = None,
    ) -> T:
        """Generate the short reviewed phrase draft."""
        output, _ = await self._generate(
            model, prompt, data, result, careful=False, reasoning=reasoning
        )
        return output

    async def propose(
        self, model: str, prompt: str, data: object, *, reasoning: ReasoningEffort | None = None
    ) -> tuple[ProposedGrades, dict[str, object]]:
        """Grade finalized answers with a larger output and reasoning budget."""
        return await self._generate(
            model, prompt, data, ProposedGrades, careful=True, reasoning=reasoning
        )
