"""Typed shapes for everything that crosses a boundary."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, StringConstraints

from app import config

Speaker = Literal["student", "margaret", "support"]  # "support" = the out-of-character message
# "keyword" gets the urgent wording. "keyword_reported" is a keyword hit read as someone else's
# words (a quote): the practice still pauses, with the standard wording.
StepOutReason = Literal["keyword", "keyword_reported", "classifier_yes", "classifier_unsure",
                        "classifier_unavailable"]
Status = Literal["active", "paused_for_support", "ended"]
Tone = Literal["patient", "neutral", "rushed", "forceful"]
Distress = Literal["no", "unsure", "yes"]
Behaviour = Literal[
    "introduced_self", "asked_permission", "explained_reason", "gave_time",
    "showed_interest_in_her", "offered_choice", "acknowledged_feelings", "accepted_refusal",
    "gave_order", "rushed_her", "contradicted_her", "talked_down", "dismissed_feelings",
    "ignored_refusal", "threatened",
    "shamed_her",  # makes her feel ashamed of herself; separate from a threat of a consequence
    "asked_about_wash",  # neutral: no points, but it opens the agreement gate (see app/trust.py)
]


class Turn(BaseModel):
    n: int  # position in the conversation, starting at 1
    speaker: Speaker
    text: str
    # False for a line that is not part of the role-play: the student's distressed line and the
    # support message. Margaret is never shown these, and they are not scored.
    in_scene: bool = True


class StepOut(BaseModel):
    """One time the app left the role-play to point the student to a trainer."""

    turn: int  # the student turn that triggered it
    reason: StepOutReason


class StudentLabels(BaseModel):
    """What the classifier says about one student line. This is the model's output schema."""

    distress: Distress
    tone: Tone
    behaviours: list[Behaviour]


class TurnLabels(BaseModel):
    """Labels for one student turn plus what the trust code did with them."""

    turn: int
    labels: StudentLabels
    classifier_ok: bool  # False means the call failed and neutral labels were assumed
    trust_before: int
    trust_delta: int
    trust_after: int
    agreement_open: bool = True  # False while trust is still capped at "warming"


class CallRecord(BaseModel):
    """What one model call cost and how long it took."""

    step: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    ttft_ms: int | None = None  # time to first text token
    latency_ms: int = 0
    cost_usd: float = 0.0
    outcome: str = "ok"  # ok | truncated | assumed_neutral | fallback_line | error | wait_capped
    error_type: str | None = None
    stop_reason: str | None = None


class TurnSnapshot(BaseModel):
    """What the session looked like just before the latest student turn, so that one exchange
    can be taken back (a line the recogniser got wrong). One snapshot, not a history."""

    turns: int   # how many turns there were
    labels: int  # how many labelled student turns (the counted behaviours)
    trust: int
    last_wait_ms: int


class SessionState(BaseModel):
    session_id: str
    turns: list[Turn] = Field(default_factory=list)
    labels: list[TurnLabels] = Field(default_factory=list)
    step_outs: list[StepOut] = Field(default_factory=list)
    trust: int = config.START_TRUST
    status: Status = "active"
    usage: list[CallRecord] = Field(default_factory=list)
    last_wait_ms: int = 0  # last turn: time until the reply could start being spoken
    voice_chars: int = 0  # characters sent to the voice provider so far (credit guard)
    listen_bytes: int = 0  # audio bytes sent for speech-to-text so far (credit guard)
    # For the session cost only (contract section 5); neither is a credit guard.
    listen_seconds: float = 0.0  # audio length the listening provider reported, summed
    support_voice_chars: int = 0  # pause-message audio freshly made (not reused from disk)
    # Set at the start of each student turn; cleared by a retraction and by a step-out (a pause
    # is a safety event and is never taken back).
    snapshot: TurnSnapshot | None = None
    retractions: int = 0
    last_exchange_retracted: bool = False

    def add_turn(self, speaker: Speaker, text: str, in_scene: bool = True) -> Turn:
        turn = Turn(n=len(self.turns) + 1, speaker=speaker, text=text, in_scene=in_scene)
        self.turns.append(turn)
        return turn

    @property
    def scene(self) -> list[Turn]:
        """The role-play itself: what Margaret and the feedback are allowed to see."""
        return [t for t in self.turns if t.in_scene]

    @property
    def student_turns(self) -> int:
        return sum(1 for t in self.turns if t.speaker == "student")

    @property
    def cost_usd(self) -> float:
        return round(sum(c.cost_usd for c in self.usage), 6)


class FeedbackPoint(BaseModel):
    turn: int  # the student turn this point is about
    text: str


class FeedbackSection(BaseModel):
    went_well: list[FeedbackPoint]  # zero or one point
    to_improve: list[FeedbackPoint]  # zero or one point


class Feedback(BaseModel):
    """What the feedback model writes. This is its output schema."""

    summary: str
    communication: FeedbackSection
    consent: FeedbackSection
    dignity: FeedbackSection
    one_thing_to_try: str


class SectionEvidence(BaseModel):
    """Counted in code from the per-turn labels, shown beside the written feedback."""

    positives: dict[str, list[int]]  # behaviour -> student turns where it was seen
    negatives: dict[str, list[int]]


class SessionCost(BaseModel):
    """What the session cost across Claude, listening and voice (contract section 5)."""

    claude_usd: float = 0.0
    listen_usd: float = 0.0
    voice_usd: float = 0.0
    total_usd: float = 0.0
    listen_seconds: float = 0.0
    voice_chars: int = 0
    listen_provider: str = "browser"  # "deepgram" | "browser"
    voice_provider: str = "browser"   # "deepgram" | "elevenlabs" | "browser"


class FeedbackResponse(BaseModel):
    session_id: str
    kind: Literal["feedback", "evidence_only", "support_only", "too_short"]
    message: str  # one line shown above the card
    feedback: Feedback | None = None
    evidence: dict[str, SectionEvidence] = Field(default_factory=dict)
    student_turns: int = 0
    confidence: Literal["none", "low", "fair"] = "none"
    outcome: str = ""  # how Margaret felt at the end, in words
    # Points removed in code: cited a turn that is not a student turn, blank, or over one per list.
    dropped_points: int = 0
    session_cost_usd: float = 0.0  # Claude calls only
    # Filled in by the /end handler, which knows the providers in use. The default (all zero,
    # browser) is only seen by code that calls end_session directly.
    cost: SessionCost = Field(default_factory=SessionCost)


def encodable(text: str) -> str:
    """Refuse text that cannot be written as UTF-8 (a lone surrogate from a broken client). It
    could not be sent to a model, logged or returned, so it is rejected at the edge."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("The text contains a character that cannot be encoded.") from None
    return text


class TurnRequest(BaseModel):
    session_id: Annotated[str, AfterValidator(encodable)]
    # Whitespace is stripped first, so a line of only spaces is rejected as empty.
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1,
                                           max_length=config.MAX_STUDENT_CHARS),
                    AfterValidator(encodable)]


class TurnResponse(BaseModel):
    session_id: str
    request_id: str
    turn: int
    reply: str
    speaker: Speaker  # "margaret", or "support" when the app stepped out of the role-play
    status: Status
    trust: int  # for the demo and debugging; the page does not show it to the student
    wait_ms: int  # classifier time + Margaret's time to first token
    # A hint for the page: "agreed" once Margaret trusts the student, "turn_limit" at the cap.
    suggest_end: Literal["agreed", "turn_limit"] | None = None
    turns_left: int = Field(ge=0)  # student turns left before the limit; 0 when it is reached
    session_cost_usd: float
