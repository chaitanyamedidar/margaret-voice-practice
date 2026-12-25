"""End of session: close it and build the feedback card.

The words come from one model call. The evidence beside them (which behaviours were seen on
which turns, how many turns there were, how confident we can be) is counted in code, and any
point the model writes about a turn that does not exist is removed.
"""
from __future__ import annotations

import time
import uuid

from app import config
from app.llm import FeedbackWriter, LLMError
from app.schemas import (CallRecord, Feedback, FeedbackResponse, FeedbackSection, SectionEvidence,
                         SessionState)
from app.telemetry import log_step

SUPPORT_ONLY = ("The practice was paused, so there is no feedback on this session. Please talk "
                "to your trainer about how it went. You can come back and practise another time.")
TOO_SHORT = "The conversation ended before you said anything to Margaret, so there is no feedback."
# The student did speak, but no line of theirs is left to give feedback on. Never say they said
# nothing: that would be untrue, and it reads as blame.
NOT_CHECKED = ("We heard you, but a technical problem on our side meant what you said could not "
               "be checked, so there is no feedback this time. This was not your fault. You can "
               "start again whenever you are ready.")
NOTHING_TO_REVIEW = ("There is not enough of the conversation with Margaret to give feedback on "
                     "this time. You can start again whenever you are ready.")
EVIDENCE_ONLY = ("The written feedback could not be produced this time. Below is what was "
                 "noticed in each of your turns.")


def outcome_text(state: SessionState) -> str:
    """How Margaret felt at the end, from the trust band. Shown to the student and the model."""
    band, _ = config.trust_band(state.trust)
    return {
        "frightened": "Margaret ended the conversation frightened or angry and refusing.",
        "wary": "Margaret ended the conversation wary and had not agreed to anything.",
        "warming": "Margaret was warming to the student and starting to consider a wash.",
        "agrees": "Margaret trusted the student and agreed to a wash or shower on her own terms.",
    }[band]


def collect_evidence(state: SessionState) -> dict[str, SectionEvidence]:
    """For each heading: which labelled behaviours were seen, and on which student turns."""
    evidence = {}
    for heading, (positive, negative) in config.FEEDBACK_EVIDENCE.items():
        def turns_with(behaviour: str) -> list[int]:
            return [e.turn for e in state.labels if behaviour in e.labels.behaviours]
        evidence[heading] = SectionEvidence(
            positives={b: turns_with(b) for b in positive if turns_with(b)},
            negatives={b: turns_with(b) for b in negative if turns_with(b)},
        )
    return evidence


def confidence(student_turns: int) -> str:
    if student_turns == 0:
        return "none"
    return "fair" if student_turns >= config.FEEDBACK_MIN_TURNS_FOR_FAIR_CONFIDENCE else "low"


def no_feedback_message(state: SessionState) -> str:
    """The line shown when no student line is left in the role-play. Fixed wording, chosen in
    code from what happened: nothing was said, a line could not be checked (a technical pause),
    or what was said is outside the role-play (a pause on that line, or the line was taken back).
    """
    said_something = state.student_turns > 0 or state.retractions > 0
    if not said_something:
        return TOO_SHORT
    if any(s.reason == "classifier_unavailable" for s in state.step_outs):
        return NOT_CHECKED
    return NOTHING_TO_REVIEW


def validate_feedback(feedback: Feedback, state: SessionState) -> tuple[Feedback, int]:
    """Keep only points that cite a real student turn from the role-play, at most one per list,
    and no point longer than twice FEEDBACK_MAX_WORDS_PER_POINT (the prompt asks for the limit;
    twice that is a runaway answer, and it is dropped whole, never cut, so the student is not
    shown half a sentence). Returns the cleaned feedback and how many points were dropped."""
    valid_turns = {t.n for t in state.scene if t.speaker == "student"}
    max_words = 2 * config.FEEDBACK_MAX_WORDS_PER_POINT
    dropped = 0

    def clean(section: FeedbackSection) -> FeedbackSection:
        nonlocal dropped
        cleaned = {}
        for name in ("went_well", "to_improve"):
            points = getattr(section, name)
            good = [p for p in points if p.turn in valid_turns and p.text.strip()
                    and len(p.text.split()) <= max_words]
            dropped += len(points) - len(good[:1])
            cleaned[name] = good[:1]
        return FeedbackSection(**cleaned)

    return Feedback(
        summary=feedback.summary.strip(),
        communication=clean(feedback.communication),
        consent=clean(feedback.consent),
        dignity=clean(feedback.dignity),
        one_thing_to_try=feedback.one_thing_to_try.strip(),
    ), dropped


async def end_session(state: SessionState, writer: FeedbackWriter) -> FeedbackResponse:
    """Close the session and return the feedback card. Never raises on a model failure."""
    request_id = uuid.uuid4().hex[:12]
    # A pause caused by a technical failure is not a distress pause: that student still gets
    # feedback on the turns that were checked.
    ended_while_paused = (state.status == "paused_for_support" and bool(state.step_outs)
                          and state.step_outs[-1].reason != "classifier_unavailable")
    state.status = "ended"
    student_turns = sum(1 for t in state.scene if t.speaker == "student")
    base = dict(session_id=state.session_id, student_turns=student_turns,
                confidence=confidence(student_turns))

    # A student who stopped at the support message is not scored. They are sent to a person.
    if ended_while_paused:
        log_step(state.session_id, request_id, CallRecord(step="feedback", model="none"),
                 kind="support_only", student_turns=student_turns)
        return FeedbackResponse(kind="support_only", message=SUPPORT_ONLY,
                                session_cost_usd=state.cost_usd, **base)
    if student_turns == 0:
        log_step(state.session_id, request_id, CallRecord(step="feedback", model="none"),
                 kind="too_short", student_turns=0, lines_said=state.student_turns,
                 retractions=state.retractions, step_outs=len(state.step_outs))
        return FeedbackResponse(kind="too_short", message=no_feedback_message(state),
                                session_cost_usd=state.cost_usd, **base)

    outcome, evidence = outcome_text(state), collect_evidence(state)
    started = time.perf_counter()
    try:
        feedback, dropped = validate_feedback(await writer.write(state, outcome), state)
        if not feedback.summary or not feedback.one_thing_to_try:
            raise LLMError("empty_feedback")  # never show a card with a blank summary
        record = writer.last_call or CallRecord(step="feedback", model="unknown")
        kind, message = "feedback", (
            "This was a short conversation, so there is little to go on."
            if base["confidence"] == "low" else "Here is how that conversation went.")
    except LLMError as error:
        feedback, dropped = None, 0
        record = writer.last_call or CallRecord(step="feedback", model="unknown")
        record.outcome = "evidence_only"
        record.error_type = error.kind
        record.latency_ms = record.latency_ms or int((time.perf_counter() - started) * 1000)
        kind, message = "evidence_only", EVIDENCE_ONLY

    state.usage.append(record)
    log_step(state.session_id, request_id, record, kind=kind, student_turns=student_turns,
             dropped_points=dropped, final_trust=state.trust, step_outs=len(state.step_outs))
    return FeedbackResponse(kind=kind, message=message, feedback=feedback, evidence=evidence,
                            outcome=outcome, dropped_points=dropped,
                            session_cost_usd=state.cost_usd, **base)
