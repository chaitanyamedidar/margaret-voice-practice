"""Verifier: try to break slice 4 (end of session and feedback card). Offline."""
from __future__ import annotations

import asyncio

import pytest

from app import config
from app.feedback import SUPPORT_ONLY, collect_evidence, end_session, validate_feedback
from app.pipeline import resume, run_turn
from app.schemas import Feedback, SessionState
from tests.fakes import (FakeClassifier, FakeFeedbackWriter, FakeMargaret, labels, point, section)

DISTRESS = "My nan died like this and I am going to cry."


@pytest.fixture(autouse=True)
def temp_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOG_DIR", tmp_path)


def run(coro):
    return asyncio.run(coro)


def convo(*label_sets, sid: str = "v4") -> SessionState:
    state = SessionState(session_id=sid)
    margaret = FakeMargaret([f"reply {i}" for i in range(len(label_sets))])
    classifier = FakeClassifier(list(label_sets))
    for i in range(len(label_sets)):
        run(run_turn(state, f"student line {i}", margaret, classifier))
    return state


def stepped_out_and_resumed() -> SessionState:
    state = SessionState(session_id="so")
    margaret = FakeMargaret(["Hello.", "All right."])
    classifier = FakeClassifier([labels(), labels(distress="yes"), labels("patient", "offered_choice")])
    run(run_turn(state, "Hello Margaret.", margaret, classifier))
    run(run_turn(state, DISTRESS, margaret, classifier))
    resume(state)
    run(run_turn(state, "Shall we have a wash?", margaret, classifier))
    return state


def fb(summary: str = "It went well.", thing: str = "Offer choices.", **sections) -> Feedback:
    base = dict(communication=section(), consent=section(), dignity=section())
    return Feedback(summary=summary, one_thing_to_try=thing, **{**base, **sections})


def client_with(monkeypatch, writer_factory, classifier=None):
    from fastapi.testclient import TestClient

    from app import main

    monkeypatch.setattr(main, "get_speaker", lambda: FakeMargaret(["Hello."]))
    monkeypatch.setattr(main, "get_classifier", classifier or (lambda: FakeClassifier()))
    monkeypatch.setattr(main, "get_feedback_writer", writer_factory)
    return TestClient(main.app), main


@pytest.mark.parametrize("turn", [0, -1, 2, 999])
def test_point_citing_a_non_student_turn_is_dropped(turn):
    cleaned, dropped = validate_feedback(fb(consent=section(well=[point(turn)])), convo(labels()))
    assert cleaned.consent.went_well == [] and dropped == 1


@pytest.mark.parametrize("which", ["distressed_line", "support_message"])
def test_point_citing_a_step_out_turn_is_dropped(which):
    state = stepped_out_and_resumed()
    hidden = [t for t in state.turns if not t.in_scene]
    turn = hidden[0 if which == "distressed_line" else 1].n
    cleaned, dropped = validate_feedback(fb(dignity=section(improve=[point(turn)])), state)
    assert cleaned.dignity.to_improve == [] and dropped == 1


def test_two_points_in_every_list_are_capped_to_one():
    two = section(well=[point(1), point(3)], improve=[point(1), point(3)])
    cleaned, dropped = validate_feedback(
        fb(communication=two, consent=two, dignity=two), convo(labels(), labels()))
    for part in (cleaned.communication, cleaned.consent, cleaned.dignity):
        assert len(part.went_well) == 1 and len(part.to_improve) == 1
    assert dropped == 6


def test_whitespace_point_is_dropped_and_a_later_valid_one_survives():
    cleaned, dropped = validate_feedback(
        fb(consent=section(well=[point(1, " \n\t "), point(1, "You asked.")])), convo(labels()))
    assert [p.text for p in cleaned.consent.went_well] == ["You asked."] and dropped == 1


def test_blank_summary_and_next_step_are_not_shown_as_written_feedback():
    """A card headed 'here is how it went' must not have an empty summary or next step."""
    card = run(end_session(convo(labels()), FakeFeedbackWriter(fb(summary="   ", thing=""))))
    assert card.kind != "feedback" or (card.feedback.summary and card.feedback.one_thing_to_try)


def test_http_end_twice_calls_the_model_once(monkeypatch):
    calls = []
    client, _ = client_with(monkeypatch,
                            lambda: calls.append(1) or FakeFeedbackWriter(fb()))
    sid = client.post("/session").json()["session_id"]
    client.post("/turn", json={"session_id": sid, "text": "Hi"})
    first = client.post(f"/session/{sid}/end").json()
    assert client.post(f"/session/{sid}/end").json() == first and len(calls) == 1


def test_http_unknown_session_is_404(monkeypatch):
    client, _ = client_with(monkeypatch, lambda: FakeFeedbackWriter(fb()))
    assert client.post("/session/does-not-exist/end").status_code == 404


def test_http_end_while_paused_gives_no_scoring_and_no_model_call(monkeypatch):
    writer = FakeFeedbackWriter(fb())
    client, _ = client_with(monkeypatch, lambda: writer,
                            lambda: FakeClassifier([labels(distress="yes")]))
    sid = client.post("/session").json()["session_id"]
    client.post("/turn", json={"session_id": sid, "text": DISTRESS})
    card = client.post(f"/session/{sid}/end").json()
    assert card["kind"] == "support_only" and card["message"] == SUPPORT_ONLY
    assert card["feedback"] is None and card["evidence"] == {} and writer.seen == []
    assert client.post(f"/session/{sid}/end").json() == card
    assert client.post(f"/session/{sid}/resume").status_code == 409


def test_resumed_session_never_shows_hidden_lines_to_the_writer():
    state = stepped_out_and_resumed()
    writer = FakeFeedbackWriter(fb())
    card = run(end_session(state, writer))
    shown = writer.seen[0]
    for hidden in [t for t in state.turns if not t.in_scene]:
        assert hidden.text not in shown and f"[{hidden.n}]" not in shown
    assert card.student_turns == 2


def test_evidence_turns_are_student_turns_and_match_the_labels():
    state = convo(labels("patient", "asked_permission", "asked_permission"),
                  labels("forceful", "gave_order", "threatened"),
                  labels("patient", "offered_choice", "asked_permission"))
    student = {t.n for t in state.scene if t.speaker == "student"}
    by_turn = {e.turn: set(e.labels.behaviours) for e in state.labels}
    seen = []
    for part in collect_evidence(state).values():
        for behaviour, turns in {**part.positives, **part.negatives}.items():
            assert turns and set(turns) <= student and len(turns) == len(set(turns))
            assert turns == sorted(t for t, b in by_turn.items() if behaviour in b)
            seen.append(behaviour)
    assert sorted(seen) == ["asked_permission", "gave_order", "offered_choice", "threatened"]


@pytest.mark.parametrize("turns,expected", [(3, "low"), (4, "fair")])
def test_confidence_boundary_through_end_session(turns, expected):
    card = run(end_session(convo(*[labels()] * turns), FakeFeedbackWriter(fb())))
    assert card.student_turns == turns and card.confidence == expected


class SlowWriter(FakeFeedbackWriter):
    async def write(self, state, outcome):
        await asyncio.sleep(0.05)
        return await super().write(state, outcome)


def test_two_ends_at_the_same_moment_call_the_model_once(monkeypatch):
    """A double click on End must not pay for two cards."""
    from app import main

    writers = []
    monkeypatch.setattr(main, "get_feedback_writer",
                        lambda: writers.append(SlowWriter(fb())) or writers[-1])
    state = convo(labels(), sid="double-end")
    main.SESSIONS[state.session_id] = state

    async def both():
        return await asyncio.gather(main.end(state.session_id), main.end(state.session_id))

    first, second = run(both())
    assert len(writers) == 1 and first == second


class SlowDistressClassifier(FakeClassifier):
    async def classify(self, state):
        await asyncio.sleep(0.05)
        return await super().classify(state)


def test_end_during_a_distressed_turn_never_shows_that_line_to_the_writer(monkeypatch):
    """End arrives while the classifier is still judging the student's distressed line."""
    from app import main

    writer = FakeFeedbackWriter(fb())
    monkeypatch.setattr(main, "get_feedback_writer", lambda: writer)
    state = convo(labels(), sid="end-mid-turn")
    main.SESSIONS[state.session_id] = state

    async def race():
        turn = asyncio.create_task(run_turn(
            state, DISTRESS, FakeMargaret(["x"]),
            SlowDistressClassifier([labels(distress="yes")])))
        await asyncio.sleep(0.01)
        card = await main.end(state.session_id)
        await turn
        return card

    card = run(race())
    assert all(DISTRESS not in shown for shown in writer.seen), "distressed line reached the writer"
    assert card.kind == "support_only"
    assert state.status == "ended", f"session reopened as {state.status}"
