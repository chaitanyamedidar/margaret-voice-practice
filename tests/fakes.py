"""Stand-ins for the two model calls, so tests run offline and cost nothing."""
from __future__ import annotations

from collections.abc import AsyncIterator

from app.llm import LLMError, build_messages
from app.prompts import feedback_input
from app.schemas import (CallRecord, Feedback, FeedbackPoint, FeedbackSection, SessionState,
                         StudentLabels)


class FakeMargaret:
    """Says the given replies in order. Records what it was sent."""

    def __init__(self, replies: list[str], fail_with: str | None = None) -> None:
        self.replies = list(replies)
        self.fail_with = fail_with
        self.seen: list[list[dict[str, str]]] = []
        self.last_call: CallRecord | None = None

    async def reply(self, state: SessionState) -> AsyncIterator[str]:
        self.seen.append(build_messages(state))
        self.last_call = CallRecord(step="margaret", model="fake", input_tokens=100,
                                    output_tokens=20, latency_ms=5, ttft_ms=2)
        if self.fail_with:
            raise LLMError(self.fail_with)
        for word in self.replies.pop(0).split(" "):
            yield word + " "


class FakeClassifier:
    """Returns the given labels in order; neutral when it runs out."""

    def __init__(self, labels: list[StudentLabels] | None = None,
                 fail_with: str | None = None) -> None:
        self.labels = list(labels or [])
        self.fail_with = fail_with
        self.last_call: CallRecord | None = None

    async def classify(self, state: SessionState) -> StudentLabels:
        self.last_call = CallRecord(step="classifier", model="fake", latency_ms=3)
        if self.fail_with:
            raise LLMError(self.fail_with)
        if self.labels:
            return self.labels.pop(0)
        return StudentLabels(distress="no", tone="neutral", behaviours=[])


class FakeFeedbackWriter:
    """Returns the given feedback, or fails."""

    def __init__(self, feedback: Feedback | None = None, fail_with: str | None = None) -> None:
        self.feedback = feedback
        self.fail_with = fail_with
        self.seen: list[str] = []
        self.last_call: CallRecord | None = None

    async def write(self, state: SessionState, outcome: str) -> Feedback:
        self.seen.append(feedback_input(state, outcome))
        self.last_call = CallRecord(step="feedback", model="fake", latency_ms=9)
        if self.fail_with:
            raise LLMError(self.fail_with)
        return self.feedback


def point(turn: int, text: str = "You did a thing.") -> FeedbackPoint:
    return FeedbackPoint(turn=turn, text=text)


def section(well: list[FeedbackPoint] | None = None,
            improve: list[FeedbackPoint] | None = None) -> FeedbackSection:
    return FeedbackSection(went_well=well or [], to_improve=improve or [])


def labels(tone: str = "neutral", *behaviours: str, distress: str = "no") -> StudentLabels:
    return StudentLabels(distress=distress, tone=tone, behaviours=list(behaviours))
