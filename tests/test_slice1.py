"""Slice 1 checks: the turn itself, memory, failure handling, logging. Offline."""
from __future__ import annotations

import asyncio
import json

import pytest

from app import config
from app.llm import build_messages
from app.pipeline import clean_reply, run_turn
from app.prompts import HOLDING_LINE
from app.schemas import CallRecord, SessionState
from app.telemetry import cost_usd, log_file
from tests.fakes import FakeClassifier, FakeMargaret


@pytest.fixture(autouse=True)
def temp_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOG_DIR", tmp_path)


def run(coro):
    return asyncio.run(coro)


def test_turn_adds_both_lines_and_returns_reply():
    state = SessionState(session_id="t1")
    reply = run(run_turn(state, "Hello Margaret", FakeMargaret(["Who are you, dear?"]),
                         FakeClassifier()))
    assert reply == "Who are you, dear?"
    assert [(t.n, t.speaker) for t in state.turns] == [(1, "student"), (2, "margaret")]


def test_whole_transcript_is_sent_every_turn():
    """Memory (M3): by turn 3 the model is shown everything said in turns 1 and 2."""
    state = SessionState(session_id="t2")
    fake, classifier = FakeMargaret(["Hello.", "No thank you.", "Priya, wasn't it?"]), FakeClassifier()
    run(run_turn(state, "My name is Priya.", fake, classifier))
    run(run_turn(state, "Would you like a shower?", fake, classifier))
    run(run_turn(state, "Do you remember my name?", fake, classifier))
    third = fake.seen[2]
    assert [m["content"] for m in third[:-1]] == [
        "My name is Priya.", "Hello.", "Would you like a shower?", "No thank you.",
        "Do you remember my name?",
    ]
    assert [m["role"] for m in third[:-1]] == ["user", "assistant", "user", "assistant", "user"]


def test_mood_note_is_last_and_follows_trust():
    state = SessionState(session_id="t3")
    state.add_turn("student", "Hello")
    assert build_messages(state)[-1]["role"] == "system"
    assert "wary" in build_messages(state)[-1]["content"]
    state.trust = 1
    assert "frightened" in build_messages(state)[-1]["content"]
    state.trust = 9
    assert "agrees" in build_messages(state)[-1]["content"]


def test_every_trust_value_has_a_band():
    assert [config.trust_band(t)[0] for t in range(11)] == (
        ["frightened"] * 3 + ["wary"] * 3 + ["warming"] * 3 + ["agrees"] * 2)


def test_model_failure_gives_holding_line_not_a_crash():
    state = SessionState(session_id="t4")
    reply = run(run_turn(state, "Hello", FakeMargaret([], fail_with="timeout"), FakeClassifier()))
    assert reply == HOLDING_LINE
    assert state.usage[-1].outcome == "fallback_line"
    assert state.usage[-1].error_type == "timeout"
    assert len(state.turns) == 2  # the student's line is kept


def test_two_log_lines_per_turn_sharing_a_request_id_without_speech_text():
    state = SessionState(session_id="t5")
    run(run_turn(state, "My secret is 12345", FakeMargaret(["Is it now."]), FakeClassifier(),
                 request_id="req1"))
    lines = log_file("t5").read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    assert [r["step"] for r in records] == ["classifier", "margaret"]
    assert {r["request_id"] for r in records} == {"req1"}
    assert {"model", "prompt_version", "latency_ms", "input_tokens", "outcome"} <= records[1].keys()
    assert {"tone", "behaviours", "trust_before", "trust_delta", "trust_after"} <= records[0].keys()
    assert all("12345" not in line and "Is it now" not in line for line in lines)


def test_stage_directions_are_removed_before_speech():
    assert clean_reply('*sighs* "I had one yesterday." (looks away)') == "I had one yesterday."


def test_cost_from_token_counts():
    record = CallRecord(step="margaret", model="claude-opus-5-6",
                        input_tokens=1_000_000, output_tokens=1_000_000)
    assert cost_usd("claude-opus-5-6", record) == 24.0


def test_http_round_trip_and_input_limits(monkeypatch):
    from fastapi.testclient import TestClient

    from app import main

    monkeypatch.setattr(main, "get_speaker", lambda: FakeMargaret(["Who's that?"]))
    monkeypatch.setattr(main, "get_classifier", lambda: FakeClassifier())
    client = TestClient(main.app)
    session_id = client.post("/session").json()["session_id"]
    body = client.post("/turn", json={"session_id": session_id, "text": "Hello"}).json()
    assert body["reply"] == "Who's that?" and body["turn"] == 2 and body["status"] == "active"
    assert body["trust"] == config.START_TRUST and body["wait_ms"] == 5  # 3 classifier + 2 first token
    assert client.post("/turn", json={"session_id": "nope", "text": "Hello"}).status_code == 404
    assert client.post("/turn", json={"session_id": session_id, "text": ""}).status_code == 422
    too_long = "a" * (config.MAX_STUDENT_CHARS + 1)
    assert client.post("/turn", json={"session_id": session_id, "text": too_long}).status_code == 422


def test_paused_session_refuses_turns():
    state = SessionState(session_id="t6", status="paused_for_support")
    with pytest.raises(ValueError):
        run(run_turn(state, "Hello", FakeMargaret(["Hi"]), FakeClassifier()))
