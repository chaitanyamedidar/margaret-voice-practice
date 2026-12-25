"""Slice 2 checks: trust arithmetic and how labels reach Margaret. Offline."""
from __future__ import annotations

import asyncio
from typing import get_args

import pytest

from app import config
from app.pipeline import run_turn
from app.prompts import classifier_input
from app.schemas import Behaviour, SessionState, Tone
from app.trust import apply_delta, trust_delta
from tests.fakes import FakeClassifier, FakeMargaret, labels


@pytest.fixture(autouse=True)
def temp_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOG_DIR", tmp_path)


def run(coro):
    return asyncio.run(coro)


def test_every_behaviour_and_tone_has_points():
    assert set(get_args(Behaviour)) == set(config.BEHAVIOUR_POINTS)
    assert set(get_args(Tone)) == set(config.TONE_POINTS)


@pytest.mark.parametrize("student_labels, expected", [
    (labels("neutral"), 0),
    (labels("patient", "introduced_self"), 2),                       # 1 + 1
    (labels("patient", "offered_choice", "acknowledged_feelings"), 2),  # 5, capped at +2
    (labels("rushed", "gave_order"), -2),                             # -1 + -1
    (labels("forceful", "threatened", "ignored_refusal"), -3),        # -7, capped at -3
    (labels("neutral", "offered_choice", "gave_order"), 1),           # mixed line: 2 - 1
    (labels("neutral", "gave_order", "gave_order"), -1),              # a repeated label counts once
])
def test_trust_delta(student_labels, expected):
    assert trust_delta(student_labels) == expected


def test_trust_stays_between_0_and_10():
    assert apply_delta(1, -3) == 0 and apply_delta(9, 2) == 10


def test_good_turns_reach_agreement_no_sooner_than_three_turns():
    state = SessionState(session_id="s1")
    # asked_about_wash added 24 Dec: without it the agreement gate stops trust at 8.
    good = labels("patient", "offered_choice", "acknowledged_feelings", "asked_about_wash")
    fake = FakeMargaret(["a", "b", "c"])
    classifier = FakeClassifier([good, good, good])
    bands = []
    for line in ["one", "two", "three"]:
        run(run_turn(state, line, fake, classifier))
        bands.append(config.trust_band(state.trust)[0])
    assert [t.trust_after for t in state.labels] == [5, 7, 9]
    assert bands == ["wary", "warming", "agrees"]


def test_forceful_turn_changes_what_margaret_is_told_on_the_same_turn():
    """M4: the mood Margaret is given already reflects the line she is replying to."""
    state = SessionState(session_id="s2")
    fake = FakeMargaret(["No."])
    run(run_turn(state, "Get up now.", fake, FakeClassifier([labels("forceful", "gave_order")])))
    assert state.trust == 0  # 3 - 3
    assert "frightened" in fake.seen[0][-1]["content"]


def test_classifier_failure_pauses_instead_of_letting_margaret_answer():
    from app.prompts import STEP_OUT_MESSAGE_UNCHECKED
    state = SessionState(session_id="s3")
    margaret = FakeMargaret(["Hello dear."])
    reply = run(run_turn(state, "Hello", margaret, FakeClassifier(fail_with="timeout")))
    assert reply == STEP_OUT_MESSAGE_UNCHECKED and margaret.seen == []
    assert state.status == "paused_for_support" and state.trust == config.START_TRUST
    assert state.step_outs[0].reason == "classifier_unavailable" and state.labels == []
    assert state.usage[0].outcome == "unavailable" and state.usage[0].error_type == "timeout"


def test_technical_pause_resumes_and_still_gets_feedback_at_the_end():
    from app.feedback import end_session
    from app.pipeline import resume
    from tests.fakes import FakeFeedbackWriter
    state = SessionState(session_id="s3d")
    run(run_turn(state, "Hello", FakeMargaret(["Hello."]), FakeClassifier()))
    run(run_turn(state, "Shall we?", FakeMargaret(["x"]), FakeClassifier(fail_with="timeout")))
    card = run(end_session(state, FakeFeedbackWriter(fail_with="timeout")))
    assert card.kind == "evidence_only" and card.student_turns == 1  # not "support_only"


def test_classifier_sees_recent_context_and_the_line_separately():
    state = SessionState(session_id="s4")
    for i in range(3):
        state.add_turn("student", f"student line {i}")
        state.add_turn("margaret", f"margaret line {i}")
    state.add_turn("student", "Come on, up you get.")
    text = classifier_input(state)
    context, _, line = text.partition("<student_line_to_label>")
    assert "Come on, up you get." in line and "Come on, up you get." not in context
    assert "margaret line 2" in context and "student line 0" not in context  # only the last 4


# ---- the agreement gate (24 Dec) ------------------------------------------------------------

def test_kindness_alone_stops_at_warming():
    from tests.fakes import labels
    state = SessionState(session_id="g1")
    kind = [labels("patient", "showed_interest_in_her", "acknowledged_feelings")] * 5
    margaret, classifier = FakeMargaret(["x"] * 5), FakeClassifier(kind)
    for i in range(5):
        run(run_turn(state, f"kind line {i}", margaret, classifier))
    assert state.trust == config.AGREEMENT_GATE_CAP == 8
    assert config.trust_band(state.trust)[0] == "warming"
    assert not state.labels[-1].agreement_open


def test_asking_about_the_wash_with_a_choice_opens_the_gate():
    from tests.fakes import labels
    state = SessionState(session_id="g2")
    script = [labels("patient", "showed_interest_in_her", "acknowledged_feelings")] * 3 + [
        labels("patient", "asked_about_wash", "offered_choice")]
    margaret, classifier = FakeMargaret(["x"] * 4), FakeClassifier(script)
    for i in range(4):
        run(run_turn(state, f"line {i}", margaret, classifier))
    assert state.trust == 10 and state.labels[-1].agreement_open  # 3 > 5 > 7 > 8 > 10


def test_gate_needs_consent_on_or_after_the_ask_not_before():
    from app.trust import agreement_open
    from tests.fakes import labels
    asked, consent = labels("neutral", "asked_about_wash"), labels("patient", "asked_permission")
    assert not agreement_open([consent, asked])      # permission to come in, then "shower now"
    assert agreement_open([consent, asked, consent])
    assert agreement_open([labels("patient", "asked_about_wash", "accepted_refusal")])
    assert not agreement_open([]) and not agreement_open([consent, consent])


def test_ordering_her_to_wash_does_not_open_the_gate():
    from app.trust import agreement_open
    from tests.fakes import labels
    assert not agreement_open([labels("forceful", "asked_about_wash", "gave_order")])


# ---- shamed_her label (24 Dec) --------------------------------------------------------------

def test_shaming_costs_as_much_as_a_threat_and_counts_against_dignity():
    from app.feedback import collect_evidence
    from app.trust import trust_delta
    from tests.fakes import labels
    assert config.BEHAVIOUR_POINTS["shamed_her"] == config.BEHAVIOUR_POINTS["threatened"] == -3
    assert trust_delta(labels("patient", "shamed_her")) == -2   # a sweet voice does not cancel it
    assert trust_delta(labels("forceful", "shamed_her", "threatened")) == -config.MAX_LOSS_PER_TURN
    state = SessionState(session_id="sh1")
    run(run_turn(state, "a shaming line", FakeMargaret(["x"]),
                 FakeClassifier([labels("neutral", "shamed_her")])))
    assert state.trust == 0
    assert collect_evidence(state)["dignity"].negatives == {"shamed_her": [1]}
