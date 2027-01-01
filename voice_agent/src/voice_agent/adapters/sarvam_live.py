"""Read Sarvam's completed tool decisions before dispatching them to Pipecat."""

import asyncio
import json
import logging
from typing import cast
from uuid import uuid4

from openai.types.chat import ChatCompletion, ChatCompletionMessage
from pipecat.frames.frames import FunctionCallFromLLM
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.services.sarvam.llm import SarvamLLMService

logger = logging.getLogger(__name__)
DECISION_TIMEOUT_SECONDS = 3.0
MAX_DECISION_TOKENS = 384


def _decisions(message: ChatCompletionMessage) -> list[tuple[str, str, dict[str, object]]]:
    """Read the tool calls, including those Sarvam writes as JSON text when it is busy."""
    found: list[tuple[str, object, object]] = []
    try:
        for tool in message.tool_calls or []:
            if tool.type == "function":
                found.append((tool.id, tool.function.name, json.loads(tool.function.arguments)))
        if not found and message.content:
            written = json.loads(message.content)
            for item in written if isinstance(written, list) else [written]:
                if isinstance(item, dict):
                    arguments = item.get("parameters", item.get("arguments"))
                    found.append((f"text-{uuid4()}", item.get("name"), arguments))
    except json.JSONDecodeError:
        logger.warning("sarvam_tool_arguments_invalid")
    return [
        (call_id, name, arguments)
        for call_id, name, arguments in found
        if isinstance(name, str) and isinstance(arguments, dict)
    ]


class SarvamScreeningLLMService(SarvamLLMService):
    """Dispatch complete tool calls whenever the service requires an action."""

    async def _process_context(self, context: LLMContext) -> None:
        if context.tool_choice != "required":
            await super()._process_context(context)
            return

        invocation = await self._invocation_params(context)
        if error := self._validate_request(invocation):
            await self.push_error(error)
            return
        params = self.build_chat_completion_params(invocation)
        params["stream"] = False
        params["max_tokens"] = MAX_DECISION_TOKENS
        params.pop("stream_options", None)
        await self.start_ttfb_metrics()
        async with asyncio.timeout(DECISION_TIMEOUT_SECONDS):
            response = cast(ChatCompletion, await self._client.chat.completions.create(**params))
        await self.stop_ttfb_metrics()
        if response.model:
            self.set_full_model_name(response.model)
        if response.usage:
            await self.start_llm_usage_metrics(self._token_usage(response.usage))
        if not response.choices:
            return
        message = response.choices[0].message
        calls = [
            FunctionCallFromLLM(
                context=context, tool_call_id=call_id, function_name=name, arguments=arguments
            )
            for call_id, name, arguments in _decisions(message)
        ]
        if calls:
            await self.stop_ttfat_metrics()
            await self.run_function_calls(calls)
