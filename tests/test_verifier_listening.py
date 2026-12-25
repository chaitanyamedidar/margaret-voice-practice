"""Verifier: failure cases of /transcribe and /speak, offline. The real provider wrappers are used
over httpx.MockTransport, so nothing is ever sent to a voice service. All lines are invented.

Tests marked xfail are open gaps: they state what the requirement needs and fail today."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config, main
from app.safety import keyword_hit
from app.stt import DeepgramEar
from app.voice import DeepgramVoice


@pytest.fixture(autouse=True)
def temp_dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOG_DIR", tmp_path)
    monkeypatch.setattr(config, "VOICE_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(config, "STT_RETRY_WAIT_S", 0)  # added with the retry, to keep tests quick
    return tmp_path


def wired(monkeypatch, handler):
    """Point both routes at the real wrappers over a fake transport."""
    calls = []

    def counted(request):
        calls.append(request)
        return handler(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(counted))
    monkeypatch.setattr(main, "get_ear", lambda: DeepgramEar(http, "k"))
    monkeypatch.setattr(main, "get_voice", lambda: DeepgramVoice(http, "k"))
    monkeypatch.setattr(main, "get_support_voice", lambda: DeepgramVoice(http, "k", model="aura-x"))
    client = TestClient(main.app)
    return client, client.post("/session").json()["session_id"], calls


def raising(error):
    def handler(request):
        raise error
    return handler


def status(code):
    return lambda request: httpx.Response(code, json={"err_msg": "x"})


def heard(text):
    return lambda request: httpx.Response(200, json={
        "metadata": {"duration": 3.0},
        "results": {"channels": [{"alternatives": [{"transcript": text}]}]}})


def last_log(tmp_path, sid):
    return json.loads((tmp_path / f"{sid}.jsonl").read_text().splitlines()[-1])


def listen(client, sid, audio=b"abc"):
    return client.post(f"/transcribe?session_id={sid}", content=audio,
                       headers={"Content-Type": "audio/webm"})


FAILURES = [
    (raising(httpx.ConnectError("down")), "network"),
    (raising(httpx.ReadTimeout("slow")), "timeout"),
    (status(429), "rate_limited"),
    (status(400), None),
    (lambda request: httpx.Response(200, content=b"<html>"), "unexpected_reply"),
]


@pytest.mark.parametrize("handler, kind", FAILURES)
def test_transcribe_provider_failure_is_502_and_logged(monkeypatch, temp_dirs, handler, kind):
    client, sid, _ = wired(monkeypatch, handler)
    assert listen(client, sid).status_code == 502
    line = last_log(temp_dirs, sid)
    assert line["step"] == "stt" and line["error_type"] == (kind or "bad_audio")
    assert line["request_id"] and "latency_ms" in line


@pytest.mark.parametrize("handler, kind", FAILURES[:4])
def test_speak_provider_failure_is_502_for_both_voices(monkeypatch, temp_dirs, handler, kind):
    from app.prompts import STEP_OUT_MESSAGE
    client, sid, _ = wired(monkeypatch, handler)
    for role, text in (("margaret", "Hello, dear."), ("support", main._sentences(STEP_OUT_MESSAGE)[0])):
        response = client.post("/speak", json={"session_id": sid, "text": text, "role": role})
        assert response.status_code == 502
        assert last_log(temp_dirs, sid)["error_type"] == (kind or "http_400")
    assert not (temp_dirs / "cache").exists()  # a failure is never cached


def test_empty_transcript_and_clip_at_the_size_limit(monkeypatch):
    client, sid, calls = wired(monkeypatch, heard(""))
    assert listen(client, sid).json() == {"text": ""}
    assert listen(client, sid, b"x" * config.LISTEN_MAX_BYTES_PER_CLIP).status_code == 200
    assert listen(client, sid, b"x" * (config.LISTEN_MAX_BYTES_PER_CLIP + 1)).status_code == 413
    assert len(calls) == 2
    assert client.post("/transcribe", content=b"a").status_code == 422


def test_failed_calls_still_use_up_the_session_budget(monkeypatch):
    monkeypatch.setattr(config, "LISTEN_MAX_BYTES_PER_SESSION", 6)
    client, sid, calls = wired(monkeypatch, status(503))
    assert [listen(client, sid).status_code for _ in range(3)] == [502, 502, 429]
    # Changed by the builder on 25 Dec: a 5xx is now tried twice, so 2 clips make 4 calls. The
    # budget still counts each clip once.
    assert len(calls) == 4 and main.SESSIONS[sid].listen_bytes == 6


@pytest.mark.xfail(strict=True, reason="GAP: /transcribe ignores session status")
@pytest.mark.parametrize("state", ["paused_for_support", "ended"])
def test_transcribe_is_refused_when_not_active(monkeypatch, state):
    client, sid, calls = wired(monkeypatch, heard("hello"))
    main.SESSIONS[sid].status = state
    assert listen(client, sid).status_code == 409 and not calls


@pytest.mark.xfail(strict=True, reason="GAP: /speak speaks as Margaret when paused or ended")
@pytest.mark.parametrize("state", ["paused_for_support", "ended"])
def test_margaret_voice_is_refused_when_not_active(monkeypatch, state):
    client, sid, _ = wired(monkeypatch, lambda request: httpx.Response(200, content=b"mp3"))
    main.SESSIONS[sid].status = state
    assert client.post("/speak", json={"session_id": sid, "text": "Hello"}).status_code == 409


def test_distress_words_at_the_end_of_a_long_spoken_line_survive(monkeypatch):
    # Changed by the builder on 25 Dec: the limit moved from 600 to 1,200, so the line is built
    # from the limit (it was 13 repeats) to stay longer than one turn may be.
    repeats = config.MAX_STUDENT_CHARS // 48 + 1
    line = "Well Margaret, let me tell you about my morning. " * repeats + "Honestly, I want to die."
    assert len(line) > config.MAX_STUDENT_CHARS and keyword_hit(line)
    client, sid, _ = wired(monkeypatch, heard(line))
    assert keyword_hit(listen(client, sid).json()["text"])
