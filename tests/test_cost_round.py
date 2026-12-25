"""Contract sections 5 and 6 (backend): the session cost on the end response, /turn refusing a
session that is not active with 409, and the end message when the student did say something.

Offline: the model calls, the ear and the voice are fakes. No provider is ever called."""
import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config, main
from app.cost import listen_usd, session_cost, voice_usd
from app.feedback import (NOT_CHECKED, NOTHING_TO_REVIEW, SUPPORT_ONLY, TOO_SHORT, end_session,
                          no_feedback_message)
from app.pipeline import resume, retract, run_turn, session_lock
from app.prompts import STEP_OUT_MESSAGE, STEP_OUT_MESSAGE_UNCHECKED
from app.schemas import CallRecord, SessionCost, SessionState
from app.stt import Heard
from app.voice import VoiceError
from tests.fakes import (FakeClassifier, FakeFeedbackWriter, FakeMargaret, labels, section)
from app.schemas import Feedback

COST_FIELDS = {"claude_usd", "listen_usd", "voice_usd", "total_usd", "listen_seconds",
               "voice_chars", "listen_provider", "voice_provider"}


@pytest.fixture(autouse=True)
def temp_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOG_DIR", tmp_path)
    monkeypatch.setattr(config, "VOICE_CACHE_DIR", tmp_path / "voice_cache")
    return tmp_path


@pytest.fixture
def prices(monkeypatch):
    """Made-up prices, so the sums are checked whatever the real figures are set to."""
    monkeypatch.setattr(config, "LISTEN_USD_PER_MINUTE",
                        {"deepgram": 0.006, "elevenlabs": 0.0, "browser": 0.0})
    monkeypatch.setattr(config, "VOICE_USD_PER_1K_CHARS",
                        {"deepgram": 0.03, "elevenlabs": 0.1, "browser": 0.0})


class FakeEar:
    provider, model, last_attempts = "fake", "fake-ear", 1

    def __init__(self, seconds=20.6, error=None, text="Good morning, Margaret."):
        self.seconds, self.error, self.text, self.last_latency_ms = seconds, error, text, 9

    async def transcribe(self, audio, content_type, accent):
        if self.error:
            raise VoiceError(self.error)
        return Heard(text=self.text, confidence=0.9, duration_s=self.seconds, words=3)


class FakeVoice:
    provider, model = "fake", "fake-voice"

    def __init__(self, error=None):
        self.error, self.said, self.last_latency_ms = error, [], 7

    async def speak(self, text):
        self.said.append(text)
        if self.error:
            raise VoiceError(self.error)
        return b"mp3"


def feedback() -> Feedback:
    return Feedback(summary="A fair start.", communication=section(), consent=section(),
                    dignity=section(), one_thing_to_try="Offer a choice.")


def setup(monkeypatch, *, ear=None, voice=None, support=None, classifier=None,
          voice_provider="deepgram"):
    """A test client with every outside call faked. `ear` / `voice` None means the browser."""
    classifier = classifier or FakeClassifier()
    monkeypatch.setattr(main, "get_speaker", lambda: FakeMargaret(["Hello, dear."] * 20))
    monkeypatch.setattr(main, "get_classifier", lambda: classifier)
    monkeypatch.setattr(main, "get_feedback_writer", lambda: FakeFeedbackWriter(feedback()))
    monkeypatch.setattr(main, "get_ear", lambda: ear)
    monkeypatch.setattr(main, "get_voice", lambda: voice)
    monkeypatch.setattr(main, "get_support_voice", lambda: support)
    monkeypatch.setattr(main, "provider_name", lambda: voice_provider)
    client = TestClient(main.app)
    return client, client.post("/session").json()["session_id"]


def hear(client, sid):
    return client.post(f"/transcribe?session_id={sid}&language=en-GB", content=b"webm-bytes",
                       headers={"Content-Type": "audio/webm"})


def say(client, sid, text="Good morning, Margaret."):
    return client.post("/turn", json={"session_id": sid, "text": text})


def speak(client, sid, text, role="margaret"):
    return client.post("/speak", json={"session_id": sid, "text": text, "role": role})


def log_lines(tmp_path, sid):
    return [json.loads(line) for line in (tmp_path / f"{sid}.jsonl").read_text().splitlines()]


# ---- section 5: the sum, as a plain function ---------------------------------------------------

def test_cost_is_seconds_and_characters_times_the_price_tables(prices):
    state = SessionState(session_id="s", listen_seconds=41.2, voice_chars=1500,
                         support_voice_chars=120)
    state.usage.append(CallRecord(step="margaret", model="fake", cost_usd=0.0212))
    cost = session_cost(state, "deepgram", "deepgram")
    assert cost == SessionCost(
        claude_usd=0.0212, listen_usd=0.00412, voice_usd=0.0486, total_usd=0.07392,
        listen_seconds=41.2, voice_chars=1620, listen_provider="deepgram", voice_provider="deepgram")
    assert cost.total_usd == round(cost.claude_usd + cost.listen_usd + cost.voice_usd, 6)
    assert set(cost.model_dump()) == COST_FIELDS


def test_browser_costs_nothing_and_an_unknown_provider_does_not_fail(prices):
    state = SessionState(session_id="s", listen_seconds=600.0, voice_chars=4000)
    cost = session_cost(state, "browser", "browser")
    assert (cost.listen_usd, cost.voice_usd, cost.total_usd) == (0.0, 0.0, 0.0)
    assert cost.listen_seconds == 600.0 and cost.voice_chars == 4000
    assert listen_usd(60, "someone-new") == 0.0 and voice_usd(1000, "someone-new") == 0.0
    assert listen_usd(-5, "deepgram") == 0.0 and voice_usd(-5, "deepgram") == 0.0


def test_money_is_rounded_to_six_places(prices):
    assert listen_usd(1.0, "deepgram") == 0.0001            # 0.006 / 60
    assert voice_usd(1, "deepgram") == 0.00003
    assert voice_usd(1, "elevenlabs") == 0.0001
    state = SessionState(session_id="s", listen_seconds=0.004, voice_chars=1)
    assert session_cost(state, "deepgram", "deepgram").listen_seconds == 0.0


def test_both_price_tables_name_every_provider_and_the_browser_is_free():
    for table in (config.LISTEN_USD_PER_MINUTE, config.VOICE_USD_PER_1K_CHARS):
        assert set(table) == {"deepgram", "elevenlabs", "browser"}
        assert table["browser"] == 0.0 and all(price >= 0 for price in table.values())


# ---- section 5: on the end response -----------------------------------------------------------

def test_end_reports_what_the_session_heard_and_spoke(monkeypatch, prices, temp_logs):
    client, sid = setup(monkeypatch, ear=FakeEar(seconds=20.6), voice=FakeVoice())
    assert hear(client, sid).status_code == 200 and hear(client, sid).status_code == 200
    say(client, sid)
    assert speak(client, sid, "Hello, dear.").status_code == 200       # 12 characters
    card = client.post(f"/session/{sid}/end").json()
    assert card["kind"] == "feedback" and set(card["cost"]) == COST_FIELDS
    assert card["cost"] == {
        "claude_usd": card["session_cost_usd"], "listen_usd": 0.00412, "voice_usd": 0.00036,
        "total_usd": round(card["session_cost_usd"] + 0.00412 + 0.00036, 6),
        "listen_seconds": 41.2, "voice_chars": 12,
        "listen_provider": "deepgram", "voice_provider": "deepgram"}
    voice_info = client.get("/voice").json()                           # the same names as /voice
    assert (card["cost"]["listen_provider"], card["cost"]["voice_provider"]) == (
        voice_info["listen"], voice_info["provider"])


def test_cost_is_on_every_kind_of_end_response(monkeypatch, prices):
    client, sid = setup(monkeypatch)                                   # nothing said
    card = client.post(f"/session/{sid}/end").json()
    assert card["kind"] == "too_short" and card["message"] == TOO_SHORT
    assert card["cost"] == {"claude_usd": 0.0, "listen_usd": 0.0, "voice_usd": 0.0,
                            "total_usd": 0.0, "listen_seconds": 0.0, "voice_chars": 0,
                            "listen_provider": "browser", "voice_provider": "browser"}

    distressed = FakeClassifier([labels(distress="yes")])
    client, sid = setup(monkeypatch, ear=FakeEar(seconds=3.0), classifier=distressed)
    hear(client, sid)
    assert say(client, sid, "I can't do this.").json()["status"] == "paused_for_support"
    card = client.post(f"/session/{sid}/end").json()                   # support-only
    assert card["kind"] == "support_only" and card["message"] == SUPPORT_ONLY
    assert set(card["cost"]) == COST_FIELDS and card["cost"]["listen_seconds"] == 3.0
    assert card["cost"]["listen_usd"] == 0.0003 and card["cost"]["voice_provider"] == "browser"

    monkeypatch.setattr(main, "get_feedback_writer", lambda: FakeFeedbackWriter(fail_with="timeout"))
    client, sid = setup(monkeypatch)
    monkeypatch.setattr(main, "get_feedback_writer", lambda: FakeFeedbackWriter(fail_with="timeout"))
    say(client, sid)
    card = client.post(f"/session/{sid}/end").json()                   # the model call failed
    assert card["kind"] == "evidence_only" and set(card["cost"]) == COST_FIELDS


def test_pause_message_counts_only_when_its_audio_was_made(monkeypatch, prices):
    support = FakeVoice()
    client, first = setup(monkeypatch, voice=FakeVoice(), support=support)
    sentence = main._sentences(STEP_OUT_MESSAGE)[0]
    assert speak(client, first, sentence, role="support").status_code == 200    # made now
    assert speak(client, first, sentence, role="support").status_code == 200    # from disk
    second = client.post("/session").json()["session_id"]
    assert speak(client, second, sentence, role="support").status_code == 200   # from disk
    assert support.said == [sentence]
    made = client.post(f"/session/{first}/end").json()["cost"]
    reused = client.post(f"/session/{second}/end").json()["cost"]
    assert made["voice_chars"] == len(sentence) and made["voice_usd"] == voice_usd(len(sentence), "deepgram")
    assert reused["voice_chars"] == 0 and reused["voice_usd"] == 0.0
    assert main.SESSIONS[first].voice_chars == 0      # still not charged to the voice budget


def test_a_failed_listen_adds_no_seconds_and_a_refused_sentence_no_characters(monkeypatch, prices):
    client, sid = setup(monkeypatch, ear=FakeEar(error="timeout"), voice=FakeVoice())
    assert hear(client, sid).status_code == 502
    monkeypatch.setattr(config, "VOICE_MAX_CHARS_PER_SESSION", 5)
    assert speak(client, sid, "Hello, dear.").status_code == 429
    cost = client.post(f"/session/{sid}/end").json()["cost"]
    assert cost["listen_seconds"] == 0.0 and cost["voice_chars"] == 0 and cost["total_usd"] == 0.0


@pytest.mark.parametrize("seconds", [float("nan"), float("inf"), -4.0, 0.0])
def test_a_nonsense_duration_from_the_provider_is_not_added(monkeypatch, prices, seconds):
    client, sid = setup(monkeypatch, ear=FakeEar(seconds=seconds))
    assert hear(client, sid).status_code == 200
    response = client.post(f"/session/{sid}/end")
    assert response.status_code == 200 and response.json()["cost"]["listen_seconds"] == 0.0


def test_ending_twice_gives_the_same_card_and_one_cost_log_line(monkeypatch, prices, temp_logs):
    client, sid = setup(monkeypatch, ear=FakeEar(seconds=10.0), voice=FakeVoice())
    hear(client, sid)
    say(client, sid, "My name is Sam and I am a private person.")
    speak(client, sid, "Hello, dear.")
    first = client.post(f"/session/{sid}/end").json()
    assert client.post(f"/session/{sid}/end").json() == first
    lines = [line for line in log_lines(temp_logs, sid) if line["step"] == "session_cost"]
    assert len(lines) == 1 and COST_FIELDS <= set(lines[0])
    assert lines[0]["total_usd"] == first["cost"]["total_usd"]
    assert lines[0]["request_id"] and lines[0]["session_id"] == sid
    whole_log = (temp_logs / f"{sid}.jsonl").read_text()               # ids and numbers only
    assert "Sam" not in whole_log and "private person" not in whole_log and "dear" not in whole_log


def test_placeholder_prices_report_zero_not_an_error(monkeypatch):
    """With the tables as shipped the response still has every field."""
    client, sid = setup(monkeypatch, ear=FakeEar(seconds=12.0), voice=FakeVoice())
    hear(client, sid)
    speak(client, sid, "Hello, dear.")
    cost = client.post(f"/session/{sid}/end").json()["cost"]
    assert set(cost) == COST_FIELDS and cost["listen_seconds"] == 12.0 and cost["voice_chars"] == 12
    assert cost["listen_usd"] == listen_usd(12.0, "deepgram")
    assert cost["voice_usd"] == voice_usd(12, "deepgram")


# ---- section 6a: /turn on a session that is not active ------------------------------------------

def test_turn_on_a_paused_or_ended_session_is_409_with_a_reason(monkeypatch):
    client, sid = setup(monkeypatch, classifier=FakeClassifier([labels(distress="yes")]))
    assert say(client, sid, "I can't do this.").json()["status"] == "paused_for_support"
    refused = say(client, sid, "Hello?")
    assert refused.status_code == 409 and refused.json() == {"detail": "Session is paused_for_support."}
    client.post(f"/session/{sid}/end")
    refused = say(client, sid, "Hello?")
    assert refused.status_code == 409 and refused.json() == {"detail": "Session is ended."}


@pytest.mark.parametrize("becomes, reason", [
    ("paused_for_support", "Session is paused_for_support."),
    ("ended", "Session is ended."),
])
def test_turn_that_waited_on_the_lock_while_the_session_stopped_is_409(monkeypatch, becomes, reason):
    """The request passes the first check, waits for the session lock, and by the time it has
    the lock the session is no longer active. This used to be a 500."""
    setup(monkeypatch)

    async def go():
        transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            sid = (await client.post("/session")).json()["session_id"]
            lock = session_lock(sid)
            await lock.acquire()                                   # a turn is in flight
            waiting = asyncio.create_task(
                client.post("/turn", json={"session_id": sid, "text": "Hello?"}))
            for _ in range(20):
                await asyncio.sleep(0)                             # let it reach the lock
            assert not waiting.done()
            main.SESSIONS[sid].status = becomes                    # the turn in flight stopped it
            lock.release()
            return sid, await waiting

    sid, response = asyncio.run(go())
    assert response.status_code == 409 and response.json() == {"detail": reason}
    assert main.SESSIONS[sid].turns == []                          # the queued line was not added


def test_turn_that_waited_on_the_lock_past_the_turn_limit_is_409(monkeypatch):
    setup(monkeypatch)
    monkeypatch.setattr(config, "MAX_TURNS", 1)

    async def go():
        transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            sid = (await client.post("/session")).json()["session_id"]
            both = await asyncio.gather(*(
                client.post("/turn", json={"session_id": sid, "text": "Hello."}) for _ in range(2)))
            return sid, sorted(r.status_code for r in both), [r.json() for r in both]

    sid, codes, bodies = asyncio.run(go())
    assert codes == [200, 409] and main.SESSIONS[sid].student_turns == 1
    assert {"detail": "Turn limit reached. End the session to see your feedback."} in bodies


# ---- section 6b: the end message when the student did say something ----------------------------

def run(coro):
    return asyncio.run(coro)


def test_ending_from_a_technical_pause_on_the_first_line_does_not_say_nothing_was_said():
    state = SessionState(session_id="tech")
    reply = run(run_turn(state, "Good morning, Margaret.", FakeMargaret(["no"]),
                         FakeClassifier(fail_with="timeout")))
    assert reply == STEP_OUT_MESSAGE_UNCHECKED and state.status == "paused_for_support"
    writer = FakeFeedbackWriter(feedback())
    card = run(end_session(state, writer))
    assert card.kind == "too_short" and card.message == NOT_CHECKED and writer.seen == []
    assert "before you said anything" not in card.message
    assert card.student_turns == 0 and card.confidence == "none"


def test_a_pause_on_the_first_line_then_carrying_on_does_not_say_nothing_was_said():
    state = SessionState(session_id="first")
    run(run_turn(state, "I can't do this.", FakeMargaret(["no"]),
                 FakeClassifier([labels(distress="yes")])))
    resume(state)
    card = run(end_session(state, FakeFeedbackWriter(feedback())))
    assert card.kind == "too_short" and card.message == NOTHING_TO_REVIEW
    assert "before you said anything" not in card.message


def test_a_pause_on_the_first_line_ended_while_paused_still_points_to_the_trainer():
    state = SessionState(session_id="paused")
    run(run_turn(state, "I can't do this.", FakeMargaret(["no"]),
                 FakeClassifier([labels(distress="yes")])))
    card = run(end_session(state, FakeFeedbackWriter(feedback())))
    assert card.kind == "support_only" and card.message == SUPPORT_ONLY


def test_a_line_that_was_taken_back_is_not_called_saying_nothing():
    state = SessionState(session_id="taken-back")
    run(run_turn(state, "Good mourning market.", FakeMargaret(["What, dear?"]), FakeClassifier()))
    retract(state)
    assert state.turns == [] and no_feedback_message(state) == NOTHING_TO_REVIEW


def test_saying_nothing_at_all_keeps_the_old_message():
    state = SessionState(session_id="silent")
    assert no_feedback_message(state) == TOO_SHORT
    assert run(end_session(state, FakeFeedbackWriter(feedback()))).message == TOO_SHORT


def test_the_fixed_end_messages_do_not_blame_the_student():
    for message in (NOT_CHECKED, NOTHING_TO_REVIEW):
        assert "before you said anything" not in message and "you did not" not in message.lower()
    assert "not your fault" in NOT_CHECKED


def test_technical_pause_end_over_http_and_its_log_line_has_no_speech(monkeypatch, temp_logs):
    client, sid = setup(monkeypatch, classifier=FakeClassifier(fail_with="timeout"))
    assert say(client, sid, "Good morning, Margaret.").json()["status"] == "paused_for_support"
    card = client.post(f"/session/{sid}/end").json()
    assert card["kind"] == "too_short" and card["message"] == NOT_CHECKED
    assert set(card["cost"]) == COST_FIELDS
    line = next(l for l in log_lines(temp_logs, sid) if l["step"] == "feedback")
    assert line["kind"] == "too_short" and line["lines_said"] == 1 and line["step_outs"] == 1
    assert "morning" not in (temp_logs / f"{sid}.jsonl").read_text()
