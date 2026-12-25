"""Margaret's voice from a speech provider (text in, MP3 out).

Deterministic plumbing, no model logic: one wrapped HTTP call per provider with a timeout and a
typed error, so the caller can fall back to the browser's own voice. Only Margaret's reply text
is sent to the provider; the student's words and voice never go through here.
"""
from __future__ import annotations

import os
import time
from typing import Protocol

import httpx

from app import config


class VoiceError(Exception):
    """A provider call failed. `kind` is short and safe to log (no text, no key)."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


class Voice(Protocol):
    provider: str
    model: str
    last_latency_ms: int

    async def speak(self, text: str) -> bytes: ...


async def _post_for_audio(client: httpx.AsyncClient, url: str, *, params: dict, headers: dict,
                          body: dict) -> bytes:
    try:
        response = await client.post(url, params=params, headers=headers, json=body,
                                     timeout=config.VOICE_TIMEOUT_S)
    except httpx.TimeoutException as error:
        raise VoiceError("timeout") from error
    except httpx.HTTPError as error:
        raise VoiceError("network") from error
    if response.status_code == 429:
        raise VoiceError("rate_limited")
    if response.status_code in (401, 403):
        raise VoiceError("bad_key_or_no_credit")
    if response.status_code != 200:
        raise VoiceError(f"http_{response.status_code}")
    if not response.content:
        raise VoiceError("empty_audio")
    return response.content


class DeepgramVoice:
    provider = "deepgram"

    def __init__(self, client: httpx.AsyncClient, key: str, model: str = ""):
        self._client, self._key = client, key
        self.model = model or config.DEEPGRAM_VOICE
        self.last_latency_ms = 0

    async def speak(self, text: str) -> bytes:
        started = time.perf_counter()
        # Deepgram serves its newer "flux-" voices from /v2/speak and the "aura-" ones from /v1.
        version = "v2" if self.model.startswith("flux-") else "v1"
        try:
            return await _post_for_audio(
                self._client, f"https://api.deepgram.com/{version}/speak", params={"model": self.model},
                headers={"Authorization": f"Token {self._key}"}, body={"text": text})
        finally:
            self.last_latency_ms = int((time.perf_counter() - started) * 1000)


class ElevenLabsVoice:
    provider = "elevenlabs"

    def __init__(self, client: httpx.AsyncClient, key: str, voice_id: str = "", model: str = ""):
        self._client, self._key = client, key
        self._voice_id = voice_id or config.ELEVENLABS_VOICE_ID
        self.model = model or config.ELEVENLABS_MODEL
        self.last_latency_ms = 0

    async def speak(self, text: str) -> bytes:
        started = time.perf_counter()
        try:
            return await _post_for_audio(
                self._client,
                f"https://api.elevenlabs.io/v1/text-to-speech/{self._voice_id}/stream",
                params={"output_format": "mp3_44100_128"}, headers={"xi-api-key": self._key},
                body={"text": text, "model_id": self.model})
        finally:
            self.last_latency_ms = int((time.perf_counter() - started) * 1000)


def provider_name() -> str:
    """Which voice to use: VOICE_PROVIDER if set, else the first provider that has a key,
    else the browser's own voice (free, no key)."""
    wanted = config.VOICE_PROVIDER
    has = {"deepgram": bool(os.environ.get("DEEPGRAM")),
           "elevenlabs": bool(os.environ.get("ELEVEN_LABS"))}
    if wanted in has:
        return wanted if has[wanted] else "browser"
    if wanted == "browser":
        return "browser"
    return next((name for name in ("deepgram", "elevenlabs") if has[name]), "browser")


def make_voice(client: httpx.AsyncClient, support: bool = False) -> Voice | None:
    """Margaret's voice, or with support=True the second voice used for the pause message."""
    name = provider_name()
    if name == "deepgram":
        return DeepgramVoice(client, os.environ["DEEPGRAM"],
                             model=config.DEEPGRAM_SUPPORT_VOICE if support else "")
    if name == "elevenlabs":
        return ElevenLabsVoice(client, os.environ["ELEVEN_LABS"],
                               voice_id=config.ELEVENLABS_SUPPORT_VOICE_ID if support else "")
    return None
