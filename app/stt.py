"""Speech-to-text through Deepgram (audio in, text out).

Deterministic plumbing: one wrapped HTTP call with a timeout and a typed error, so the page can
fall back to the browser's own recognition. The audio is passed straight through and is never
written to disk or to the log.
"""
from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from app import config
from app.voice import VoiceError

# Accent codes sent as they are; any other English accent is sent as plain "en".
# en-IN and en-GB were accepted by a real call on 25 Dec 2026; the others are from the docs.
_REGIONAL = {"en-GB", "en-IN", "en-US", "en-AU"}


@dataclass
class Heard:
    text: str
    confidence: float
    duration_s: float
    words: int


def deepgram_language(accent: str) -> str:
    return accent if accent in _REGIONAL else "en"


def parse_listen(body: dict) -> Heard:
    """Pull the transcript out of Deepgram's reply. Silence comes back as an empty transcript."""
    try:
        best = body["results"]["channels"][0]["alternatives"][0]
        return Heard(text=(best.get("transcript") or "").strip(),
                     confidence=float(best.get("confidence") or 0.0),
                     duration_s=float(body.get("metadata", {}).get("duration") or 0.0),
                     words=len(best.get("words") or []))
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as error:
        raise VoiceError("unexpected_reply") from error


def retryable(error: VoiceError) -> bool:
    """A second try can help after a dropped connection or a provider 5xx. It cannot help after
    a timeout (the student has waited long enough), bad audio, a bad key or a rate limit."""
    return error.kind == "network" or error.kind.startswith("http_5")


class DeepgramEar:
    provider = "deepgram"

    def __init__(self, client: httpx.AsyncClient, key: str, model: str = "",
                 fresh_client: Callable[[], httpx.AsyncClient] | None = None):
        """`fresh_client` makes the client used for the retry. A network error is most often a
        kept-alive connection the provider has already closed, and the shared pool may hold more
        of those, so the retry goes out on a new connection. Without it (tests) the retry uses
        `client` again."""
        self._client, self._key = client, key
        self._fresh_client = fresh_client
        self.model = model or config.DEEPGRAM_LISTEN_MODEL
        self.last_latency_ms = 0  # all attempts and the wait between them
        self.last_attempts = 0

    async def transcribe(self, audio: bytes, content_type: str, accent: str) -> Heard:
        """Audio in, text out. One retry after a short wait on a network error or a 5xx."""
        started = time.perf_counter()
        self.last_attempts = 0
        try:
            while True:
                self.last_attempts += 1
                try:
                    if self.last_attempts == 1 or self._fresh_client is None:
                        return await self._once(self._client, audio, content_type, accent)
                    async with self._fresh_client() as client:
                        return await self._once(client, audio, content_type, accent)
                except VoiceError as error:
                    if self.last_attempts >= config.STT_MAX_ATTEMPTS or not retryable(error):
                        raise
                await asyncio.sleep(config.STT_RETRY_WAIT_S)
        finally:
            self.last_latency_ms = int((time.perf_counter() - started) * 1000)

    async def _once(self, client: httpx.AsyncClient, audio: bytes, content_type: str,
                    accent: str) -> Heard:
        try:
            response = await client.post(
                "https://api.deepgram.com/v1/listen",
                params={"model": self.model, "language": deepgram_language(accent),
                        "smart_format": "true"},
                headers={"Authorization": f"Token {self._key}", "Content-Type": content_type},
                content=audio, timeout=config.VOICE_TIMEOUT_S)
        except httpx.TimeoutException as error:
            raise VoiceError("timeout") from error
        except httpx.HTTPError as error:
            raise VoiceError("network") from error
        if response.status_code == 429:
            raise VoiceError("rate_limited")
        if response.status_code in (401, 402, 403):
            raise VoiceError("bad_key_or_no_credit")
        if response.status_code == 400:
            raise VoiceError("bad_audio")
        if response.status_code != 200:
            raise VoiceError(f"http_{response.status_code}")
        try:
            return parse_listen(response.json())
        except ValueError as error:
            raise VoiceError("unexpected_reply") from error


def listener_name() -> str:
    """Who turns the student's speech into text: Deepgram when there is a key (unless
    LISTEN_PROVIDER says "browser"), else the browser's own recognition."""
    if config.LISTEN_PROVIDER == "browser":
        return "browser"
    return "deepgram" if os.environ.get("DEEPGRAM") else "browser"


def make_ear(client: httpx.AsyncClient) -> DeepgramEar | None:
    if listener_name() != "deepgram":
        return None
    return DeepgramEar(client, os.environ["DEEPGRAM"], fresh_client=httpx.AsyncClient)
