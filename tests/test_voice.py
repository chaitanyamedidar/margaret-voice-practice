"""Margaret's voice from a provider. Everything here is offline: no provider is ever called,
because voice credits are small. The provider replies are faked with httpx.MockTransport; the
MP3 fixture is a made-up line fetched once from Deepgram on 25 Dec 2026."""
import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config, main, voice
from app.voice import DeepgramVoice, ElevenLabsVoice, VoiceError

MP3 = (Path(__file__).parent / "fixtures" / "deepgram_speak.mp3").read_bytes()


@pytest.fixture(autouse=True)
def temp_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOG_DIR", tmp_path)
    return tmp_path


class FakeVoice:
    provider, model = "fake", "fake-voice"

    def __init__(self, error: str | None = None):
        self.error, self.said, self.last_latency_ms = error, [], 7

    async def speak(self, text: str) -> bytes:
        self.said.append(text)
        if self.error:
            raise VoiceError(self.error)
        return MP3


def client_with(monkeypatch, fake):
    monkeypatch.setattr(main, "get_voice", lambda: fake)
    client = TestClient(main.app)
    return client, client.post("/session").json()["session_id"]


def log_lines(tmp_path, session_id):
    return [json.loads(line) for line in (tmp_path / f"{session_id}.jsonl").read_text().splitlines()]


# ---- the two provider wrappers ---------------------------------------------------------------

def run_speak(wrapper_class, handler, **kwargs):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await wrapper_class(client, "secret-key", **kwargs).speak("Hello, dear.")
    return asyncio.run(go())


def test_deepgram_request_shape_and_audio():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(url=str(request.url), auth=request.headers["authorization"],
                    body=json.loads(request.content))
        return httpx.Response(200, content=MP3, headers={"content-type": "audio/mpeg"})

    assert run_speak(DeepgramVoice, handler, model="aura-athena-en") == MP3
    assert seen["url"] == "https://api.deepgram.com/v1/speak?model=aura-athena-en"
    assert seen["auth"] == "Token secret-key" and seen["body"] == {"text": "Hello, dear."}


def test_deepgram_flux_voices_use_the_v2_endpoint():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, content=MP3)

    run_speak(DeepgramVoice, handler, model="flux-diane-en")
    assert seen["url"] == "https://api.deepgram.com/v2/speak?model=flux-diane-en"
    assert config.DEEPGRAM_VOICE == "flux-diane-en" or "DEEPGRAM_VOICE" in __import__("os").environ


def test_elevenlabs_request_shape_and_audio():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(url=str(request.url), key=request.headers["xi-api-key"],
                    body=json.loads(request.content))
        return httpx.Response(200, content=MP3)

    assert run_speak(ElevenLabsVoice, handler, voice_id="VOICE", model="eleven_flash_v2_5") == MP3
    assert seen["url"] == ("https://api.elevenlabs.io/v1/text-to-speech/VOICE/stream"
                           "?output_format=mp3_44100_128")
    assert seen["key"] == "secret-key"
    assert seen["body"] == {"text": "Hello, dear.", "model_id": "eleven_flash_v2_5"}


@pytest.mark.parametrize("status, kind", [(401, "bad_key_or_no_credit"), (403, "bad_key_or_no_credit"),
                                          (429, "rate_limited"), (400, "http_400"), (500, "http_500")])
def test_provider_errors_become_typed_errors(status, kind):
    with pytest.raises(VoiceError) as caught:
        run_speak(DeepgramVoice, lambda request: httpx.Response(status, json={"err_msg": "x"}))
    assert caught.value.kind == kind


def test_timeout_network_and_empty_audio_are_typed_errors():
    def slow(request):
        raise httpx.ReadTimeout("slow")

    def down(request):
        raise httpx.ConnectError("down")

    for handler, kind in [(slow, "timeout"), (down, "network"),
                          (lambda request: httpx.Response(200, content=b""), "empty_audio")]:
        with pytest.raises(VoiceError) as caught:
            run_speak(ElevenLabsVoice, handler)
        assert caught.value.kind == kind


# ---- choosing a provider ---------------------------------------------------------------------

@pytest.mark.parametrize("wanted, keys, expected", [
    ("", {"DEEPGRAM": "k", "ELEVEN_LABS": "k"}, "deepgram"),
    ("", {"ELEVEN_LABS": "k"}, "elevenlabs"),
    ("", {}, "browser"),
    ("elevenlabs", {"DEEPGRAM": "k", "ELEVEN_LABS": "k"}, "elevenlabs"),
    ("elevenlabs", {"DEEPGRAM": "k"}, "browser"),      # asked for one with no key: do not guess
    ("browser", {"DEEPGRAM": "k", "ELEVEN_LABS": "k"}, "browser"),
])
def test_provider_choice(monkeypatch, wanted, keys, expected):
    monkeypatch.setattr(config, "VOICE_PROVIDER", wanted)
    for name in ("DEEPGRAM", "ELEVEN_LABS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in keys.items():
        monkeypatch.setenv(name, value)
    assert voice.provider_name() == expected


# ---- the /speak route ------------------------------------------------------------------------

def test_speak_returns_mp3_and_logs_numbers_but_no_text(monkeypatch, temp_logs):
    fake = FakeVoice()
    client, session_id = client_with(monkeypatch, fake)
    response = client.post("/speak", json={"session_id": session_id, "text": "  Good morning, dear.  "})
    assert response.status_code == 200 and response.content == MP3
    assert response.headers["content-type"] == "audio/mpeg"
    assert fake.said == ["Good morning, dear."]
    line = log_lines(temp_logs, session_id)[-1]
    assert line["step"] == "tts" and line["model"] == "fake:fake-voice" and line["outcome"] == "ok"
    assert line["chars"] == 19 and line["latency_ms"] == 7
    assert "Good morning" not in json.dumps(line)


def test_speak_refuses_unknown_session_empty_and_overlong_text(monkeypatch):
    fake = FakeVoice()
    client, session_id = client_with(monkeypatch, fake)
    assert client.post("/speak", json={"session_id": "nope", "text": "Hello"}).status_code == 404
    assert client.post("/speak", json={"session_id": session_id, "text": "   "}).status_code == 422
    too_long = "a" * (config.VOICE_MAX_CHARS_PER_REQUEST + 1)
    assert client.post("/speak", json={"session_id": session_id, "text": too_long}).status_code == 422
    assert fake.said == []  # nothing was paid for


def test_no_provider_means_503_and_the_page_is_told_browser(monkeypatch):
    client, session_id = client_with(monkeypatch, None)
    assert client.get("/voice").json()["provider"] == "browser"
    assert client.post("/speak", json={"session_id": session_id, "text": "Hello"}).status_code == 503


def test_provider_failure_is_502_and_logged_with_its_kind(monkeypatch, temp_logs):
    client, session_id = client_with(monkeypatch, FakeVoice(error="bad_key_or_no_credit"))
    response = client.post("/speak", json={"session_id": session_id, "text": "Hello"})
    assert response.status_code == 502
    line = log_lines(temp_logs, session_id)[-1]
    assert line["outcome"] == "error" and line["error_type"] == "bad_key_or_no_credit"


def test_session_character_budget_stops_paid_speech(monkeypatch, temp_logs):
    monkeypatch.setattr(config, "VOICE_MAX_CHARS_PER_SESSION", 30)
    fake = FakeVoice()
    client, session_id = client_with(monkeypatch, fake)
    assert client.post("/speak", json={"session_id": session_id, "text": "a" * 20}).status_code == 200
    assert client.post("/speak", json={"session_id": session_id, "text": "b" * 20}).status_code == 429
    assert client.post("/speak", json={"session_id": session_id, "text": "c" * 10}).status_code == 200
    assert fake.said == ["a" * 20, "c" * 10]  # the refused sentence never reached the provider
    assert log_lines(temp_logs, session_id)[1]["outcome"] == "over_budget"


# ---- speech-to-text through Deepgram (offline; the JSON fixture is one real reply to a made-up line) ----

LISTEN = json.loads((Path(__file__).parent / "fixtures" / "deepgram_listen.json").read_text(encoding="utf-8"))


class FakeEar:
    provider, model = "fake", "fake-ear"
    last_attempts = 1  # added with the retry: /transcribe logs how many tries the call took

    def __init__(self, text="It is time for your shower.", error=None):
        self.text, self.error, self.got, self.last_latency_ms = text, error, [], 9

    async def transcribe(self, audio, content_type, accent):
        from app.stt import Heard
        self.got.append((len(audio), content_type, accent))
        if self.error:
            raise VoiceError(self.error)
        return Heard(text=self.text, confidence=0.98, duration_s=2.5, words=len(self.text.split()))


def ear_client(monkeypatch, fake):
    monkeypatch.setattr(main, "get_ear", lambda: fake)
    client = TestClient(main.app)
    return client, client.post("/session").json()["session_id"]


def send_audio(client, session_id, audio=b"webm-bytes", language="en-IN"):
    return client.post(f"/transcribe?session_id={session_id}&language={language}", content=audio,
                       headers={"Content-Type": "audio/webm;codecs=opus"})


def test_real_deepgram_reply_is_parsed():
    from app.stt import parse_listen
    heard = parse_listen(LISTEN)
    assert heard.text.startswith("Hey there, Margaret. Hi.") and heard.words == 18
    assert heard.confidence > 0.9 and 5 < heard.duration_s < 7


def test_silence_and_odd_replies():
    from app.stt import parse_listen
    silent = {"metadata": {"duration": 3.0}, "results": {"channels": [{"alternatives": [{"transcript": ""}]}]}}
    assert parse_listen(silent).text == ""
    for odd in ({}, {"results": {"channels": []}}, {"results": None}):
        with pytest.raises(VoiceError):
            parse_listen(odd)


def test_deepgram_listen_request_shape_and_accent_mapping():
    from app.stt import DeepgramEar, deepgram_language
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(url=str(request.url), auth=request.headers["authorization"],
                    kind=request.headers["content-type"], body=request.content)
        return httpx.Response(200, json=LISTEN)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await DeepgramEar(client, "secret-key", model="nova-3").transcribe(b"abc", "audio/webm", "en-IN")

    assert asyncio.run(go()).words == 18
    assert seen["url"] == "https://api.deepgram.com/v1/listen?model=nova-3&language=en-IN&smart_format=true"
    assert seen["auth"] == "Token secret-key" and seen["kind"] == "audio/webm" and seen["body"] == b"abc"
    assert deepgram_language("en-NG") == "en" and deepgram_language("en-GB") == "en-GB"


@pytest.mark.parametrize("status, kind", [(400, "bad_audio"), (401, "bad_key_or_no_credit"),
                                          (402, "bad_key_or_no_credit"), (429, "rate_limited"), (503, "http_503")])
def test_deepgram_listen_errors_are_typed(status, kind):
    from app.stt import DeepgramEar

    async def go():
        transport = httpx.MockTransport(lambda request: httpx.Response(status, json={"err_msg": "x"}))
        async with httpx.AsyncClient(transport=transport) as client:
            await DeepgramEar(client, "k").transcribe(b"abc", "audio/webm", "en")

    with pytest.raises(VoiceError) as caught:
        asyncio.run(go())
    assert caught.value.kind == kind


def test_transcribe_returns_text_and_logs_no_words(monkeypatch, temp_logs):
    fake = FakeEar()
    client, session_id = ear_client(monkeypatch, fake)
    response = send_audio(client, session_id)
    assert response.status_code == 200 and response.json() == {"text": "It is time for your shower."}
    assert fake.got == [(10, "audio/webm;codecs=opus", "en-IN")]
    line = log_lines(temp_logs, session_id)[-1]
    assert line["step"] == "stt" and line["outcome"] == "ok" and line["words"] == 6
    assert "shower" not in json.dumps(line)


def test_transcribe_refusals_and_fallback_signals(monkeypatch, temp_logs):
    fake = FakeEar()
    client, session_id = ear_client(monkeypatch, fake)
    assert send_audio(client, "nope").status_code == 404
    assert send_audio(client, session_id, audio=b"").status_code == 422
    assert send_audio(client, session_id, audio=b"x" * (config.LISTEN_MAX_BYTES_PER_CLIP + 1)).status_code == 413
    assert fake.got == []
    monkeypatch.setattr(main, "get_ear", lambda: FakeEar(error="timeout"))
    assert send_audio(client, session_id).status_code == 502
    assert log_lines(temp_logs, session_id)[-1]["error_type"] == "timeout"
    monkeypatch.setattr(main, "get_ear", lambda: None)
    assert send_audio(client, session_id).status_code == 503
    monkeypatch.setattr(main, "get_voice", lambda: None)
    assert client.get("/voice").json() == {"provider": "browser", "listen": "browser"}


def test_silence_comes_back_as_empty_text_and_budget_is_enforced(monkeypatch, temp_logs):
    client, session_id = ear_client(monkeypatch, FakeEar(text=""))
    assert send_audio(client, session_id).json() == {"text": ""}
    assert log_lines(temp_logs, session_id)[-1]["outcome"] == "no_words"
    monkeypatch.setattr(config, "LISTEN_MAX_BYTES_PER_SESSION", 15)
    assert send_audio(client, session_id).status_code == 429


# ---- the pause message has its own voice, made once and reused ---------------------------------

def test_support_voice_says_only_the_fixed_message_and_is_cached(monkeypatch, temp_logs, tmp_path):
    from app.prompts import STEP_OUT_MESSAGE
    monkeypatch.setattr(config, "VOICE_CACHE_DIR", tmp_path / "cache")
    margaret, support = FakeVoice(), FakeVoice()
    support.model = "calm-voice"
    client, session_id = client_with(monkeypatch, margaret)
    monkeypatch.setattr(main, "get_support_voice", lambda: support)
    sentence = main._sentences(STEP_OUT_MESSAGE)[0]

    def ask(text):
        return client.post("/speak", json={"session_id": session_id, "text": text, "role": "support"})

    assert ask(sentence).content == MP3 and ask(sentence).content == MP3
    assert support.said == [sentence] and margaret.said == []      # paid for once, never as Margaret
    outcomes = [line["outcome"] for line in log_lines(temp_logs, session_id)]
    assert outcomes == ["ok", "cached"]
    assert ask("Say anything I like.").status_code == 422           # not an open loudspeaker
    assert main.SESSIONS[session_id].voice_chars == 0               # not charged to the session
    assert len(main._sentences(STEP_OUT_MESSAGE)) > 1 and all(
        len(s) <= config.VOICE_MAX_CHARS_PER_REQUEST for s in main.support_sentences()
        if s in main._sentences(STEP_OUT_MESSAGE))


def test_support_voice_is_a_different_voice_from_margarets(monkeypatch):
    monkeypatch.setattr(config, "VOICE_PROVIDER", "deepgram")
    monkeypatch.setenv("DEEPGRAM", "k")
    assert voice.make_voice(None).model != voice.make_voice(None, support=True).model
