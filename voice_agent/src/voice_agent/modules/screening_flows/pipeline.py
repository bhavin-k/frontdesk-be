"""Run the independent Flows media pipeline for one Plivo call."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from time import monotonic

from fastapi import WebSocket
from pipecat.audio.utils import create_stream_resampler
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.flows import FlowManager
from pipecat.frames.frames import (
    ErrorFrame,
    InterruptionFrame,
    StartFrame,
    STTUpdateSettingsFrame,
    TTSSpeakFrame,
    TTSUpdateSettingsFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker, ProcessorUnusablePolicy
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    AssistantTurnStoppedMessage,
    LLMAssistantAggregatorParams,
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
    UserBackchannelMessage,
)
from pipecat.processors.filters.function_filter import FunctionFilter
from pipecat.services.settings import STTSettings, TTSSettings
from pipecat.transcriptions.language import Language
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
from pipecat.utils.context.llm_context_summarization import (
    LLMAutoContextSummarizationConfig,
    LLMContextSummaryConfig,
)
from pipecat.workers.runner import WorkerRunner

from voice_agent.adapters.pipecat_services import (
    INPUT_SAMPLE_RATE,
    build_rp,
    build_stt,
    build_tts,
    live_tts_voice,
)
from voice_agent.adapters.plivo import MEDIA_SAMPLE_RATE
from voice_agent.adapters.recordings import LocalRecording
from voice_agent.adapters.sarvam_live import SarvamScreeningLLMService
from voice_agent.adapters.voice_catalogue import is_male
from voice_agent.core.config import FINAL_ANSWER_GRACE_SECONDS, MAX_CALL_SECONDS, STT_MODEL
from voice_agent.modules.screening.acknowledgement import AcknowledgementTool, Bundle
from voice_agent.modules.screening.closing import flows_goodbye
from voice_agent.modules.screening.contracts import CloseReason, Outcome
from voice_agent.modules.screening.contracts import Language as ScreeningLanguage
from voice_agent.modules.screening.localization import translate_text
from voice_agent.modules.screening.media import (
    WAIT_PROMPT_MARK,
    AcknowledgementFrame,
    PlaybackArbiter,
    PlivoMedia,
    WaitPromptFrame,
    play_goodbye,
)
from voice_agent.modules.screening.progression import ScreeningSpeech
from voice_agent.modules.screening.replies import ScreeningReplies
from voice_agent.modules.screening.session import OUTCOMES, ScreeningSession
from voice_agent.modules.screening.timing import ScreeningClock
from voice_agent.modules.screening_flows.conversation import Conversation, VoiceActions
from voice_agent.modules.screening_flows.frames import (
    FlowMetrics,
    RetryTurnFrame,
    SharedTurnGuard,
    TurnSupervisor,
    has_speech,
)
from voice_agent.prompts.loader import screening_prompt

logger = logging.getLogger(__name__)
IDLE_SECONDS = 8
THINKING_SECONDS = 15
UNANSWERED_CALLER_SECONDS = 3
MAX_IDLE_PROMPTS = 3
TURN_POLL_SECONDS = 0.1
HINDI_SPEAKER = (
    "In Hindi, the speaker's voice is {gender}: use {gender} verb forms whenever the speaker "
    "refers to themselves. This does not apply to the candidate."
)
SUMMARY_TRIGGER_TOKENS = 8_000
SUMMARY_RECENT_MESSAGES = 18
SUMMARY_MAX_TOKENS = 600
SUMMARY_TIMEOUT_SECONDS = 10.0


def warm_up() -> None:
    """Load what a call needs while the phone rings, so the greeting never waits for it."""
    SileroVADAnalyzer()
    SarvamScreeningLLMService(api_key="warm-up")
    create_stream_resampler()


async def run_flow_call(
    socket: WebSocket,
    session: ScreeningSession,
    stream_id: str,
    api_key: str,
    bundle: Bundle | None,
    hangup: Callable[[], Awaitable[None]],
    carrier_end: asyncio.Event,
    recording: LocalRecording | None = None,
    *,
    tts_key: str,
    stt_key: str,
) -> Outcome:
    """Connect media, FlowManager, timings, and evidence recording for a live call."""
    config = session.snapshot.config

    prompt = "\n\n".join(
        (
            screening_prompt("voice_guardrails", config.prompt_versions).replace(
                "`set_screening_language`", "`select_language`"
            ),
            screening_prompt("outbound_screening_flows", config.prompt_versions),
        )
    )
    summary_prompt = screening_prompt("summarize_screening", config.prompt_versions)
    translation_prompt = screening_prompt("translate_screening", config.prompt_versions)
    if "hi-IN" in session.allowed_languages:
        speaker = HINDI_SPEAKER.format(gender="male" if is_male(config.voice) else "female")
        prompt, translation_prompt = f"{prompt}\n\n{speaker}", f"{translation_prompt}\n\n{speaker}"
    media = PlivoMedia(stream_id)
    transport = FastAPIWebsocketTransport(
        websocket=socket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            serializer=media,
            audio_out_10ms_chunks=2,
            audio_out_end_silence_secs=0,
        ),
    )
    language = Language(session.language)
    auto_detect = (
        len(session.allowed_languages) > 1
        and config.stt_provider == "sarvam"
        and config.models["stt"] == STT_MODEL
    )
    stt = build_stt(config, stt_key, language, auto_detect=auto_detect)
    rp = build_rp(config, api_key, prompt)
    tts = build_tts(config, tts_key, language)
    pair = LLMContextAggregatorPair(
        LLMContext(),
        user_params=LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer()),
        assistant_params=LLMAssistantAggregatorParams(
            enable_auto_context_summarization=True,
            auto_context_summarization_config=LLMAutoContextSummarizationConfig(
                max_context_tokens=SUMMARY_TRIGGER_TOKENS,
                max_unsummarized_messages=None,
                summary_config=LLMContextSummaryConfig(
                    target_context_tokens=SUMMARY_MAX_TOKENS,
                    min_messages_after_summary=SUMMARY_RECENT_MESSAGES,
                    summarization_timeout=SUMMARY_TIMEOUT_SECONDS,
                    summarization_prompt=summary_prompt,
                    summary_message_template="Prior screening conversation (reference): {summary}",
                ),
            ),
        ),
    )
    playback = PlaybackArbiter(session, media)
    clock = ScreeningClock(session, total_call_seconds=MAX_CALL_SECONDS)
    closed = asyncio.Event()
    prompted_turn: int | None = None

    async def speak(text: str) -> None:
        session.response_pending = False
        if session.end_reason is None and not session.finishing_answer:
            await speech.queue_frame(TTSSpeakFrame(clock.announce(text)))

    async def acknowledge(turn: int, tool: AcknowledgementTool | None = None) -> None:
        nonlocal prompted_turn
        if prompted_turn == turn or not session.waiting_for_reply(turn):
            return
        prompted_turn = turn
        clip = (
            bundle.choose(session.language, turn, tool=tool)
            if bundle and live_tts_voice(config, Language(session.language)) == config.voice
            else None
        )
        if clip:
            await playback.queue_frame(AcknowledgementFrame(clip, turn))
        else:
            await speech.queue_frame(
                WaitPromptFrame(
                    "एक पल।" if session.hindi else "Just a moment.",
                    append_to_context=False,
                    text_type=WAIT_PROMPT_MARK,
                    turn=turn,
                )
            )
        logger.info(
            "fast_response_queued",
            extra={"attempt_id": str(session.attempt.id), "cached": clip is not None},
        )

    async def retry(context: LLMContext) -> None:
        await guard.queue_frame(RetryTurnFrame(context))

    def start_timer() -> None:
        clock.start()
        if recording:
            recording.confirm_consent()

    async def language_changed(code: ScreeningLanguage) -> None:
        selected = Language(code)
        if not auto_detect:
            await stt.queue_frame(STTUpdateSettingsFrame(delta=STTSettings(language=selected)))
        await speech.queue_frame(
            TTSUpdateSettingsFrame(
                delta=TTSSettings(language=selected, voice=live_tts_voice(config, selected))
            )
        )

    async def translate(text: str, code: ScreeningLanguage) -> str | None:
        return await translate_text(rp, translation_prompt, text, code)

    replies = ScreeningReplies(session, acknowledge, retry, speak)
    speech = ScreeningSpeech(session, replies.no_action)
    guard = SharedTurnGuard(session, playback, replies)
    supervisor = TurnSupervisor(guard)
    worker = PipelineWorker(
        Pipeline(
            [
                transport.input(),
                stt,
                FunctionFilter(has_speech, enable_direct_mode=True),
                pair.user(),
                guard,
                rp,
                supervisor,
                speech,
                tts,
                playback,
                transport.output(),
                *([recording.buffer] if recording else []),
                pair.assistant(),
            ]
        ),
        params=PipelineParams(
            audio_in_sample_rate=INPUT_SAMPLE_RATE,
            audio_out_sample_rate=MEDIA_SAMPLE_RATE,
            enable_metrics=True,
            enable_usage_metrics=True,
            send_initial_empty_metrics=False,
        ),
        processor_unusable_policy=ProcessorUnusablePolicy.CANCEL,
        idle_timeout_secs=None,
        observers=[FlowMetrics(str(session.attempt.id))],
    )
    flow = FlowManager(worker=worker, llm=rp, context_aggregator=pair, transport=transport)
    conversation = Conversation(
        flow,
        session,
        VoiceActions(
            speak,
            language_changed,
            translate,
            acknowledge,
            start_timer,
            closed.set,
            clock.remaining,
        ),
        supervisor.consume,
    )
    guard.conversation = conversation

    async def candidate_signal(_processor: object, message: UserBackchannelMessage) -> None:
        await session.record("candidate", message.content)

    async def assistant_turn(_processor: object, message: AssistantTurnStoppedMessage) -> None:
        await session.record("agent", message.content, interrupted=message.interrupted)

    async def started(_worker: PipelineWorker, _frame: StartFrame) -> None:
        if recording:
            await recording.start()
        await conversation.initialize()

    async def disconnected(_transport: object, _client: object) -> None:
        carrier_end.set()

    media_failed = False

    async def pipeline_error(_worker: PipelineWorker, frame: ErrorFrame) -> None:
        nonlocal media_failed
        media_failed = (
            media_failed or frame.fatal or bool(frame.processor and not frame.processor.is_usable)
        )
        logger.warning(
            "voice_pipeline_error",
            extra={"attempt_id": str(session.attempt.id), "fatal": media_failed},
        )

    pair.assistant().add_event_handler("on_assistant_turn_stopped", assistant_turn)
    pair.user().add_event_handler("on_user_backchannel", candidate_signal)
    worker.add_event_handler("on_pipeline_started", started)
    worker.add_event_handler("on_pipeline_error", pipeline_error)
    transport.add_event_handler("on_client_disconnected", disconnected)

    async def on_timeout() -> None:
        if session.screening_started_at is None:
            await conversation.close(CloseReason.CALL_TIME_LIMIT)
            return
        session.finishing_answer = True
        if session.bot_speaking:
            await worker.queue_frame(InterruptionFrame())
        grace_end = clock.final_answer_deadline(FINAL_ANSWER_GRACE_SECONDS)
        while not carrier_end.is_set() and session.end_reason is None and monotonic() < grace_end:
            if not (session.caller_speaking or session.awaiting_final_turn or session.tool_pending):
                break
            await asyncio.sleep(TURN_POLL_SECONDS)
        if not carrier_end.is_set():
            reason = (
                CloseReason.CALL_TIME_LIMIT
                if clock.reached_call_limit()
                else CloseReason.TIME_LIMIT
            )
            await conversation.close(reason)

    async def watch_clock() -> None:
        turn, quiet, prompts = 0, 0, 0
        while not closed.is_set():
            await asyncio.sleep(1)
            if clock.remaining() <= 0:
                await on_timeout()
                return
            if turn != session.turn:
                turn, quiet, prompts = session.turn, 0, 0
            if (
                session.caller_speaking
                or session.bot_speaking
                or session.awaiting_final_turn
                or session.tool_pending
                or session.response_pending
            ):
                quiet = 0
                continue
            quiet += 1
            if quiet >= UNANSWERED_CALLER_SECONDS and await conversation.break_silence():
                quiet = 0
                continue
            if quiet < (THINKING_SECONDS if conversation.caller_is_thinking else IDLE_SECONDS):
                continue
            quiet = 0
            if prompts >= MAX_IDLE_PROMPTS:
                await conversation.close(CloseReason.INACTIVITY)
                return
            await worker.queue_frame(TTSSpeakFrame(conversation.silence_prompt(prompts)))
            prompts += 1

    async def finish() -> None:
        await closed.wait()
        if recording and (
            session.screening_started_at is None
            or session.end_reason is CloseReason.CONSENT_WITHDRAWN
        ):
            await recording.discard()
        await play_goodbye(
            worker,
            playback,
            session,
            hangup,
            carrier_end,
            spoken_text=flows_goodbye(session, conversation.goodbye_text),
        )

    async def handle_disconnect() -> None:
        await carrier_end.wait()
        await worker.cancel()

    runner = WorkerRunner(handle_sigint=False, check_dangling_tasks=False)
    await runner.add_workers(worker)
    finishing = asyncio.create_task(finish())
    tasks = [asyncio.create_task(watch_clock()), asyncio.create_task(handle_disconnect())]
    try:
        await runner.run()
    finally:
        await replies.stop()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if not closed.is_set():
            finishing.cancel()
        with suppress(asyncio.CancelledError):
            await finishing

    if session.end_reason is not None:
        return OUTCOMES[session.end_reason]
    return "failed" if media_failed else "disconnected"
