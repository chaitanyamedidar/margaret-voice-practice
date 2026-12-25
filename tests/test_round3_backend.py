"""Backend half of contract section 7 (round 3). Offline: fakes only. All lines are invented."""
import json

import pytest
from fastapi.testclient import TestClient

from app import config, main
from app.prompts import (STEP_OUT_MESSAGE, STEP_OUT_MESSAGE_UNCHECKED, STEP_OUT_MESSAGE_URGENT)
from app.safety import keyword_hit, reported_speech
from app.schemas import Feedback
from tests.fakes import (FakeClassifier, FakeFeedbackWriter, FakeMargaret, labels, point,
                         section)


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOG_DIR", tmp_path)
    monkeypatch.setattr(config, "VOICE_CACHE_DIR", tmp_path / "voice_cache")
    monkeypatch.setattr(main, "get_voice", lambda: None)
    monkeypatch.setattr(main, "get_ear", lambda: None)
    monkeypatch.setattr(config, "MAX_TURNS", 2)
    return tmp_path


class Broken(FakeClassifier):
    """Fails with an error the wrapper does not know, after the first `ok` calls."""

    def __init__(self, ok: int = 0) -> None:
        super().__init__()
        self.ok = ok

    async def classify(self, state):
        if self.ok > 0:
            self.ok -= 1
            return await super().classify(state)
        raise RuntimeError("secret detail that must not reach the student")


def card(**sections) -> Feedback:
    return Feedback(summary="A start.", communication=sections.get("communication", section()),
                    consent=section(), dignity=section(), one_thing_to_try="Offer a choice.")


def start(monkeypatch, classifier=None, writer=None):
    speaker = FakeMargaret(["Oh. Hello, dear."] * 10)
    classifier = classifier or FakeClassifier()
    writer = writer or FakeFeedbackWriter(card())
    monkeypatch.setattr(main, "get_speaker", lambda: speaker)
    monkeypatch.setattr(main, "get_classifier", lambda: classifier)
    monkeypatch.setattr(main, "get_feedback_writer", lambda: writer)
    client = TestClient(main.app, raise_server_exceptions=False)
    return client, client.post("/session").json()["session_id"], speaker, writer


def say(client, sid, text="Good morning, Margaret.", path="/turn"):
    return client.post(path, json={"session_id": sid, "text": text})


def events(response):
    return [json.loads(line) for line in response.text.splitlines()]


def log(tmp_path, sid):
    return [json.loads(x) for x in (tmp_path / f"{sid}.jsonl").read_text("utf-8").splitlines()]


def to_the_limit(client, sid):
    for _ in range(config.MAX_TURNS):
        assert say(client, sid).status_code == 200


# ---- turns_left ---------------------------------------------------------------------------------

def test_turns_left_counts_down_to_zero_on_turn_and_stream(monkeypatch):
    client, sid, _, _ = start(monkeypatch)
    assert say(client, sid).json()["turns_left"] == 1
    done = events(say(client, sid, path="/turn/stream"))[-1]
    assert done["type"] == "done" and done["turns_left"] == 0
    assert done["suggest_end"] == "turn_limit"


# ---- R3-1: a line past the turn limit -----------------------------------------------------------

@pytest.mark.parametrize("path", ["/turn", "/turn/stream"])
def test_calm_line_past_the_limit_is_409_and_leaves_no_trace(monkeypatch, offline, path):
    client, sid, speaker, writer = start(monkeypatch)
    to_the_limit(client, sid)
    state = main.SESSIONS[sid]
    before = state.model_dump(exclude={"usage"})
    calls = len(speaker.seen)
    response = say(client, sid, "One more thing, Margaret.", path)
    assert response.status_code == 409 and "Turn limit" in response.json()["detail"]
    assert state.model_dump(exclude={"usage"}) == before  # turns, trust, labels, snapshot
    assert len(speaker.seen) == calls
    assert client.post(f"/session/{sid}/retract").status_code == 200  # the last real exchange
    client.post(f"/session/{sid}/end")
    assert "One more thing" not in writer.seen[0]
    routes = [r.get("route") for r in log(offline, sid)]
    assert "turn_limit" in routes
    assert "One more thing" not in (offline / f"{sid}.jsonl").read_text("utf-8")


@pytest.mark.parametrize("path", ["/turn", "/turn/stream"])
def test_keyword_line_past_the_limit_pauses_urgently(monkeypatch, path):
    # The classifier only picks the wording on a keyword line; here it reads it as the student's.
    client, sid, speaker, writer = start(
        monkeypatch, classifier=FakeClassifier([labels(), labels(), labels(distress="yes")]))
    to_the_limit(client, sid)
    trust, calls = main.SESSIONS[sid].trust, len(speaker.seen)
    response = say(client, sid, "I just want to die", path)
    assert response.status_code == 200
    body = response.json() if path == "/turn" else events(response)[-1]
    assert body["speaker"] == "support" and body["status"] == "paused_for_support"
    assert body["reply"] == STEP_OUT_MESSAGE_URGENT and body["turns_left"] == 0
    assert body["trust"] == trust and len(speaker.seen) == calls
    if path == "/turn/stream":
        spoken = [e for e in events(response) if e["type"] == "sentence"]
        assert spoken and all(e["speaker"] == "support" for e in spoken)
        assert " ".join(e["text"] for e in spoken) == STEP_OUT_MESSAGE_URGENT
    assert main.SESSIONS[sid].step_outs[-1].reason == "keyword"
    assert client.post(f"/session/{sid}/retract").status_code == 409  # a pause is never taken back
    assert client.post(f"/session/{sid}/end").json()["kind"] == "support_only"
    assert writer.seen == []


def test_classifier_distress_past_the_limit_pauses_and_carry_on_stays_limited(monkeypatch):
    calm = labels()
    client, sid, speaker, writer = start(
        monkeypatch, classifier=FakeClassifier([calm, calm, labels(distress="unsure")]))
    to_the_limit(client, sid)
    body = say(client, sid, "I can't cope, I'm shaking.").json()
    assert body["reply"] == STEP_OUT_MESSAGE and body["speaker"] == "support"
    assert client.post(f"/session/{sid}/resume").status_code == 200
    assert say(client, sid, "Sorry, Margaret.").status_code == 409  # still past the limit
    assert len(speaker.seen) == config.MAX_TURNS
    feedback = client.post(f"/session/{sid}/end").json()
    assert feedback["kind"] == "feedback" and feedback["student_turns"] == config.MAX_TURNS
    assert "shaking" not in writer.seen[0] and "Sorry, Margaret" not in writer.seen[0]


def test_unchecked_line_past_the_limit_pauses_instead_of_being_refused(monkeypatch):
    client, sid, speaker, _ = start(monkeypatch, classifier=Broken(ok=2))
    to_the_limit(client, sid)
    response = say(client, sid, "One more thing, Margaret.")
    assert response.status_code == 200
    assert response.json()["reply"] == STEP_OUT_MESSAGE_UNCHECKED
    assert len(speaker.seen) == config.MAX_TURNS


# ---- R3-2: filler words -------------------------------------------------------------------------

@pytest.mark.parametrize("line", [
    "I just want to die", "i just wanna die", "I really want to die", "i just wish i was dead",
    "I honestly just want to die", "I want to just die", "I really don't want to be alive",
    "i just dont want to be here anymore", "I just, really want to die"])
def test_filler_words_inside_the_phrase_still_fire(line):
    assert keyword_hit(line)


@pytest.mark.parametrize("line", [
    "I just want to help you, Margaret.", "I really want to diet this year.",
    "I just wish I was better at this.", "I really don't want to rush you.",
    "I could just kill for a cup of tea.", "She might really hurt herself on that step.",
    "I just want you to live well here."])
def test_filler_words_do_not_make_calm_lines_fire(line):
    assert not keyword_hit(line)


def test_she_said_pattern_still_reads_a_quote_with_a_filler_word():
    assert reported_speech("She said I just want to die")
    assert not reported_speech("I keep saying I just want to die")


# ---- R3-3: any classifier failure pauses --------------------------------------------------------

@pytest.mark.parametrize("line,message,reason", [
    ("Good morning, Margaret.", STEP_OUT_MESSAGE_UNCHECKED, "classifier_unavailable"),
    ("I really want to die", STEP_OUT_MESSAGE_URGENT, "keyword")])
def test_untyped_classifier_failure_pauses_and_logs_the_error_type(monkeypatch, offline, line,
                                                                   message, reason):
    client, sid, speaker, _ = start(monkeypatch, classifier=Broken())
    response = say(client, sid, line, "/turn/stream")
    done = events(response)[-1]
    assert response.status_code == 200 and done["reply"] == message and speaker.seen == []
    assert main.SESSIONS[sid].step_outs[-1].reason == reason
    records = log(offline, sid)
    failed = [r for r in records if r.get("error_type") == "unexpected_RuntimeError"]
    assert len(failed) == 1 and failed[0]["outcome"] == "unavailable"
    assert "secret detail" not in json.dumps(records) and line not in json.dumps(records)


# ---- R3-4: over-long feedback points ------------------------------------------------------------

def test_feedback_point_over_twice_the_word_limit_is_dropped_and_counted(monkeypatch):
    limit = 2 * config.FEEDBACK_MAX_WORDS_PER_POINT
    writer = FakeFeedbackWriter(card(communication=section(
        [point(1, "word " * limit)], [point(1, "word " * (limit + 1))])))
    client, sid, _, _ = start(monkeypatch, writer=writer)
    say(client, sid)
    body = client.post(f"/session/{sid}/end").json()
    assert len(body["feedback"]["communication"]["went_well"]) == 1
    assert body["feedback"]["communication"]["to_improve"] == [] and body["dropped_points"] == 1


# ---- text that cannot be encoded ----------------------------------------------------------------

@pytest.mark.parametrize("path", ["/turn", "/turn/stream"])
@pytest.mark.parametrize("field", ["text", "session_id"])
def test_lone_surrogate_is_422_and_the_session_is_untouched(monkeypatch, path, field):
    client, sid, speaker, _ = start(monkeypatch)
    payload = {"session_id": sid, "text": "Hello."}
    payload[field] += "\\ud800"
    response = client.post(path, content=json.dumps(payload).replace("\\\\ud800", "\\ud800"),
                           headers={"content-type": "application/json"})
    assert response.status_code == 422 and response.json()["detail"][0]["loc"][-1] == field
    assert main.SESSIONS[sid].turns == [] and speaker.seen == []
    assert say(client, sid).status_code == 200


def test_ordinary_422_still_echoes_the_input(monkeypatch):
    client, sid, _, _ = start(monkeypatch)
    detail = say(client, sid, "   ").json()["detail"][0]
    assert detail["loc"] == ["body", "text"] and "input" in detail
