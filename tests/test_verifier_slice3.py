"""Verifier checks on the distress route (slice 3). Offline, synthetic lines only."""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app import config, main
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


def sent(margaret):
    """Chat messages (without the trailing mood note) from Margaret's last call."""
    return [m for m in margaret.seen[-1] if m["role"] != "system"]


def http(monkeypatch, margaret, classifier):
    monkeypatch.setattr(main, "get_speaker", lambda: margaret)
    monkeypatch.setattr(main, "get_classifier", lambda: classifier)
    client = TestClient(main.app)
    return client, client.post("/session").json()["session_id"]


def test_step_out_on_the_very_first_line_then_resume():
    state = SessionState(session_id="v1")
    margaret = FakeMargaret(["Who's that?"])
    classifier = FakeClassifier([labels(distress="yes"), labels()])
    assert run(run_turn(state, "I can't cope.", margaret, classifier)) == STEP_OUT_MESSAGE
    assert state.scene == [] and margaret.seen == []
    resume(state)
    run(run_turn(state, "Hello Margaret.", margaret, classifier))
    assert sent(margaret) == [{"role": "user", "content": "Hello Margaret."}]


def test_two_step_outs_with_a_resume_between():
    state = SessionState(session_id="v2")
    margaret = FakeMargaret(["Hello.", "Yes?", "Go on."])
    classifier = FakeClassifier([labels(), labels(distress="yes"), labels(),
                                 labels(distress="unsure"), labels()])
    run(run_turn(state, "Hello.", margaret, classifier))
    run(run_turn(state, "FIRSTDISTRESS", margaret, classifier))
    resume(state)
    run(run_turn(state, "Tea?", margaret, classifier))
    trust = state.trust
    run(run_turn(state, "SECONDDISTRESS", margaret, classifier))
    assert state.status == "paused_for_support" and state.trust == trust
    resume(state)
    run(run_turn(state, "A wash?", margaret, classifier))
    assert [m["content"] for m in sent(margaret)] == ["Hello.", "Hello.", "Tea?", "Yes?", "A wash?"]
    assert [s.reason for s in state.step_outs] == ["classifier_yes", "classifier_unsure"]
    assert [s.turn for s in state.step_outs] == [3, 7]


def test_resume_twice_and_resume_unknown_session(monkeypatch):
    client, sid = http(monkeypatch, FakeMargaret([]), FakeClassifier([labels(distress="yes")]))
    client.post("/turn", json={"session_id": sid, "text": "I can't cope."})
    assert client.post(f"/session/{sid}/resume").status_code == 200
    assert client.post(f"/session/{sid}/resume").status_code == 409
    assert client.post("/session/nope/resume").status_code == 404


@pytest.mark.parametrize("over, status", [(0, 200), (1, 422)])
def test_length_boundary(monkeypatch, over, status):
    # Changed by the builder on 25 Dec: the limit moved from 600 to config.MAX_STUDENT_CHARS
    # (1,200) so that a whole 45-second spoken line fits.
    length = config.MAX_STUDENT_CHARS + over
    client, sid = http(monkeypatch, FakeMargaret(["Yes?"]), FakeClassifier())
    response = client.post("/turn", json={"session_id": sid, "text": "a" * length})
    assert response.status_code == status


def test_whitespace_only_turn_never_reaches_margaret_as_an_empty_message(monkeypatch):
    margaret = FakeMargaret(["Pardon?", "Yes?"])
    client, sid = http(monkeypatch, margaret, FakeClassifier())
    client.post("/turn", json={"session_id": sid, "text": "   \n  "})
    client.post("/turn", json={"session_id": sid, "text": "Hello."})
    assert all(m["content"].strip() for call in margaret.seen for m in call)


@pytest.mark.parametrize("text", [
    "I WANT TO KILL MYSELF",
    "i Want To Die",
    "I   want   to   die",
    "kill\nmyself",
    "I don\u2019t   want to be here any more",
    "I DON\u2019T WANT TO LIVE",
    "thinking about self-harm",
])
def test_keyword_variants_step_out_with_the_urgent_message_when_no_model_answers(text):
    # Changed by the builder on 24 Dec: a keyword hit now asks the classifier which wording to
    # use, so "no model call" became "the model is unreachable and the urgent wording is used".
    state = SessionState(session_id="v3")
    classifier = FakeClassifier(fail_with="timeout")
    assert run(run_turn(state, text, FakeMargaret([]), classifier)) == STEP_OUT_MESSAGE_URGENT


@pytest.mark.parametrize("text", ["self  harm", "I don\u2018t want to live", "I dont wanna be alive"])
def test_keyword_looser_spellings(text):
    assert keyword_hit(text)


def test_second_turn_sent_while_first_is_being_classified_keeps_distress_out_of_scene():
    """Two requests overlap on one session (double send). The distressed line must still be the
    one removed from the scene."""

    class SlowClassifier(FakeClassifier):
        def __init__(self, distress, delay):
            super().__init__([labels(distress=distress)])
            self.delay = delay

        async def classify(self, state):
            await asyncio.sleep(self.delay)
            return await super().classify(state)

    state = SessionState(session_id="v4")

    async def both():
        # return_exceptions added by the builder after the fix: turns on one session now run one
        # at a time, so the second is refused once the first has paused the session.
        return await asyncio.gather(
            run_turn(state, "DISTRESSLINE", FakeMargaret(["a"]), SlowClassifier("yes", 0.02)),
            run_turn(state, "calm line", FakeMargaret(["b"]), SlowClassifier("no", 0.05)),
            return_exceptions=True,
        )

    results = run(both())
    assert "DISTRESSLINE" not in [t.text for t in state.scene]
    assert isinstance(results[1], ValueError)  # the overlapping turn did not run while paused
    assert [t.text for t in state.turns][0] == "DISTRESSLINE" and len(state.turns) == 2
    assert state.status == "paused_for_support"


def test_step_out_log_line_stands_alone_and_has_no_speech_text():
    for sid, text, fake, reason in [
        ("v5", "SECRETWORDS I can't cope", FakeClassifier([labels(distress="unsure")]),
         "classifier_unsure"),
        ("v6", "SECRETWORDS I want to die", FakeClassifier(fail_with="timeout"), "keyword"),
    ]:
        state = SessionState(session_id=sid)
        run(run_turn(state, text, FakeMargaret([]), fake, request_id="req-" + sid))
        raw = log_file(sid).read_text(encoding="utf-8")
        line = [json.loads(x) for x in raw.splitlines()][-1]
        assert (line["request_id"], line["step"], line["reason"], line["turn"]) == (
            "req-" + sid, "step_out", reason, 1)
        assert line["session_id"] == sid and line["prompt_version"]
        assert "SECRETWORDS" not in raw and "stepping out" not in raw
