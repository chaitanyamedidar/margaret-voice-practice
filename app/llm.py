"""The two model calls: the classifier and Margaret. Every failure becomes one typed error."""
from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Protocol

import anthropic
import pydantic

from app import config
from app.prompts import (CLASSIFIER_PROMPT, FEEDBACK_PROMPT, MARGARET_PERSONA, classifier_input,
                         feedback_input, mood_note)
from app.schemas import CallRecord, Feedback, SessionState, StudentLabels
from app.telemetry import cost_usd


class LLMError(Exception):
    """A model call failed. `kind` is what the caller routes and logs on."""

    def __init__(self, kind: str, message: str = "") -> None:
        super().__init__(message or kind)
        self.kind = kind


class MargaretSpeaker(Protocol):
    """Anything that can speak as Margaret. The tests use a fake one."""

    last_call: CallRecord | None

    def reply(self, state: SessionState) -> AsyncIterator[str]: ...


class StudentClassifier(Protocol):
    """Anything that can label the student's latest line. The tests use a fake one."""

    last_call: CallRecord | None

    async def classify(self, state: SessionState) -> StudentLabels: ...


class FeedbackWriter(Protocol):
    """Anything that can write the end-of-session feedback. The tests use a fake one."""

    last_call: CallRecord | None

    async def write(self, state: SessionState, outcome: str) -> Feedback: ...


def error_kind(error: Exception) -> str | None:
    """Name the failure, most specific first. None means 'not ours, re-raise it'."""
    if isinstance(error, TypeError):
        # The SDK raises a plain TypeError when it finds no credentials at all.
        return "no_credentials" if "authentication" in str(error) else None
    if isinstance(error, pydantic.ValidationError):
        return "bad_output"
    if isinstance(error, anthropic.AuthenticationError):
        return "auth"
    if isinstance(error, anthropic.RateLimitError):
        return "rate_limit"
    if isinstance(error, anthropic.APITimeoutError):
        return "timeout"
    if isinstance(error, anthropic.APIStatusError):
        return f"api_{error.status_code}"
    if isinstance(error, anthropic.APIConnectionError):
        return "connection"
    return None


_CALL_ERRORS = (TypeError, pydantic.ValidationError, anthropic.APIError)


def new_client() -> anthropic.AsyncAnthropic:
    return anthropic.AsyncAnthropic(timeout=config.REQUEST_TIMEOUT_S, max_retries=config.MAX_RETRIES)


def _fail(record: CallRecord, started: float, error: Exception) -> LLMError:
    kind = error_kind(error)
    if kind is None:
        raise error
    record.latency_ms = _ms_since(started)
    record.outcome = "error"
    record.error_type = kind
    return LLMError(kind, str(error))


def _fill_usage(record: CallRecord, started: float, message) -> None:
    record.latency_ms = _ms_since(started)
    record.model = message.model  # the model that actually answered (differs after a fallback)
    record.stop_reason = message.stop_reason
    record.input_tokens = message.usage.input_tokens
    record.output_tokens = message.usage.output_tokens
    record.cache_read_tokens = message.usage.cache_read_input_tokens or 0
    record.cache_write_tokens = message.usage.cache_creation_input_tokens or 0
    record.cost_usd = cost_usd(record.model, record)


def _ms_since(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def build_messages(state: SessionState) -> list[dict[str, str]]:
    """Full transcript as chat messages, then a note with Margaret's current mood.

    The mood goes in as a trailing system message, not in the main prompt, so the persona and
    the earlier turns stay byte-identical from one request to the next (cacheable prefix).
    """
    messages: list[dict[str, str]] = [
        {"role": "user" if t.speaker == "student" else "assistant", "content": t.text}
        for t in state.scene
    ]
    band_name, band_text = config.trust_band(state.trust)
    messages.append({"role": "system", "content": mood_note(band_name, band_text)})
    return messages


class ClaudeClassifier:
    """Labels the student's latest line: tone, behaviours, distress. One structured call."""

    def __init__(self, client: anthropic.AsyncAnthropic | None = None) -> None:
        self._client = client or new_client()
        self.last_call: CallRecord | None = None

    async def classify(self, state: SessionState) -> StudentLabels:
        record = CallRecord(step="classifier", model=config.CLASSIFIER_MODEL)
        self.last_call = record
        started = time.perf_counter()
        try:
            message = await self._client.messages.parse(
                model=config.CLASSIFIER_MODEL,
                max_tokens=config.CLASSIFIER_MAX_TOKENS,
                system=[{
                    "type": "text",
                    "text": CLASSIFIER_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                }],
                messages=[{"role": "user", "content": classifier_input(state)}],
                output_config={"effort": config.CLASSIFIER_EFFORT},
                output_format=StudentLabels,
            )
        except _CALL_ERRORS as e:
            raise _fail(record, started, e) from e
        _fill_usage(record, started, message)
        if message.stop_reason != "end_turn" or message.parsed_output is None:
            record.outcome = "error"
            record.error_type = f"stop_{message.stop_reason}"
            raise LLMError(record.error_type)
        return message.parsed_output


class ClaudeFeedback:
    """Writes the end-of-session feedback. One structured call."""

    def __init__(self, client: anthropic.AsyncAnthropic | None = None) -> None:
        self._client = client or new_client()
        self.last_call: CallRecord | None = None

    async def write(self, state: SessionState, outcome: str) -> Feedback:
        record = CallRecord(step="feedback", model=config.FEEDBACK_MODEL)
        self.last_call = record
        started = time.perf_counter()
        try:
            message = await self._client.with_options(
                timeout=config.FEEDBACK_TIMEOUT_S
            ).messages.parse(
                model=config.FEEDBACK_MODEL,
                max_tokens=config.FEEDBACK_MAX_TOKENS,
                system=FEEDBACK_PROMPT,
                messages=[{"role": "user", "content": feedback_input(state, outcome)}],
                output_config={"effort": config.FEEDBACK_EFFORT},
                output_format=Feedback,
            )
        except _CALL_ERRORS as e:
            raise _fail(record, started, e) from e
        _fill_usage(record, started, message)
        if message.stop_reason != "end_turn" or message.parsed_output is None:
            record.outcome = "error"
            record.error_type = f"stop_{message.stop_reason}"
            raise LLMError(record.error_type)
        return message.parsed_output


class ClaudeMargaret:
    def __init__(self, client: anthropic.AsyncAnthropic | None = None) -> None:
        self._client = client or new_client()
        self.last_call: CallRecord | None = None

    async def reply(self, state: SessionState) -> AsyncIterator[str]:
        """Yield Margaret's reply as text chunks. Sets `last_call` when the stream ends."""
        record = CallRecord(step="margaret", model=config.MARGARET_MODEL)
        self.last_call = record
        started = time.perf_counter()
        try:
            async with self._client.beta.messages.stream(
                model=config.MARGARET_MODEL,
                max_tokens=config.MARGARET_MAX_TOKENS,
                system=[{
                    "type": "text",
                    "text": MARGARET_PERSONA,
                    "cache_control": {"type": "ephemeral"},
                }],
                messages=build_messages(state),
                output_config={"effort": config.MARGARET_EFFORT},
                betas=[config.FALLBACK_BETA],
                fallbacks="default",
            ) as stream:
                async for text in stream.text_stream:
                    if record.ttft_ms is None:
                        record.ttft_ms = _ms_since(started)
                    yield text
                final = await stream.get_final_message()
        except _CALL_ERRORS as e:
            raise _fail(record, started, e) from e

        _fill_usage(record, started, final)
        if final.stop_reason == "refusal":
            raise LLMError("refusal")
        if final.stop_reason == "max_tokens":
            record.outcome = "truncated"
