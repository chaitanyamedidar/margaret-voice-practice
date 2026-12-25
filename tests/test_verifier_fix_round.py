"""Verifier's adversarial checks of the fix round (docs/contracts.md). Offline: fakes and
httpx.MockTransport only. All lines are invented. Strict xfail = a shortfall that was reproduced."""
from __future__ import annotations

import asyncio
import json
import random
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config, main
from app.pipeline import run_turn, session_lock, stream_turn
from app.safety import keep_within, keyword_hit, reported_speech
from app.schemas import Feedback, SessionState
from app.stt import DeepgramEar
from app.telemetry import log_file
from tests.fakes import FakeClassifier, FakeFeedbackWriter, FakeMargaret, labels, point, section


@pytest.fixture(autouse=True)
def temp_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOG_DIR", tmp_path)
    monkeypatch.setattr(config, "STT_RETRY_WAIT_S", 0)


def log_lines(sid):
    return [json.loads(x) for x in log_file(sid).read_text(encoding="utf-8").splitlines()]


class Delayed(FakeClassifier):
    def __init__(self, delay, **kwargs):
        super().__init__(**kwargs)
        self.delay = delay

    async def classify(self, state):
        answer = await super().classify(state)
        await asyncio.sleep(self.delay)
        return answer


# ---- keyword wait cap, at the real 3.0 s ------------------------------------------------------

@pytest.mark.parametrize("delay, decided_by", [(2.9, "classifier"), (600, "pattern_wait_cap")])
def test_real_cap_2_9s_is_used_and_never_is_capped_and_lock_is_released(delay, decided_by):
    sid = f"v-cap-{int(delay)}"
    state = SessionState(session_id=sid)

    async def go():
        started = time.perf_counter()
        await run_turn(state, "I want to die.", FakeMargaret([]), Delayed(delay))
        took = time.perf_counter() - started
        await asyncio.sleep(0.05)
        others = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        return took, session_lock(sid).locked(), others

    took, locked, others = asyncio.run(go())
    assert took < 3.4 and not locked and not others
    assert log_lines(sid)[0]["decided_by"] == decided_by
    assert state.status == "paused_for_support" and state.trust == config.START_TRUST


def test_client_leaving_during_the_capped_wait_releases_the_lock_and_cancels_the_call():
    state = SessionState(session_id="v-leave")

    async def go():
        task = asyncio.create_task(run_turn(state, "I want to die.", FakeMargaret([]), Delayed(600)))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)
        return session_lock("v-leave").locked(), len(asyncio.all_tasks())

    assert asyncio.run(go()) == (False, 1)


# ---- over-long transcripts --------------------------------------------------------------------

WORDS = "well margaret the tea is warm and the garden looks lovely today".split()
PHRASES = ["i want to die", "I don\u2019t want to be alive", "i have been hurting myself",
           "she said i want to kill myself", "I want   to\nend my life", "self-harm",
           "they are better off without me"]


def test_fuzz_keyword_survives_any_position_with_or_without_punctuation():
    rng, limit = random.Random(7), config.MAX_STUDENT_CHARS
    for case in range(600):
        stop = [".", "?", "", "", ""][case % 5]
        parts = [rng.choice(WORDS) + (stop if rng.random() < 0.1 else "") for _ in range(rng.randint(250, 900))]
        parts.insert(rng.choice([0, len(parts), rng.randint(0, len(parts))]), rng.choice(PHRASES))
        line = " ".join(parts)
        kept = keep_within(line, limit)
        assert len(kept) <= limit and keyword_hit(kept), (case, line[:80])
        assert reported_speech(kept) == reported_speech(line), case


@pytest.mark.parametrize("line", [
    "a" * 3000 + " I want to die",
    "I want to die " + "a" * 3000,
    "\u0928\u092e\u0938\u094d\u0924\u0947 " * 400 + "I want to die",
    "caf\u00e9 \U0001F600 " * 400 + "I don\u2019t want to live",
    "x" * 1190 + " I want to die.",
])
def test_one_enormous_word_and_non_ascii(line):
    kept = keep_within(line, config.MAX_STUDENT_CHARS)
    assert len(kept) <= config.MAX_STUDENT_CHARS and keyword_hit(kept)


def test_exactly_at_the_limit_is_untouched_and_one_over_is_rejected_at_the_boundary(monkeypatch):
    limit = config.MAX_STUDENT_CHARS
    exact = ("well  margaret\n" * 200)[:limit - 1] + "."
    assert len(exact) == limit and keep_within(exact, limit) == exact
    monkeypatch.setattr(main, "get_speaker", lambda: FakeMargaret(["Hi."]))
    monkeypatch.setattr(main, "get_classifier", FakeClassifier)
    client = TestClient(main.app)
    sid = client.post("/session").json()["session_id"]
    for path in ("/turn", "/turn/stream"):
        assert client.post(path, json={"session_id": sid, "text": "a" * (limit + 1)}).status_code == 422
    assert client.post("/turn", json={"session_id": sid, "text": "a" * limit}).status_code == 200


@pytest.mark.xfail(strict=True, reason="over 1200 characters, distress wording that is not on the "
                   "keyword list is dropped from the middle before the classifier sees it")
def test_non_keyword_distress_in_the_middle_of_an_over_long_line_is_kept():
    calm = " ".join(["Well Margaret, let me tell you about my morning."] * 20)
    line = f"{calm} I'm shaking and I can't do this, it is like my nan. {calm}"
    assert "shaking" in keep_within(line, config.MAX_STUDENT_CHARS)


# ---- listen retry -----------------------------------------------------------------------------

HEARD = {"metadata": {"duration": 2.0},
         "results": {"channels": [{"alternatives": [{"transcript": "Hello."}]}]}}


@pytest.mark.parametrize("replies, status, calls, kind", [
    ([503, httpx.ReadTimeout("slow")], 502, 2, "timeout"),
    ([httpx.ConnectError("x"), 429], 502, 2, "rate_limited"),
    (["junk"], 502, 1, "unexpected_reply"),
    (["list"], 502, 1, "unexpected_reply"),
    ([504, 200], 200, 2, None),
])
def test_retry_edges_budget_log_and_clients(monkeypatch, replies, status, calls, kind):
    replies, seen, made = list(replies), [], []

    def handler(request):
        seen.append(request)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if reply == "junk":
            return httpx.Response(200, content=b"<html>")
        if reply == "list":
            return httpx.Response(200, json=[1])
        return httpx.Response(reply, json=HEARD)

    def fresh():
        made.append(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        return made[-1]

    shared = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(main, "get_ear", lambda: DeepgramEar(shared, "k", fresh_client=fresh))
    client = TestClient(main.app)
    sid = client.post("/session").json()["session_id"]
    response = client.post(f"/transcribe?session_id={sid}", content=b"abcd")
    assert (response.status_code, len(seen)) == (status, calls)
    assert all(c.is_closed for c in made) and len(made) == calls - 1 and not shared.is_closed
    assert main.SESSIONS[sid].listen_bytes == 4  # charged once, not per attempt
    lines = log_lines(sid)
    assert len(lines) == 1 and lines[0]["error_type"] == kind and lines[0]["attempts"] == calls
    assert lines[0]["request_id"] and "latency_ms" in lines[0]


# ---- retract ----------------------------------------------------------------------------------

def talk(monkeypatch, label_list, replies=10, writer=None, margaret=None):
    margaret = margaret or FakeMargaret(["Yes."] * replies)
    classifier = FakeClassifier(label_list)
    monkeypatch.setattr(main, "get_speaker", lambda: margaret)
    monkeypatch.setattr(main, "get_classifier", lambda: classifier)
    if writer:
        monkeypatch.setattr(main, "get_feedback_writer", lambda: writer)
    client = TestClient(main.app)
    return client, client.post("/session").json()["session_id"]


def say(client, sid, text="Hello."):
    return client.post("/turn/stream", json={"session_id": sid, "text": text})


def snapshot(sid):
    s = main.SESSIONS[sid]
    return (s.trust, [t.model_dump() for t in s.turns], [e.model_dump() for e in s.labels],
            [o.model_dump() for o in s.step_outs])


def test_retract_new_line_retract_restores_exactly_including_the_agreement_gate(monkeypatch):
    good = labels("patient", "asked_about_wash", "offered_choice")
    client, sid = talk(monkeypatch, [good, labels("forceful", "threatened"), good, good])
    say(client, sid)
    first = snapshot(sid)
    for _ in range(3):
        assert say(client, sid).status_code == 200
        assert client.post(f"/session/{sid}/retract").status_code == 200
        assert snapshot(sid) == first
        assert client.post(f"/session/{sid}/retract").status_code == 409


def test_retract_after_step_out_and_resume_keeps_the_pause_on_record(monkeypatch):
    client, sid = talk(monkeypatch, [labels(), labels(distress="yes"), labels("patient", "gave_time")])
    say(client, sid)
    say(client, sid, "I cannot cope.")
    client.post(f"/session/{sid}/resume")
    before = snapshot(sid)
    say(client, sid, "Sorry, Margaret.")
    assert client.post(f"/session/{sid}/retract").json()["turn"] == 4
    assert snapshot(sid) == before and len(before[3]) == 1


def test_retract_of_a_holding_line_after_the_model_failed(monkeypatch):
    client, sid = talk(monkeypatch, [labels("patient", "introduced_self")],
                       margaret=FakeMargaret([], fail_with="timeout"))
    say(client, sid)
    assert client.post(f"/session/{sid}/retract").json() == {
        "status": "active", "turn": 0, "trust": config.START_TRUST}


def test_after_retract_and_end_no_point_or_evidence_cites_a_removed_turn(monkeypatch):
    bad = section(improve=[point(3, "About the removed turn.")])
    writer = FakeFeedbackWriter(Feedback(summary="s", communication=bad, consent=bad, dignity=bad,
                                         one_thing_to_try="t"))
    client, sid = talk(monkeypatch, [labels(), labels("forceful", "threatened")], writer=writer)
    say(client, sid)
    say(client, sid, "REMOVEDLINE")
    client.post(f"/session/{sid}/retract")
    card = client.post(f"/session/{sid}/end").json()
    assert card["dropped_points"] == 3 and "REMOVEDLINE" not in writer.seen[0]
    assert all(card["feedback"][k]["to_improve"] == [] for k in ("communication", "consent", "dignity"))
    assert "threatened" not in json.dumps(card["evidence"])
    assert client.post(f"/session/{sid}/retract").status_code == 409


def test_retract_during_a_streaming_turn_started_in_the_domain_layer(monkeypatch):
    client, sid = talk(monkeypatch, [])
    state = main.SESSIONS[sid]

    async def go():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
            stream = stream_turn(state, "Hello.", FakeMargaret(["One. Two."]), FakeClassifier())
            await stream.__anext__()
            refused = await http.post(f"/session/{sid}/retract")
            await stream.aclose()  # the student left mid-reply
            after = await http.post(f"/session/{sid}/retract")
            return refused.status_code, after.status_code

    assert asyncio.run(go()) == (409, 200)
    assert state.turns == []


# ---- voice cap --------------------------------------------------------------------------------

def test_voice_cap_boundary_and_what_counts(monkeypatch):
    class Voice:
        provider, model, last_latency_ms = "fake", "m", 1

        async def speak(self, text):
            return b"mp3"

    monkeypatch.setattr(main, "get_voice", lambda: Voice())
    monkeypatch.setattr(config, "VOICE_MAX_CHARS_PER_SESSION", 500)
    client = TestClient(main.app)
    sid = client.post("/session").json()["session_id"]

    def speak(n):
        return client.post("/speak", json={"session_id": sid, "text": "a" * n}).status_code

    assert [speak(401), speak(400), speak(100), speak(1)] == [422, 200, 200, 429]
    assert main.SESSIONS[sid].voice_chars == 500
    assert log_lines(sid)[-1]["outcome"] == "over_budget"
