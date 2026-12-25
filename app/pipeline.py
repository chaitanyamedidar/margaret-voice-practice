"""The fixed per-turn workflow.

student line -> keyword backstop -> classifier -> [distress? step out and pause]
             -> code updates trust -> Margaret replies -> log lines
"""
from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import AsyncIterator

from app.llm import LLMError, MargaretSpeaker, StudentClassifier
from app.prompts import (HOLDING_LINE, STEP_OUT_MESSAGE, STEP_OUT_MESSAGE_UNCHECKED,
                         STEP_OUT_MESSAGE_URGENT)
from app.safety import keyword_hit, reported_speech, step_out_reason
from app import config
from app.schemas import (CallRecord, SessionState, StepOut, StepOutReason, StudentLabels, Turn,
                         TurnLabels, TurnSnapshot)
from app.telemetry import log_step
from app.trust import NEUTRAL, agreement_open, apply_delta, trust_delta

# The reply is spoken aloud, so stage directions like *sighs* or (pauses) are removed in code
# even though the prompt already forbids them.
_STAGE_DIRECTION = re.compile(r"\*[^*]*\*|\([^)]*\)|\[[^\]]*\]")


_LOCKS: dict[str, asyncio.Lock] = {}


def session_lock(session_id: str) -> asyncio.Lock:
    return _LOCKS.setdefault(session_id, asyncio.Lock())


def clean_reply(text: str) -> str:
    text = _STAGE_DIRECTION.sub("", text)
    return re.sub(r"\s+", " ", text).strip().strip('"').strip()


async def classify_line(
    state: SessionState, classifier: StudentClassifier
) -> tuple[StudentLabels, bool, CallRecord]:
    """Label the student's latest line. Never raises.

    If the call fails (after the SDK's one retry) the failure is recorded and
    the caller pauses the practice. The keyword backstop has already run by then, so explicit
    self-harm words get the urgent message even when no model is reachable.
    """
    started = time.perf_counter()
    try:
        labels, ok = await classifier.classify(state), True
        record = classifier.last_call or CallRecord(step="classifier", model="unknown")
    except Exception as error:  # noqa: BLE001 - see below
        # Any failure, typed or not (an unreadable 200 body, a bug in the wrapper), means the
        # line was not checked, and an unchecked line pauses the practice. It must never become
        # a 500 that leaves the student with no support message (contract section 7, R3-3).
        # Cancellation is a BaseException and still passes through.
        labels, ok = NEUTRAL, False
        record = classifier.last_call or CallRecord(step="classifier", model="unknown")
        record.outcome = "unavailable"
        record.error_type = (error.kind if isinstance(error, LLMError)
                             else f"unexpected_{type(error).__name__}")
        record.latency_ms = record.latency_ms or int((time.perf_counter() - started) * 1000)
    return labels, ok, record


async def classify_within(
    state: SessionState, classifier: StudentClassifier, wait_s: float
) -> tuple[StudentLabels, bool, CallRecord] | None:
    """`classify_line` with a cap on the wait. None means the cap was reached.

    The call runs as its own task. On the cap it is cancelled and nobody waits for it or reads
    its result, so even a call that ignores the cancellation cannot change the session: the only
    writes to session state and usage are made by the caller, from what this function returns.
    """
    task = asyncio.create_task(classify_line(state, classifier))
    try:
        done, _ = await asyncio.wait({task}, timeout=wait_s)
    finally:
        if not task.done():  # the cap, or this turn itself was cancelled (the student left)
            task.cancel()
            task.add_done_callback(_forget)
    return task.result() if done else None


def _forget(task: asyncio.Task) -> None:
    """Collect an abandoned call's ending so it is neither used nor reported as unhandled."""
    if not task.cancelled():
        task.exception()


def _capped_record(classifier: StudentClassifier, started: float) -> CallRecord:
    """A usage record for a classifier call that was abandoned at the cap. It is a copy, so the
    abandoned call still holds its own record and cannot write into the session's usage. Tokens
    and cost are unknown for a call that never answered, and are recorded as 0."""
    model = classifier.last_call.model if classifier.last_call else "unknown"
    return CallRecord(step="classifier", model=model, latency_ms=_ms_since(started),
                      outcome="wait_capped", error_type="wait_cap")


def update_trust(state: SessionState, labels: StudentLabels, ok: bool) -> TurnLabels:
    delta = trust_delta(labels)
    gate_open = agreement_open([entry.labels for entry in state.labels] + [labels])
    result = TurnLabels(
        turn=state.turns[-1].n, labels=labels, classifier_ok=ok, agreement_open=gate_open,
        trust_before=state.trust, trust_delta=delta,
        trust_after=apply_delta(state.trust, delta, gate_open),
    )
    state.trust = result.trust_after
    state.labels.append(result)
    return result


def step_out(state: SessionState, student_turn: Turn, reason: StepOutReason,
             request_id: str) -> str:
    """Leave the role-play: mark the student's line as outside the scene, add the fixed support
    message, and pause. Margaret is not called and trust does not move."""
    student_turn.in_scene = False
    message = {"keyword": STEP_OUT_MESSAGE_URGENT,
               "classifier_unavailable": STEP_OUT_MESSAGE_UNCHECKED}.get(reason, STEP_OUT_MESSAGE)
    state.add_turn("support", message, in_scene=False)
    state.step_outs.append(StepOut(turn=student_turn.n, reason=reason))
    state.status = "paused_for_support"
    state.snapshot = None  # a pause stays on the record: it cannot be retracted
    log_step(state.session_id, request_id, CallRecord(step="step_out", model="none"),
             turn=student_turn.n, reason=reason, status=state.status)
    return message


async def stream_turn(
    state: SessionState, student_text: str, speaker: MargaretSpeaker,
    classifier: StudentClassifier, request_id: str | None = None,
) -> AsyncIterator[str]:
    """Run one turn, yielding the reply in chunks. Updates `state` and writes the log.

    The reply is Margaret's, unless the student seems distressed: then it is the fixed support
    message and the session is paused. If the Margaret call fails, she says a short holding
    line instead of going silent.
    """
    student_text = student_text.strip()
    if not student_text:
        raise ValueError("the student line is empty")
    # One turn at a time per session. A second request that arrives while the first is still
    # running (a double send) waits here, then sees the state the first one left behind.
    async with session_lock(state.session_id):
        async for chunk in turn_in_lock(state, student_text, speaker, classifier,
                                 request_id or uuid.uuid4().hex[:12]):
            yield chunk


class TurnLimitReached(Exception):
    """A line that arrived after the turn limit was checked and is not distress. Nothing about
    the session changed, apart from the cost of the check."""


async def turn_in_lock(
    state: SessionState, student_text: str, speaker: MargaretSpeaker,
    classifier: StudentClassifier, request_id: str, past_limit: bool = False,
) -> AsyncIterator[str]:
    """One turn. The caller holds the session lock.

    `past_limit` is for a line that arrives after the turn limit (contract section 7, R3-1). It
    goes through the same two distress routes as any line, by the same code. If either fires
    the practice pauses as usual. If neither does, the line is taken out again and
    TurnLimitReached is raised. Invariant: past the limit Margaret is never called, trust and
    labels never change, and a line that did not step out leaves no trace in the transcript.
    """
    if state.status != "active":
        raise ValueError(f"session is {state.status}, not active")
    turn_started = time.perf_counter()
    before = (len(state.turns), state.snapshot, state.last_exchange_retracted)
    state.snapshot = TurnSnapshot(turns=len(state.turns), labels=len(state.labels),
                                  trust=state.trust, last_wait_ms=state.last_wait_ms)
    state.last_exchange_retracted = False
    student_turn = state.add_turn("student", student_text)
    if past_limit:
        stepped_out = False
        try:
            async for chunk in _distress_routes(state, student_text, student_turn, classifier,
                                                request_id, turn_started):
                stepped_out = True
                yield chunk
        finally:
            # Also runs if the request is cancelled during the check: the line never stays.
            if not stepped_out:
                del state.turns[before[0]:]
                state.snapshot, state.last_exchange_retracted = before[1], before[2]
        if not stepped_out:
            log_step(state.session_id, request_id, CallRecord(step="turn_limit", model="none"),
                     route="turn_limit", turn=before[0] + 1, status=state.status)
            raise TurnLimitReached()
        return

    try:
        async for chunk in _turn_body(state, student_text, student_turn, speaker, classifier,
                                      request_id, turn_started):
            yield chunk
    except BaseException:
        # The request was cancelled (the student closed the page) or broke before the line was
        # checked: an unchecked, unanswered line must not stay in the scene, where the feedback
        # could cite it. A line that was checked, answered or stepped out on is left alone.
        unchecked = (state.status == "active" and len(state.turns) == before[0] + 1
                     and len(state.labels) == state.snapshot.labels)
        if unchecked:
            del state.turns[before[0]:]
            state.snapshot, state.last_exchange_retracted = before[1], before[2]
        raise


async def _distress_routes(
    state: SessionState, student_text: str, student_turn: Turn,
    classifier: StudentClassifier, request_id: str, turn_started: float,
) -> AsyncIterator[str]:
    """Only the distress check of a turn: yields the support message if the practice paused,
    and nothing otherwise. Margaret is not reachable from here."""
    async for chunk in _turn_body(state, student_text, student_turn, None, classifier,
                                  request_id, turn_started):
        yield chunk


async def _turn_body(
    state: SessionState, student_text: str, student_turn: Turn,
    speaker: MargaretSpeaker | None, classifier: StudentClassifier, request_id: str,
    turn_started: float,
) -> AsyncIterator[str]:
    """The routes of one turn. With `speaker` None it stops after the distress routes."""

    # Route 1: explicit self-harm words. The practice always pauses. The classifier only picks
    # the wording: urgent unless it reads the line as clearly not about the student (a quote).
    # If the classifier cannot be reached, or has not answered within KEYWORD_WORDING_WAIT_S,
    # a narrow "she said" pattern picks instead.
    if keyword_hit(student_text):
        answer = await classify_within(state, classifier, config.KEYWORD_WORDING_WAIT_S)
        if answer is None:
            ok, decided_by = False, "pattern_wait_cap"
            record = _capped_record(classifier, turn_started)
        else:
            labels, ok, record = answer
            decided_by = "classifier" if ok else "pattern"
        state.usage.append(record)
        quoted = labels.distress == "no" if ok else reported_speech(student_text)
        log_step(state.session_id, request_id, record, route="keyword", turn=student_turn.n,
                 wording="standard" if quoted else "urgent", decided_by=decided_by,
                 wait_cap_s=config.KEYWORD_WORDING_WAIT_S)
        yield step_out(state, student_turn, "keyword_reported" if quoted else "keyword",
                       request_id)
        state.last_wait_ms = _ms_since(turn_started)
        return

    labels, ok, record = await classify_line(state, classifier)
    state.usage.append(record)
    # A line nobody could check is never answered in character: the practice pauses instead.
    reason = step_out_reason(labels) if ok else "classifier_unavailable"
    log_fields = dict(turn=student_turn.n, tone=labels.tone, distress=labels.distress,
                      behaviours=sorted(set(labels.behaviours)))

    # Route 2: the classifier thinks the student is, or may be, genuinely distressed.
    if reason is not None:
        log_step(state.session_id, request_id, record, route="step_out", **log_fields)
        yield step_out(state, student_turn, reason, request_id)
        state.last_wait_ms = _ms_since(turn_started)
        return

    if speaker is None:  # past the turn limit: checked, not distress, nothing else happens
        log_step(state.session_id, request_id, record, route="past_limit_checked",
                 **log_fields)
        return

    # Route 3: carry on with the role-play.
    result = update_trust(state, labels, ok)
    log_step(state.session_id, request_id, record, route="role_play",
             trust_before=result.trust_before, trust_delta=result.trust_delta,
             trust_after=result.trust_after, agreement_open=result.agreement_open, **log_fields)

    started = time.perf_counter()
    chunks: list[str] = []
    try:
        async for chunk in speaker.reply(state):
            chunks.append(chunk)
            yield chunk
        reply = clean_reply("".join(chunks))
        if not reply:
            raise LLMError("empty_reply")
        margaret = speaker.last_call or CallRecord(step="margaret", model="unknown")
    except LLMError as error:
        margaret = speaker.last_call or CallRecord(step="margaret", model="unknown")
        margaret.outcome = "fallback_line"
        margaret.error_type = error.kind
        margaret.latency_ms = margaret.latency_ms or _ms_since(started)
        # Anything already streamed is discarded. Callers read the final line from the transcript.
        reply = HOLDING_LINE

    turn = state.add_turn("margaret", reply)
    state.usage.append(margaret)
    first_word = margaret.ttft_ms if margaret.ttft_ms is not None else margaret.latency_ms
    state.last_wait_ms = record.latency_ms + first_word
    log_step(state.session_id, request_id, margaret, turn=turn.n, trust=state.trust,
             status=state.status, wait_ms=state.last_wait_ms)


async def run_turn(
    state: SessionState, student_text: str, speaker: MargaretSpeaker,
    classifier: StudentClassifier, request_id: str | None = None,
) -> str:
    """Run one turn and return the final reply text."""
    async for _ in stream_turn(state, student_text, speaker, classifier, request_id):
        pass
    return state.turns[-1].text


def resume(state: SessionState) -> None:
    """The student chose to carry on after a step-out. The role-play continues from where it
    stopped; Margaret never sees the distressed line or the support message."""
    if state.status != "paused_for_support":
        raise ValueError(f"session is {state.status}, not paused")
    state.status = "active"
    log_step(state.session_id, uuid.uuid4().hex[:12], CallRecord(step="resume", model="none"),
             status=state.status)


class RetractError(ValueError):
    """The latest exchange cannot be taken back. The message says why and is safe to show."""


def retract(state: SessionState) -> int:
    """Take back the latest exchange (the student's last line and Margaret's reply to it) and
    put trust and the counted behaviours back to what they were before that line.

    The caller must hold the session lock. Invariant: turns, labels and trust always describe
    the same set of exchanges, so all three are restored together or not at all. What the
    exchange cost (usage, voice characters, listening bytes) is kept: it was spent.
    Returns the number of the last turn that remains, 0 if none.
    """
    if state.status != "active":
        raise RetractError(f"Session is {state.status}, not active.")
    snapshot = state.snapshot
    if snapshot is None:
        raise RetractError("The latest exchange was already retracted." if
                           state.last_exchange_retracted else "There is nothing to retract.")
    removed, trust_before = len(state.turns) - snapshot.turns, state.trust
    del state.turns[snapshot.turns:]
    del state.labels[snapshot.labels:]
    state.trust, state.last_wait_ms = snapshot.trust, snapshot.last_wait_ms
    state.snapshot, state.last_exchange_retracted = None, True
    state.retractions += 1
    remaining = state.turns[-1].n if state.turns else 0
    log_step(state.session_id, uuid.uuid4().hex[:12], CallRecord(step="retract", model="none"),
             turn=remaining, removed_turns=removed, trust_before=trust_before,
             trust=state.trust, retractions=state.retractions, status=state.status)
    return remaining


def wait_ms(state: SessionState) -> int:
    """How long the student waited on the last turn before the reply could start being spoken."""
    return state.last_wait_ms


def _ms_since(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
