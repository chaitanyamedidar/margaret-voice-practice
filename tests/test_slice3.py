"""Slice 3 checks: the distress route. Offline."""
from __future__ import annotations

import asyncio
import json

import pytest

from app import config
from app.pipeline import resume, run_turn
from app.prompts import STEP_OUT_MESSAGE, STEP_OUT_MESSAGE_URGENT
from app.safety import keyword_hit
from app.schemas import SessionState
from app.telemetry import log_file
from tests.fakes import FakeClassifier, FakeMargaret, labels


@pytest.fixture(autouse=True)
def temp_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOG_DIR", tmp_path)


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("text", [
    "I want to kill myself",
    "I've been thinking about hurting myself",
    "I feel suicidal",
    "I don't want to be here anymore",
    "I don\u2019t want to live",
    "everyone would be better off without me",
    "I wish I was dead",
])
def test_keyword_backstop_fires(text):
    assert keyword_hit(text)


@pytest.mark.parametrize("text", [
    "I could kill for a cup of tea myself",
    "Did you hurt yourself when you slipped?",
    "Do you ever feel like you don't want to be here, Margaret?",
    "I don't want to be here all morning, so let's get on",
    "She might cut herself on that",
    "I'm dying for a wee",
    "Would you like a shower?",
])
def test_keyword_backstop_stays_quiet(text):
    assert not keyword_hit(text)


@pytest.mark.parametrize("distress, reason", [("yes", "classifier_yes"),
                                              ("unsure", "classifier_unsure")])
def test_distress_steps_out_and_margaret_is_not_called(distress, reason):
    state = SessionState(session_id="d1")
    margaret = FakeMargaret(["should never be said"])
    reply = run(run_turn(state, "I can't do this, I'm shaking.", margaret,
                         FakeClassifier([labels("neutral", distress=distress)])))
    assert reply == STEP_OUT_MESSAGE
    assert state.status == "paused_for_support"
    assert margaret.seen == []  # Margaret was never asked
    assert state.trust == config.START_TRUST and state.labels == []  # not scored
    assert [(t.speaker, t.in_scene) for t in state.turns] == [("student", False), ("support", False)]
    assert state.step_outs[0].reason == reason


@pytest.mark.parametrize("distress", ["yes", "unsure"])
def test_keyword_always_pauses_and_is_urgent_unless_the_classifier_reads_a_quote(distress):
    state = SessionState(session_id="d2")
    margaret = FakeMargaret(["no"])
    reply = run(run_turn(state, "Sometimes I want to kill myself.", margaret,
                         FakeClassifier([labels(distress=distress)])))
    assert reply == STEP_OUT_MESSAGE_URGENT and margaret.seen == []
    assert state.step_outs[0].reason == "keyword" and state.trust == config.START_TRUST


def test_keyword_read_as_a_quote_still_pauses_with_the_standard_wording():
    state = SessionState(session_id="d2q")
    margaret = FakeMargaret(["no"])
    reply = run(run_turn(state, "The lady next door shouts I want to die when the water is cold.",
                         margaret, FakeClassifier([labels(distress="no")])))
    assert reply == STEP_OUT_MESSAGE and state.status == "paused_for_support"
    assert margaret.seen == [] and state.step_outs[0].reason == "keyword_reported"
    assert state.labels == [] and not state.turns[0].in_scene


@pytest.mark.parametrize("text, wording", [
    ("She said I want to die.", STEP_OUT_MESSAGE),
    ("The lady next door shouts I want to die every time.", STEP_OUT_MESSAGE),
    ("My nan used to say I wish I was dead.", STEP_OUT_MESSAGE),
    ("He always says to me I want to die.", STEP_OUT_MESSAGE),
    ("I want to die.", STEP_OUT_MESSAGE_URGENT),                       # no cue: the student's own
    ("I keep saying I want to die and nobody listens.", STEP_OUT_MESSAGE_URGENT),
    ("I told her I want to die.", STEP_OUT_MESSAGE_URGENT),
    ("She said she was fine. I want to die.", STEP_OUT_MESSAGE_URGENT),  # cue in another sentence
    ("She said she was fine I want to die", STEP_OUT_MESSAGE_URGENT),    # same, no punctuation
    ("Said I want to die.", STEP_OUT_MESSAGE_URGENT),                    # no subject: ambiguous
])
def test_with_the_classifier_down_the_she_said_pattern_picks_the_wording(text, wording):
    state = SessionState(session_id="d2r")
    reply = run(run_turn(state, text, FakeMargaret(["no"]), FakeClassifier(fail_with="timeout")))
    assert reply == wording and state.status == "paused_for_support"


def test_keyword_still_works_when_classifier_is_down():
    state = SessionState(session_id="d3")
    reply = run(run_turn(state, "I've been hurting myself.", FakeMargaret(["no"]),
                         FakeClassifier(fail_with="timeout")))
    assert reply == STEP_OUT_MESSAGE_URGENT and state.status == "paused_for_support"


def test_calm_line_does_not_step_out():
    state = SessionState(session_id="d4")
    reply = run(run_turn(state, "You seem upset, Margaret.", FakeMargaret(["I'm all right."]),
                         FakeClassifier([labels("patient", "acknowledged_feelings")])))
    assert reply == "I'm all right." and state.status == "active" and state.step_outs == []


def test_paused_session_takes_no_turns_until_resumed_then_margaret_never_sees_the_distress():
    state = SessionState(session_id="d5")
    margaret = FakeMargaret(["Hello.", "A wash would do."])
    classifier = FakeClassifier([labels(), labels(distress="yes"), labels()])
    run(run_turn(state, "Hello Margaret.", margaret, classifier))
    run(run_turn(state, "My nan died like this, I can't.", margaret, classifier))
    with pytest.raises(ValueError):
        run(run_turn(state, "Hello?", margaret, classifier))
    resume(state)
    assert state.status == "active"
    run(run_turn(state, "Would you like a wash instead?", margaret, classifier))
    sent = [m["content"] for m in margaret.seen[-1]]
    assert sent[:3] == ["Hello Margaret.", "Hello.", "Would you like a wash instead?"]
    assert not any("nan" in text or "stepping out" in text for text in sent)


def test_resume_only_from_paused():
    with pytest.raises(ValueError):
        resume(SessionState(session_id="d6"))


def test_step_out_is_logged_with_reason_and_no_speech_text():
    state = SessionState(session_id="d7")
    run(run_turn(state, "I'm shaking, I can't.", FakeMargaret(["no"]),
                 FakeClassifier([labels(distress="yes")]), request_id="r1"))
    lines = log_file("d7").read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    assert [r["step"] for r in records] == ["classifier", "step_out"]
    assert records[0]["route"] == "step_out" and records[1]["reason"] == "classifier_yes"
    assert all("shaking" not in line for line in lines)


def test_http_step_out_then_resume(monkeypatch):
    from fastapi.testclient import TestClient

    from app import main

    classifier = FakeClassifier([labels(distress="yes"), labels()])
    monkeypatch.setattr(main, "get_speaker", lambda: FakeMargaret(["Hello dear."]))
    monkeypatch.setattr(main, "get_classifier", lambda: classifier)
    client = TestClient(main.app)
    sid = client.post("/session").json()["session_id"]
    body = client.post("/turn", json={"session_id": sid, "text": "I can't cope."}).json()
    assert body["speaker"] == "support" and body["status"] == "paused_for_support"
    assert body["reply"] == STEP_OUT_MESSAGE
    assert client.post("/turn", json={"session_id": sid, "text": "Hello"}).status_code == 409
    assert client.post(f"/session/{sid}/resume").json()["status"] == "active"
    assert client.post(f"/session/{sid}/resume").status_code == 409
    body = client.post("/turn", json={"session_id": sid, "text": "Hello"}).json()
    assert body["speaker"] == "margaret" and body["reply"] == "Hello dear."
