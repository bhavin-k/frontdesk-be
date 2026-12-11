"""Assess recorded answers independently of the live call's progress decisions."""

from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol
from uuid import UUID

from httpx import HTTPError
from pydantic import ValidationError

from voice_agent.adapters.screenings import QuestionGrade, Screenings
from voice_agent.core.config import SCREENING_TIMEZONE, ProviderName, ReasoningEffort
from voice_agent.core.observability import annotate, observe, token_usage
from voice_agent.modules.screening.contracts import (
    AnswerStatus,
    ConfirmedAnswer,
    GradeProposal,
    Job,
    ProposedGrades,
    ResolvedQuestion,
    TranscriptTurn,
)
from voice_agent.modules.screening.scoring import PRECISION, calculate_scores
from voice_agent.prompts.loader import frozen_prompt

type Evidence = dict[UUID, list[TranscriptTurn]]


class GradeProvider(Protocol):
    """Provide typed rubric proposals for post-call evaluation."""

    async def propose(
        self, model: str, prompt: str, data: object, *, reasoning: ReasoningEffort | None = None
    ) -> tuple[ProposedGrades, dict[str, object]]: ...


class GradeOutputError(ValueError):
    """A validation failure with a fixed, log-safe diagnostic."""


def answer_evidence(
    answers: list[ConfirmedAnswer], evidence: Evidence
) -> dict[int, list[TranscriptTurn]]:
    """Recover answer fragments around the saved turn, including interrupted transitions."""
    windows: dict[int, list[TranscriptTurn]] = {}
    for answer in answers:
        turns = evidence.get(answer.attempt_id, [])
        if answer.evidence_turns:
            refs = set(answer.evidence_turns)
            windows[answer.question.position] = [
                turn for turn in turns if turn.sequence_no in refs and turn.speaker == "candidate"
            ]
            continue
        anchor = next(
            (i for i, turn in enumerate(turns) if turn.sequence_no == answer.evidence_turn), None
        )
        if anchor is None:
            windows[answer.question.position] = []
            continue
        other_anchors = {
            other.evidence_turn
            for other in answers
            if other.attempt_id == answer.attempt_id and other is not answer
        }
        start = anchor
        question_text = answer.question.prompt_text.casefold()
        for i in range(anchor - 1, -1, -1):
            prior = turns[i]
            if prior.sequence_no in other_anchors:
                break
            if prior.speaker == "agent" and question_text in prior.turn_text.casefold():
                start = i + 1
        while start > 0:
            prior = turns[start - 1]
            if prior.speaker == "agent" or prior.sequence_no in other_anchors:
                break
            start -= 1
        stop = anchor + 1
        while stop < len(turns):
            following = turns[stop]
            if following.sequence_no in other_anchors or (
                following.speaker == "agent" and not following.interrupted
            ):
                break
            stop += 1
        windows[answer.question.position] = [
            turn for turn in turns[start:stop] if turn.speaker == "candidate"
        ]
    return windows


def unscored_answer(
    answer: ConfirmedAnswer,
    turns: list[TranscriptTurn],
    reason: str,
    *,
    status: AnswerStatus | None = None,
) -> QuestionGrade:
    """Keep verified evidence available when a transcript answer needs manual review."""
    if status is None and answer.value is not None:
        raise GradeOutputError(reason)
    return QuestionGrade(
        answer.question.position,
        answer.question.category,
        None,
        reason,
        [{"attempt_id": str(answer.attempt_id), "sequence_no": turn.sequence_no} for turn in turns],
        [],
        source_attempt_id=answer.attempt_id,
        status=status or "needs_review",
        answered_at=turns[-1].spoken_at if turns else None,
    )


def validate_grades(
    answers: list[ConfirmedAnswer],
    evidence: Evidence,
    proposed: ProposedGrades,
) -> list[QuestionGrade]:
    """Validate the final status, cited candidate turns and per-criterion awards."""
    by_position = {grade.position: grade for grade in proposed.grades}
    position_counts = Counter(proposal.position for proposal in proposed.grades)
    windows = answer_evidence(answers, evidence)
    result = []
    for answer in answers:
        question = answer.question
        proposal = by_position.get(question.position)
        candidates = windows[question.position]
        cited = set(proposal.evidence_turns) if proposal is not None else set()
        selected = [turn for turn in candidates if turn.sequence_no in cited]
        if proposal is None or position_counts[question.position] != 1:
            result.append(
                unscored_answer(
                    answer, candidates, "Grader did not return one result for this question."
                )
            )
            continue
        if not cited or len(cited) != len(selected):
            result.append(
                unscored_answer(answer, candidates, "Grader cited a missing or non-candidate turn.")
            )
            continue
        if proposal.status != "answered":
            if proposal.awards or proposal.answer_value is not None or proposal.answer_date:
                result.append(
                    unscored_answer(answer, selected, "Grader scored an unscored answer status.")
                )
            else:
                result.append(
                    unscored_answer(answer, selected, proposal.reason, status=proposal.status)
                )
            continue
        value = proposal.answer_value if answer.value is None else answer.value
        if answer.value is None:
            value_is_valid = (
                isinstance(value, str) and bool(value.strip()) and len(value) <= 4000
                if question.answer_type == "text"
                else type(value) is int
                if question.answer_type == "integer"
                else type(value) is bool
            )
            if not value_is_valid:
                result.append(
                    unscored_answer(
                        answer,
                        selected,
                        f"No valid {question.answer_type} answer could be extracted.",
                    )
                )
                continue
        totals = [item.points for item in question.rubric]
        if len(proposal.awards) != len(totals) or any(
            points < 0 or points > limit
            for points, limit in zip(proposal.awards, totals, strict=True)
        ):
            result.append(
                unscored_answer(answer, selected, "Grader returned out-of-range rubric points.")
            )
            continue
        score = (Decimal(sum(proposal.awards)) * 100 / sum(totals)).quantize(
            PRECISION,
            rounding=ROUND_HALF_UP,
        )
        result.append(
            QuestionGrade(
                question.position,
                question.category,
                score,
                proposal.reason,
                [
                    {"attempt_id": str(answer.attempt_id), "sequence_no": turn.sequence_no}
                    for turn in selected
                ],
                [
                    {"criterion": item.description, "points": points, "maximum": item.points}
                    for item, points in zip(question.rubric, proposal.awards, strict=True)
                ],
                answer_value=value,
                source_attempt_id=answer.attempt_id,
                answer_date=proposal.answer_date if question.answer_type == "text" else None,
                answered_at=selected[-1].spoken_at,
            )
        )
    return result


def classify_progress(
    progress: list[ResolvedQuestion], evidence: Evidence
) -> tuple[list[ConfirmedAnswer], list[QuestionGrade]]:
    """Pass all recorded candidate evidence to the grader regardless of live status."""
    answered: list[ConfirmedAnswer] = []
    unscored: list[QuestionGrade] = []
    for item in progress:
        candidate_turns = {
            turn.sequence_no
            for turn in evidence.get(item.attempt_id, [])
            if turn.speaker == "candidate"
        }
        turns = sorted(candidate_turns.intersection(item.evidence_turns))
        if turns:
            answered.append(
                ConfirmedAnswer(
                    question=item.question,
                    value=None,
                    attempt_id=item.attempt_id,
                    evidence_turn=turns[-1],
                    evidence_turns=turns,
                )
            )
        else:
            unscored.append(
                QuestionGrade(
                    item.position,
                    item.question.category,
                    None,
                    "No recorded candidate answer for this question.",
                    [],
                    [],
                    source_attempt_id=item.attempt_id,
                    status="needs_review" if item.evidence_turns else "no_answer",
                )
            )
    return answered, unscored


def grading_input(
    answers: list[ConfirmedAnswer],
    turns: Evidence,
    windows: dict[int, list[TranscriptTurn]],
    joining_policy: str | None,
    call_times_ist: dict[UUID, str],
) -> dict[str, object]:
    """Send each rubric, its call clock, and the evidence allowed for that answer."""
    evidence_rows = []
    for answer in answers:
        candidates = windows[answer.question.position]
        allowed = [turn.sequence_no for turn in candidates]
        context = [
            turn.model_dump(mode="json", include={"sequence_no", "turn_text"})
            for turn in turns.get(answer.attempt_id, [])
            if allowed
            and allowed[0] - 1 <= turn.sequence_no <= allowed[-1]
            and turn.speaker == "agent"
        ]
        evidence_rows.append(
            {
                "question": answer.question.model_dump(
                    mode="json", include={"position", "prompt_text", "answer_type", "rubric"}
                ),
                **({"value": answer.value} if answer.value is not None else {}),
                "extract_answer": answer.value is None,
                "call_time_ist": call_times_ist.get(answer.attempt_id),
                "allowed_evidence_turns": allowed,
                "agent_context": context,
                "candidate_evidence": [
                    turn.model_dump(mode="json", include={"sequence_no", "turn_text"})
                    for turn in candidates
                ],
            }
        )
    return {"joining_policy": joining_policy, "answers": evidence_rows}


def local_call_times(
    answers: list[ConfirmedAnswer], turns: Evidence, times: dict[UUID, datetime]
) -> dict[UUID, str]:
    """Resolve the same IST reference used by the live model for each answered attempt."""
    local = {}
    for attempt_id in {answer.attempt_id for answer in answers}:
        started = times.get(attempt_id)
        if started is None and turns.get(attempt_id):
            started = turns[attempt_id][0].spoken_at
        if started is not None:
            local[attempt_id] = started.astimezone(SCREENING_TIMEZONE).isoformat(timespec="seconds")
    return local


async def propose_grades(
    provider: GradeProvider,
    model: str,
    prompt: str,
    data: object,
    *,
    provider_name: ProviderName,
    reasoning: ReasoningEffort | None,
    retry: bool = False,
) -> tuple[ProposedGrades, dict[str, object]]:
    with observe(
        "voice.post_call_grader",
        model=model,
        input_fields={"provider": provider_name, "reasoning_effort": reasoning, "retry": retry},
        provider=provider_name,
        reasoning_effort=reasoning,
        retry=retry,
    ) as observation:
        result, trace = await provider.propose(model, prompt, data, reasoning=reasoning)
        annotate(
            observation,
            usage=token_usage(trace.get("usage")),
            output={
                "proposals": [
                    {
                        "question_position": item.position,
                        "status": item.status,
                        "awards": item.awards,
                        "evidence_turns": item.evidence_turns,
                    }
                    for item in result.grades
                ],
            },
            estimated_inr=trace.get("estimated_inr"),
            provider_latency_ms=trace.get("latency_ms"),
            returned_grades=len(result.grades),
        )
        return result, trace


async def grade(
    store: Screenings,
    job: Job,
    screening_id: UUID,
    select_provider: Callable[[ProviderName], Awaitable[GradeProvider | None]],
) -> None:
    """Grade after finalization with the pinned model and prompt version."""
    snapshot = await store.snapshot(job.tenant_id, screening_id)
    config = snapshot.config
    provider = await select_provider(config.grader_provider)
    prompt = frozen_prompt("grade_screening", config.prompt_versions)
    answers, turns, progress, times = await store.evidence(job.tenant_id, screening_id)
    pending, unscored = classify_progress(progress, turns)
    answers += pending
    call_times_ist = local_call_times(answers, turns, times)
    model = config.models["grader"] if provider else "fixture-grader"
    proposals = ProposedGrades(grades=[])
    trace = None
    if answers and provider:
        windows = answer_evidence(answers, turns)
        proposals, trace = await propose_grades(
            provider,
            model,
            prompt,
            grading_input(answers, turns, windows, config.joining_policy, call_times_ist),
            provider_name=config.grader_provider,
            reasoning=config.grader_reasoning,
        )
        returned = {proposal.position for proposal in proposals.grades}
        missing = [answer for answer in answers if answer.question.position not in returned]
        if missing:
            positions = {answer.question.position for answer in missing}
            try:
                extra, retry_trace = await propose_grades(
                    provider,
                    model,
                    prompt,
                    grading_input(missing, turns, windows, config.joining_policy, call_times_ist),
                    provider_name=config.grader_provider,
                    reasoning=config.grader_reasoning,
                    retry=True,
                )
                proposals.grades.extend(
                    proposal for proposal in extra.grades if proposal.position in positions
                )
            except (HTTPError, ValidationError) as exc:
                retry_trace = {"error_type": type(exc).__name__}
            trace["missing_questions_retry"] = {"positions": sorted(positions), **retry_trace}
    elif answers:
        proposals = ProposedGrades(
            grades=[
                GradeProposal(
                    position=answer.question.position,
                    status="answered",
                    awards=[r.points for r in answer.question.rubric],
                    reason="Scripted fixture evidence.",
                    evidence_turns=[answer.evidence_turn] if answer.evidence_turn else [],
                    answer_date=None,
                    answer_value=(
                        True
                        if answer.question.answer_type == "yes_no"
                        else 2
                        if answer.question.answer_type == "integer"
                        else "I added an index and measured p95 before and after the change."
                    ),
                )
                for answer in answers
            ]
        )
    grades = validate_grades(answers, turns, proposals) + unscored
    if grades:
        trace = {
            **(trace or {}),
            "question_results": {
                str(item.position): {
                    "status": item.status,
                    "answer_date": item.answer_date.isoformat() if item.answer_date else None,
                    "call_time_ist": call_times_ist.get(item.source_attempt_id),
                }
                for item in grades
            },
        }
    points = {item.position: item.score for item in grades}
    scores = calculate_scores(
        (question.category, points.get(question.position)) for question in snapshot.questions
    )
    await store.publish_grades(
        job,
        screening_id,
        grades,
        (scores.overall, scores.technical, scores.general),
        model,
        config.prompt_versions["grade_screening"],
        trace,
    )
