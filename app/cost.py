"""What one session cost across the three paid services (contract section 5).

Plain arithmetic, no web server and no model: the counts come from session state and the prices
from the two tables in app/config.py. Money is rounded to 6 places.
"""
from __future__ import annotations

from app import config
from app.schemas import SessionCost, SessionState


def listen_usd(seconds: float, provider: str) -> float:
    """Seconds of audio the listening provider reported, at its price per minute."""
    return round(max(seconds, 0.0) / 60 * config.LISTEN_USD_PER_MINUTE.get(provider, 0.0), 6)


def voice_usd(chars: int, provider: str) -> float:
    """Characters sent to the voice provider, at its price per 1,000 characters."""
    return round(max(chars, 0) / 1000 * config.VOICE_USD_PER_1K_CHARS.get(provider, 0.0), 6)


def session_cost(state: SessionState, listen_provider: str, voice_provider: str) -> SessionCost:
    """The `cost` object of the end response. `voice_chars` is Margaret's sentences plus any
    pause-message audio that was freshly made for this session (not audio reused from disk).
    A provider missing from a price table costs 0 rather than failing the end of a session."""
    chars = state.voice_chars + state.support_voice_chars
    seconds = round(state.listen_seconds, 2)
    claude = state.cost_usd
    listening = listen_usd(seconds, listen_provider)
    speaking = voice_usd(chars, voice_provider)
    return SessionCost(
        claude_usd=claude, listen_usd=listening, voice_usd=speaking,
        total_usd=round(claude + listening + speaking, 6),
        listen_seconds=seconds, voice_chars=chars,
        listen_provider=listen_provider, voice_provider=voice_provider,
    )
