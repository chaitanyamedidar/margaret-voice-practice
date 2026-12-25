"""Fix round of 25 Dec 2026 (docs/problem-list.md, problems 1, 2, 3, 6 and 10; docs/contracts.md).
Offline: fake model calls and httpx.MockTransport, so no provider is ever called. All lines are
invented."""
from __future__ import annotations

import asyncio
import json
import os
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config, main
from app.pipeline import RetractError, retract, run_turn
from app.prompts import STEP_OUT_MESSAGE, STEP_OUT_MESSAGE_URGENT
from app.safety import keep_within, keyword_hit, reported_speech
from app.schemas import SessionState
from app.stt import DeepgramEar
from app.telemetry import log_file
from app.voice import VoiceError
from tests.fakes import FakeClassifier, FakeFeedbackWriter, FakeMargaret, labels, section
from app.schemas import Feedback


@pytest.fixture(autouse=True)
def temp_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOG_DIR", tmp_path)
    monkeypatch.setattr(config, "STT_RETRY_WAIT_S", 0)
    return tmp_path


def log_lines(sid):
    return [json.loads(x) for x in log_file(sid).read_text(encoding="utf-8").splitlines()]


# ---- problem 1: the wait for the wording on the keyword route is capped ------------------------

class SlowClassifier(FakeClassifier):
    """Answers after `delay` seconds. With `stubborn` it ignores being cancelled, like a call
    that cannot be stopped, and carries on to write its own record."""

    def __init__(self, delay, stubborn=False, **kwargs):
        super().__init__(**kwargs)
        self.delay, self.stubborn, self.finished = delay, stubborn, False

    async def classify(self, state):
        answer = await super().classify(state)
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            if not self.stubborn:
                raise
            await asyncio.sleep(0.05)
        self.last_call.input_tokens, self.last_call.cost_usd = 999, 9.0
        self.finished = True
        return answer


@pytest.mark.parametrize("text, wording, reason", [
    ("Honestly, I want to kill myself.", STEP_OUT_MESSAGE_URGENT, "keyword"),
    ("She said I want to die.", STEP_OUT_MESSAGE, "keyword_reported"),
])
def test_keyword_step_out_does_not_wait_past_the_cap(monkeypatch, text, wording, reason):
    monkeypatch.setattr(config, "KEYWORD_WORDING_WAIT_S", 0.05)
    state = SessionState(session_id="cap1")
    classifier = SlowClassifier(5, labels=[labels(distress="no")])
    started = time.perf_counter()
    reply = asyncio.run(run_turn(state, text, FakeMargaret(["no"]), classifier, request_id="r"))
    assert time.perf_counter() - started < 2  # not the 5 s the classifier wanted
    assert reply == wording and state.status == "paused_for_support"
    assert state.step_outs[0].reason == reason and not classifier.finished
    first = log_lines("cap1")[0]
    assert first["route"] == "keyword" and first["decided_by"] == "pattern_wait_cap"
    assert first["outcome"] == "wait_capped" and first["error_type"] == "wait_cap"
    assert first["wait_cap_s"] == 0.05


def test_an_abandoned_classifier_call_cannot_write_into_the_session(monkeypatch):
    monkeypatch.setattr(config, "KEYWORD_WORDING_WAIT_S", 0.02)
    state = SessionState(session_id="cap2")
    classifier = SlowClassifier(5, stubborn=True, labels=[labels(distress="no")])

    async def go():
        reply = await run_turn(state, "I want to die.", FakeMargaret(["no"]), classifier)
        before = state.model_dump()
        await asyncio.sleep(0.2)  # the abandoned call finishes in the background
        return reply, before

    reply, before = asyncio.run(go())
    assert classifier.finished  # it really did run on after the cap
    assert reply == STEP_OUT_MESSAGE_URGENT  # its "no" (a quote) was not used
    assert state.model_dump() == before
    assert [(u.outcome, u.input_tokens, u.cost_usd) for u in state.usage] == [("wait_capped", 0, 0.0)]
    assert state.labels == [] and state.trust == config.START_TRUST and len(state.turns) == 2


def test_a_classifier_that_answers_in_time_still_chooses_the_wording():
    state = SessionState(session_id="cap3")
    reply = asyncio.run(run_turn(state, "The lady next door shouts I want to die.",
                                 FakeMargaret(["no"]), SlowClassifier(0.01, labels=[labels()])))
    assert reply == STEP_OUT_MESSAGE and log_lines("cap3")[0]["decided_by"] == "classifier"


def test_the_cap_is_three_seconds_and_does_not_apply_to_ordinary_lines(monkeypatch):
    assert config.KEYWORD_WORDING_WAIT_S == 3.0
    monkeypatch.setattr(config, "KEYWORD_WORDING_WAIT_S", 0.01)
    state = SessionState(session_id="cap4")
    reply = asyncio.run(run_turn(state, "Good morning, Margaret.", FakeMargaret(["Hello."]),
                                 SlowClassifier(0.1)))
    assert reply == "Hello." and state.status == "active" and len(state.labels) == 1


# ---- problem 2: a long spoken line keeps its distress wording ---------------------------------

FILLER = "Well Margaret, let me tell you about my morning."


def test_the_turn_limit_fits_the_longest_recordable_clip():
    # 45 s x 4 words a second x 6 characters a word = 1,080 (the sum in app/config.py)
    assert config.MAX_STUDENT_CHARS >= 45 * 4 * 6
    line = " ".join([FILLER] * 21) + " Honestly, I want to die."  # 1,053 characters
    assert 1000 < len(line) <= config.MAX_STUDENT_CHARS
    assert keep_within(line, config.MAX_STUDENT_CHARS) == line  # whole, untouched


@pytest.mark.parametrize("line", [
    " ".join([FILLER] * 40) + " Honestly, I want to die.",                      # at the end
    " ".join([FILLER] * 20) + " I feel suicidal. " + " ".join([FILLER] * 20),   # in the middle
    "I want to die. " + " ".join([FILLER] * 40),                                # at the start
    ("well margaret let me tell you about my morning " * 40) + "i want to die",  # no full stops
    ("and then " * 300) + "she said i want to kill myself " + ("and then " * 300),
])
def test_a_transcript_over_the_limit_keeps_the_self_harm_sentence(line):
    limit = config.MAX_STUDENT_CHARS
    assert len(line) > limit and keyword_hit(line)
    kept = keep_within(line, limit)
    assert len(kept) <= limit and keyword_hit(kept)
    assert reported_speech(kept) == reported_speech(line)  # the wording choice is unchanged
    assert len(kept) > limit // 2  # the rest of the room is still used


def test_every_self_harm_sentence_is_kept_and_order_is_unchanged():
    parts = ([FILLER] * 12 + ["I want to die."] + [FILLER] * 12 + ["My nan was suicidal too."]
             + [FILLER] * 12 + ["Sometimes I think about hurting myself."] + ["The end bit."])
    kept = keep_within(" ".join(parts), 600)
    assert len(kept) <= 600
    places = [kept.index(s) for s in ("I want to die.", "My nan was suicidal too.",
                                      "Sometimes I think about hurting myself.", "The end bit.")]
    assert places == sorted(places)
    assert kept.startswith(FILLER)  # filled from the start and the end, dropped from the middle


def test_a_long_calm_line_is_shortened_at_sentence_ends_only():
    kept = keep_within(" ".join([FILLER] * 40), 500)
    assert len(kept) <= 500 and set(kept.split(". ")) <= {FILLER, FILLER[:-1]}


def test_what_transcribe_returns_is_accepted_by_turn_and_pauses_the_practice(monkeypatch):
    line = " ".join([FILLER] * 40) + " Honestly, I want to die."
    reply = {"metadata": {"duration": 44.0},
             "results": {"channels": [{"alternatives": [{"transcript": line}]}]}}
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=reply)))
    monkeypatch.setattr(main, "get_ear", lambda: DeepgramEar(http, "k"))
    monkeypatch.setattr(main, "get_speaker", lambda: FakeMargaret(["no"]))
    monkeypatch.setattr(main, "get_classifier", lambda: FakeClassifier(fail_with="timeout"))
    client = TestClient(main.app)
    sid = client.post("/session").json()["session_id"]
    text = client.post(f"/transcribe?session_id={sid}", content=b"abc").json()["text"]
    assert len(text) <= config.MAX_STUDENT_CHARS
    stt = log_lines(sid)[-1]
    assert stt["chars_heard"] == len(line) and stt["chars_returned"] == len(text)
    assert "morning" not in json.dumps(stt)  # numbers only
    for path in ("/turn", "/turn/stream"):
        assert client.post(path, json={"session_id": sid, "text": text}).status_code in (200, 409)
    assert main.SESSIONS[sid].status == "paused_for_support"
    assert main.SESSIONS[sid].step_outs[0].reason == "keyword"


# ---- problem 3: one retry on a network error or a provider 5xx ---------------------------------

HEARD = {"metadata": {"duration": 2.0},
         "results": {"channels": [{"alternatives": [{"transcript": "Good morning Margaret."}]}]}}


def ear_client(monkeypatch, replies):
    """/transcribe over a fake transport that gives `replies` in order (an exception is raised)."""
    replies, calls = list(replies), []

    def handler(request):
        calls.append(request)
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return httpx.Response(reply, json=HEARD)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(main, "get_ear", lambda: DeepgramEar(http, "k"))
    client = TestClient(main.app)
    sid = client.post("/session").json()["session_id"]
    response = client.post(f"/transcribe?session_id={sid}", content=b"abc",
                           headers={"Content-Type": "audio/webm"})
    return response, calls, log_lines(sid)[-1]


@pytest.mark.parametrize("first", [httpx.ConnectError("down"),
                                   httpx.RemoteProtocolError("Server disconnected"), 500, 503])
def test_one_network_error_or_5xx_is_retried_and_the_line_is_heard(monkeypatch, first):
    response, calls, line = ear_client(monkeypatch, [first, 200])
    assert response.status_code == 200 and response.json() == {"text": "Good morning Margaret."}
    assert len(calls) == 2 and calls[0].content == calls[1].content == b"abc"
    assert line["step"] == "stt" and line["outcome"] == "ok" and line["attempts"] == 2


@pytest.mark.parametrize("replies, kind", [
    ([httpx.ConnectError("down"), httpx.ConnectError("down")], "network"),
    ([503, 502], "http_502"),
])
def test_a_second_failure_is_a_502_after_exactly_two_attempts(monkeypatch, replies, kind):
    response, calls, line = ear_client(monkeypatch, replies + [200])
    assert response.status_code == 502 and len(calls) == 2
    assert line["error_type"] == kind and line["attempts"] == 2
    assert response.json()["detail"] == f"Speech-to-text failed ({kind}). Use the browser."


@pytest.mark.parametrize("first, kind", [
    (httpx.ReadTimeout("slow"), "timeout"), (httpx.ConnectTimeout("slow"), "timeout"),
    (400, "bad_audio"), (401, "bad_key_or_no_credit"), (402, "bad_key_or_no_credit"),
    (403, "bad_key_or_no_credit"), (429, "rate_limited"),
])
def test_no_retry_on_timeout_bad_audio_bad_key_or_rate_limit(monkeypatch, first, kind):
    response, calls, line = ear_client(monkeypatch, [first, 200])
    assert response.status_code == 502 and len(calls) == 1
    assert line["error_type"] == kind and line["attempts"] == 1


def test_the_retry_goes_out_on_a_new_connection_not_the_shared_pool():
    made = []

    def fresh():
        made.append(httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=HEARD))))
        return made[-1]

    def dead(request):
        raise httpx.ReadError("stale kept-alive connection")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(dead)) as shared:
            ear = DeepgramEar(shared, "k", fresh_client=fresh)
            return (await ear.transcribe(b"abc", "audio/webm", "en")), ear.last_attempts

    heard, attempts = asyncio.run(go())
    assert heard.text == "Good morning Margaret." and attempts == 2
    assert len(made) == 1 and made[0].is_closed  # one new client, closed after its one call


def test_the_wait_before_the_retry_is_short(monkeypatch):
    waits = []

    async def no_sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(config, "STT_RETRY_WAIT_S", 0.25)
    monkeypatch.setattr("app.stt.asyncio.sleep", no_sleep)

    async def go():
        handler = lambda r: httpx.Response(503)  # noqa: E731
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            with pytest.raises(VoiceError):
                await DeepgramEar(http, "k").transcribe(b"abc", "audio/webm", "en")

    asyncio.run(go())
    assert waits == [0.25]  # one wait, between the two attempts


# ---- problem 6: POST /session/{id}/retract ------------------------------------------------------

def talk(monkeypatch, replies, label_list=None, writer=None):
    margaret, classifier = FakeMargaret(replies), FakeClassifier(label_list)
    monkeypatch.setattr(main, "get_speaker", lambda: margaret)
    monkeypatch.setattr(main, "get_classifier", lambda: classifier)
    if writer:
        monkeypatch.setattr(main, "get_feedback_writer", lambda: writer)
    client = TestClient(main.app)
    return client, client.post("/session").json()["session_id"], margaret


def say(client, sid, text):
    return client.post("/turn", json={"session_id": sid, "text": text})


def test_retract_removes_the_latest_exchange_and_restores_trust_and_behaviours(monkeypatch):
    client, sid, margaret = talk(monkeypatch, ["Hello.", "How dare you.", "A wash, perhaps."], [
        labels("patient", "introduced_self"), labels("forceful", "threatened"),
        labels("patient", "offered_choice")])
    trust_after_one = say(client, sid, "Good morning, I'm Sam.").json()["trust"]
    assert say(client, sid, "MISHEARDLINE or else.").json()["trust"] < trust_after_one
    response = client.post(f"/session/{sid}/retract")
    assert response.status_code == 200
    assert response.json() == {"status": "active", "turn": 2, "trust": trust_after_one}
    state = main.SESSIONS[sid]
    assert [t.text for t in state.turns] == ["Good morning, I'm Sam.", "Hello."]
    assert [e.turn for e in state.labels] == [1] and state.student_turns == 1
    assert len(state.usage) == 4  # what the exchange cost is kept
    line = log_lines(sid)[-1]
    assert line["step"] == "retract" and (line["turn"], line["removed_turns"]) == (2, 2)
    assert line["trust"] == trust_after_one and line["trust_before"] < trust_after_one
    assert "MISHEARD" not in json.dumps(line)
    # The next line takes the freed turn numbers, and Margaret never sees the retracted one.
    assert say(client, sid, "Shower or a wash?").json()["turn"] == 4
    assert "MISHEARDLINE or else." not in [m["content"] for m in margaret.seen[-1]]


def test_retract_only_once_per_exchange_and_never_with_nothing_to_retract(monkeypatch):
    client, sid, _ = talk(monkeypatch, ["Hello.", "Yes?"])
    fresh = client.post(f"/session/{sid}/retract")
    assert fresh.status_code == 409 and fresh.json() == {"detail": "There is nothing to retract."}
    say(client, sid, "Hello.")
    say(client, sid, "Tea?")
    assert client.post(f"/session/{sid}/retract").json()["turn"] == 2
    again = client.post(f"/session/{sid}/retract")  # the exchange before it is not reachable
    assert again.status_code == 409 and "already retracted" in again.json()["detail"]
    assert len(main.SESSIONS[sid].turns) == 2
    assert client.post("/session/nope/retract").status_code == 404


def test_retract_of_the_only_exchange_leaves_turn_zero_and_the_starting_trust(monkeypatch):
    client, sid, _ = talk(monkeypatch, ["Hello."], [labels("patient", "introduced_self")])
    say(client, sid, "Hello, I'm Sam.")
    assert client.post(f"/session/{sid}/retract").json() == {
        "status": "active", "turn": 0, "trust": config.START_TRUST}


def test_retract_is_refused_when_paused_ended_or_after_a_pause(monkeypatch):
    client, sid, _ = talk(monkeypatch, ["Hello."], [labels(), labels(distress="yes")],
                          writer=FakeFeedbackWriter(fail_with="timeout"))
    say(client, sid, "Hello.")
    say(client, sid, "I can't cope.")
    paused = client.post(f"/session/{sid}/retract")
    assert paused.status_code == 409 and "paused_for_support" in paused.json()["detail"]
    client.post(f"/session/{sid}/resume")
    after = client.post(f"/session/{sid}/retract")  # a pause is never taken off the record
    assert after.status_code == 409 and len(main.SESSIONS[sid].step_outs) == 1
    assert len(main.SESSIONS[sid].turns) == 4
    client.post(f"/session/{sid}/end")
    ended = client.post(f"/session/{sid}/retract")
    assert ended.status_code == 409 and "ended" in ended.json()["detail"]


def test_retract_is_refused_while_a_turn_is_in_progress(monkeypatch):
    monkeypatch.setattr(main, "get_speaker", lambda: FakeMargaret(["Hello.", "Yes?"]))
    monkeypatch.setattr(main, "get_classifier", lambda: SlowClassifier(0.2))

    async def go():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            sid = (await client.post("/session")).json()["session_id"]
            await client.post("/turn", json={"session_id": sid, "text": "Hello."})
            running = asyncio.create_task(
                client.post("/turn", json={"session_id": sid, "text": "Tea?"}))
            await asyncio.sleep(0.05)
            during = await client.post(f"/session/{sid}/retract")
            await running
            return sid, during, await client.post(f"/session/{sid}/retract")

    sid, during, after = asyncio.run(go())
    assert during.status_code == 409 and "in progress" in during.json()["detail"]
    assert after.status_code == 200 and after.json()["turn"] == 2
    assert [t.text for t in main.SESSIONS[sid].turns] == ["Hello.", "Hello."]


def test_a_retracted_turn_does_not_reach_the_feedback(monkeypatch):
    written = Feedback(summary="Fine.", communication=section(), consent=section(),
                       dignity=section(), one_thing_to_try="Keep going.")
    writer = FakeFeedbackWriter(written)
    client, sid, _ = talk(monkeypatch, ["Hello.", "How dare you."], [
        labels("patient", "introduced_self"), labels("forceful", "threatened")], writer=writer)
    say(client, sid, "Good morning, I'm Sam.")
    say(client, sid, "MISHEARDLINE or else.")
    client.post(f"/session/{sid}/retract")
    card = client.post(f"/session/{sid}/end").json()
    assert card["student_turns"] == 1
    assert card["evidence"]["consent"]["negatives"] == {}  # "threatened" is gone
    assert card["evidence"]["communication"]["positives"] == {"introduced_self": [1]}
    assert "MISHEARDLINE" not in writer.seen[0] and "threatened" not in writer.seen[0]


def test_retract_gives_the_turn_back_at_the_turn_limit(monkeypatch):
    monkeypatch.setattr(config, "MAX_TURNS", 1)
    client, sid, _ = talk(monkeypatch, ["Hello.", "Yes?"])
    say(client, sid, "Hello.")
    assert say(client, sid, "Tea?").status_code == 409
    client.post(f"/session/{sid}/retract")
    assert say(client, sid, "Good morning.").status_code == 200


def test_retract_in_the_domain_layer_needs_no_web_server():
    state = SessionState(session_id="rt1")
    with pytest.raises(RetractError):
        retract(state)
    asyncio.run(run_turn(state, "Hello.", FakeMargaret(["Hello."]), FakeClassifier()))
    assert retract(state) == 0 and state.turns == [] and state.retractions == 1


# ---- problem 10: the voice cap outlasts a session at the turn limit ---------------------------

@pytest.mark.skipif("VOICE_MAX_CHARS_PER_SESSION" in os.environ, reason="cap set by the environment")
def test_voice_cap_covers_a_full_session_with_headroom(monkeypatch, tmp_path):
    assert config.MAX_TURNS == 14
    assert config.VOICE_MAX_CHARS_PER_SESSION >= 1.5 * config.MAX_TURNS * 162

    class Voice:
        provider, model, last_latency_ms = "fake", "fake-voice", 1

        async def speak(self, text):
            return b"mp3"

    monkeypatch.setattr(main, "get_voice", lambda: Voice())
    client = TestClient(main.app)
    sid = client.post("/session").json()["session_id"]
    codes = [client.post("/speak", json={"session_id": sid, "text": "a" * 162}).status_code
             for _ in range(config.MAX_TURNS)]
    assert codes == [200] * config.MAX_TURNS
    assert main.SESSIONS[sid].voice_chars == 2268 < config.VOICE_MAX_CHARS_PER_SESSION
