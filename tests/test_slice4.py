"""Slice 4 checks: ending a session and the feedback card. Offline."""
from __future__ import annotations

import asyncio

import pytest

from app import config
from app.feedback import (EVIDENCE_ONLY, SUPPORT_ONLY, TOO_SHORT, collect_evidence, confidence,
                          end_session, validate_feedback)
from app.pipeline import run_turn
from app.schemas import Feedback, SessionState
from tests.fakes import (FakeClassifier, FakeFeedbackWriter, FakeMargaret, labels, point, section)


@pytest.fixture(autouse=True)
def temp_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOG_DIR", tmp_path)


def run(coro):
    return asyncio.run(coro)


def conversation(*student_labels) -> SessionState:
    """A session with one student turn per label set (odd turn numbers: 1, 3, 5...)."""
    state = SessionState(session_id="f")
    margaret = FakeMargaret([f"reply {i}" for i in range(len(student_labels))])
    classifier = FakeClassifier(list(student_labels))
    for i in range(len(student_labels)):
        run(run_turn(state, f"student line {i}", margaret, classifier))
    return state


def feedback(**sections) -> Feedback:
    base = dict(summary="It went well.", communication=section(), consent=section(),
                dignity=section(), one_thing_to_try="Keep offering choices.")
    return Feedback(**{**base, **sections})


def test_evidence_lists_behaviours_with_the_turns_they_were_seen_on():
    state = conversation(labels("patient", "asked_permission", "introduced_self"),
                         labels("forceful", "ignored_refusal", "talked_down"),
                         labels("patient", "asked_permission"))
    evidence = collect_evidence(state)
    assert evidence["consent"].positives == {"asked_permission": [1, 5]}
    assert evidence["consent"].negatives == {"ignored_refusal": [3]}
    assert evidence["communication"].positives == {"introduced_self": [1]}
    assert evidence["dignity"].negatives == {"talked_down": [3]}


def test_confidence_thresholds():
    assert [confidence(n) for n in (0, 1, 3, 4, 10)] == ["none", "low", "low", "fair", "fair"]


def test_points_citing_missing_or_margaret_turns_are_dropped_and_lists_capped_at_one():
    state = conversation(labels(), labels())  # student turns 1 and 3; Margaret turns 2 and 4
    raw = feedback(
        consent=section(well=[point(1), point(3)], improve=[point(2)]),   # extra point; Margaret turn
        dignity=section(well=[point(99)], improve=[point(3, "  ")]),      # no such turn; empty text
    )
    cleaned, dropped = validate_feedback(raw, state)
    assert [p.turn for p in cleaned.consent.went_well] == [1]
    assert cleaned.consent.to_improve == [] and cleaned.dignity.went_well == []
    assert cleaned.dignity.to_improve == []
    assert dropped == 4


def test_end_session_returns_feedback_with_evidence_and_closes_the_session():
    state = conversation(*[labels("patient", "offered_choice", "asked_about_wash")] * 4)
    writer = FakeFeedbackWriter(feedback(consent=section(well=[point(1, "You offered a choice.")])))
    card = run(end_session(state, writer))
    assert card.kind == "feedback" and state.status == "ended"
    assert card.feedback.consent.went_well[0].turn == 1
    assert card.evidence["consent"].positives == {"offered_choice": [1, 3, 5, 7]}
    assert card.student_turns == 4 and card.confidence == "fair"
    assert "agreed" in card.outcome  # four good turns: 3 -> 5 -> 7 -> 9
    assert "[1] STUDENT: student line 0" in writer.seen[0]
    assert "tone patient; asked_about_wash, offered_choice" in writer.seen[0]


def test_short_conversation_is_flagged_low_confidence():
    card = run(end_session(conversation(labels()), FakeFeedbackWriter(feedback())))
    assert card.confidence == "low" and "little to go on" in card.message


def test_no_student_turns_gives_no_feedback_and_no_model_call():
    writer = FakeFeedbackWriter(feedback())
    card = run(end_session(SessionState(session_id="empty"), writer))
    assert card.kind == "too_short" and card.message == TOO_SHORT and writer.seen == []


def test_ending_while_paused_for_support_gives_no_scoring():
    state = SessionState(session_id="p")
    run(run_turn(state, "I can't cope.", FakeMargaret(["x"]),
                 FakeClassifier([labels(distress="yes")])))
    writer = FakeFeedbackWriter(feedback())
    card = run(end_session(state, writer))
    assert card.kind == "support_only" and card.message == SUPPORT_ONLY
    assert card.feedback is None and writer.seen == [] and state.status == "ended"


def test_distressed_line_is_not_shown_to_the_feedback_model_after_resume():
    from app.pipeline import resume
    state = SessionState(session_id="r")
    margaret = FakeMargaret(["Hello.", "All right."])
    classifier = FakeClassifier([labels(), labels(distress="yes"), labels()])
    run(run_turn(state, "Hello Margaret.", margaret, classifier))
    run(run_turn(state, "My nan died like this.", margaret, classifier))
    resume(state)
    run(run_turn(state, "Shall we have a wash?", margaret, classifier))
    writer = FakeFeedbackWriter(feedback())
    card = run(end_session(state, writer))
    assert card.kind == "feedback" and card.student_turns == 2
    assert "nan" not in writer.seen[0] and "stepping out" not in writer.seen[0]


def test_feedback_model_failure_falls_back_to_evidence_only():
    state = conversation(labels("patient", "asked_permission"))
    card = run(end_session(state, FakeFeedbackWriter(fail_with="timeout")))
    assert card.kind == "evidence_only" and card.message == EVIDENCE_ONLY
    assert card.feedback is None
    assert card.evidence["consent"].positives == {"asked_permission": [1]}
    assert state.usage[-1].error_type == "timeout"


def test_http_end_returns_card_once_and_turn_limit_is_enforced(monkeypatch):
    from fastapi.testclient import TestClient

    from app import main

    monkeypatch.setattr(config, "MAX_TURNS", 2)
    monkeypatch.setattr(main, "get_speaker", lambda: FakeMargaret(["Hello."]))
    monkeypatch.setattr(main, "get_classifier", lambda: FakeClassifier())
    writers = []
    monkeypatch.setattr(main, "get_feedback_writer",
                        lambda: writers.append(FakeFeedbackWriter(feedback())) or writers[-1])
    client = TestClient(main.app)
    sid = client.post("/session").json()["session_id"]
    assert client.post("/turn", json={"session_id": sid, "text": "Hi"}).json()["suggest_end"] is None
    assert client.post("/turn", json={"session_id": sid, "text": "Hi"}).json()["suggest_end"] == "turn_limit"
    assert client.post("/turn", json={"session_id": sid, "text": "Hi"}).status_code == 409
    card = client.post(f"/session/{sid}/end").json()
    assert card["kind"] == "feedback" and card["student_turns"] == 2
    assert client.post(f"/session/{sid}/end").json() == card and len(writers) == 1
    assert client.post("/turn", json={"session_id": sid, "text": "Hi"}).status_code == 409
    assert client.post("/session/nope/end").status_code == 404
