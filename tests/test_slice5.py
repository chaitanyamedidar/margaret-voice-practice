"""Slice 5 checks: the page is served and the reply streams sentence by sentence. Offline."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import config, main
from app.prompts import HOLDING_LINE, STEP_OUT_MESSAGE
from tests.fakes import FakeClassifier, FakeMargaret, labels


@pytest.fixture(autouse=True)
def temp_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOG_DIR", tmp_path)


def client_with(monkeypatch, margaret, classifier=None):
    monkeypatch.setattr(main, "get_speaker", lambda: margaret)
    monkeypatch.setattr(main, "get_classifier", lambda: classifier or FakeClassifier())
    client = TestClient(main.app)
    return client, client.post("/session").json()["session_id"]


def stream(client, sid, text):
    response = client.post("/turn/stream", json={"session_id": sid, "text": text})
    assert response.status_code == 200
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


def test_page_is_served_and_has_no_trust_display():
    page = TestClient(main.app).get("/")
    assert page.status_code == 200 and "Margaret" in page.text
    assert "SpeechRecognition" in page.text and "speechSynthesis" in page.text
    # Trust is only ever shown in the ?debug=1 panel, never in the normal page.
    assert page.text.count("trust:") == 1 and "DEBUG" in page.text


def test_reply_streams_one_event_per_sentence_then_done(monkeypatch):
    margaret = FakeMargaret(["Hello, dear. Who are you? I was just having my tea."])
    client, sid = client_with(monkeypatch, margaret)
    events = stream(client, sid, "Good morning Margaret.")
    sentences = [e["text"] for e in events if e["type"] == "sentence"]
    assert sentences == ["Hello, dear.", "Who are you?", "I was just having my tea."]
    assert all(e["speaker"] == "margaret" for e in events if e["type"] == "sentence")
    done = events[-1]
    assert done["type"] == "done" and done["reply"] == " ".join(sentences)
    assert done["turn"] == 2 and done["status"] == "active"


def test_step_out_streams_as_support_speaker(monkeypatch):
    client, sid = client_with(monkeypatch, FakeMargaret(["x"]),
                              FakeClassifier([labels(distress="yes")]))
    events = stream(client, sid, "I can't do this.")
    spoken = [e for e in events if e["type"] in ("sentence", "replace")]
    assert spoken and all(e["speaker"] == "support" for e in spoken)
    assert " ".join(e["text"] for e in spoken) == STEP_OUT_MESSAGE
    assert events[-1]["status"] == "paused_for_support"


def test_failed_reply_streams_the_holding_line(monkeypatch):
    client, sid = client_with(monkeypatch, FakeMargaret([], fail_with="timeout"))
    events = stream(client, sid, "Hello.")
    spoken = " ".join(e["text"] for e in events if e["type"] in ("sentence", "replace"))
    assert spoken == HOLDING_LINE and events[-1]["reply"] == HOLDING_LINE


def test_stream_refuses_when_paused_and_at_turn_limit(monkeypatch):
    monkeypatch.setattr(config, "MAX_TURNS", 1)
    client, sid = client_with(monkeypatch, FakeMargaret(["Yes?"]))
    assert stream(client, sid, "Hello.")[-1]["suggest_end"] == "turn_limit"
    assert client.post("/turn/stream", json={"session_id": sid, "text": "Again"}).status_code == 409


def test_client_timing_is_logged_without_text(monkeypatch, tmp_path):
    client, sid = client_with(monkeypatch, FakeMargaret(["Yes?"]))
    assert client.post(f"/session/{sid}/timing",
                       json={"turn": 2, "speech_end_to_audio_ms": 1840}).json() == {"ok": True}
    line = json.loads((tmp_path / f"{sid}.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert line["step"] == "client_timing" and line["speech_end_to_audio_ms"] == 1840
    assert client.post(f"/session/{sid}/timing",
                       json={"turn": 2, "speech_end_to_audio_ms": -5}).status_code == 422
