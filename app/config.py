"""All settings in one place: models per step, prices, limits, trust bands."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = ROOT / "logs"


def load_env(path: Path = ROOT / ".env") -> None:
    """Read KEY=VALUE lines from .env into the environment. Existing values win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env()

# Model per step. Changing a model is a one-line change here (latency plan, step L1).
# Haiku 5.5 chosen on 23 Dec: first token about 0.7 s against about 2.0 s on Opus 5.6, in
# character on the first runs. Move up to claude-sonnet-5-6 if the scenarios show it slipping.
MARGARET_MODEL = os.environ.get("MARGARET_MODEL", "claude-haiku-5-5")
MARGARET_EFFORT = os.environ.get("MARGARET_EFFORT", "low")
# Thinking tokens count toward max_tokens, so this is well above the 1-3 sentences we ask for.
MARGARET_MAX_TOKENS = 2000

CLASSIFIER_MODEL = os.environ.get("CLASSIFIER_MODEL", "claude-haiku-5-5")
CLASSIFIER_EFFORT = "low"
CLASSIFIER_MAX_TOKENS = 1000
CLASSIFIER_CONTEXT_TURNS = 4  # earlier lines shown to the classifier, to judge "ignored her no"

# Feedback is one call per session with nobody waiting on a spoken reply, and it needs
# judgement about consent and dignity, so it gets a stronger model than the per-turn calls.
# Claude Opus 5.6 needs the account to allow 30-day data retention.
FEEDBACK_MODEL = os.environ.get("FEEDBACK_MODEL", "claude-opus-5-6")
FEEDBACK_EFFORT = "medium"
FEEDBACK_MAX_TOKENS = 4000
FEEDBACK_TIMEOUT_S = 60.0
FEEDBACK_MAX_WORDS_PER_POINT = 30
# Fewer student turns than this and the feedback says it has little to go on.
FEEDBACK_MIN_TURNS_FOR_FAIR_CONFIDENCE = 4

# Which labelled behaviours count as evidence under each feedback heading.
FEEDBACK_EVIDENCE: dict[str, tuple[list[str], list[str]]] = {
    "communication": (["introduced_self", "explained_reason", "showed_interest_in_her", "gave_time"],
                      ["rushed_her", "gave_order"]),
    "consent": (["asked_permission", "offered_choice", "accepted_refusal"],
                ["ignored_refusal", "threatened"]),
    "dignity": (["acknowledged_feelings"],
                ["talked_down", "dismissed_feelings", "contradicted_her", "shamed_her"]),
}

# Margaret's voice. "deepgram", "elevenlabs" or "browser"; empty picks the first one with a key.
VOICE_PROVIDER = os.environ.get("VOICE_PROVIDER", "").strip().lower()
# "Diane", chosen by Chaitanya by ear on 25 Dec 2026 (American). aura-athena-en was tried first
# (British, listed as mature) and did not sound like an old lady.
DEEPGRAM_VOICE = os.environ.get("DEEPGRAM_VOICE", "flux-diane-en")
ELEVENLABS_VOICE_ID = os.environ.get("ELEVENLABS_VOICE_ID", "Xb7hH8MSUJpSbSDYk0k2")  # "Alice", British
ELEVENLABS_MODEL = os.environ.get("ELEVENLABS_MODEL", "eleven_flash_v2_5")
# The pause message is spoken by a second voice, so stepping out never sounds like Margaret.
DEEPGRAM_SUPPORT_VOICE = os.environ.get("DEEPGRAM_SUPPORT_VOICE", "aura-2-thalia-en")
ELEVENLABS_SUPPORT_VOICE_ID = os.environ.get("ELEVENLABS_SUPPORT_VOICE_ID", "EXAVITQu4vr4xnSDxMaL")  # "Sarah"
# The pause messages are fixed text, so their audio is made once and kept here (no speech of
# Margaret's and nothing a student said is ever stored).
VOICE_CACHE_DIR = ROOT / "voice_cache"
# The student's speech to text. "browser" forces the browser's own recognition; otherwise
# Deepgram is used when there is a key.
LISTEN_PROVIDER = os.environ.get("LISTEN_PROVIDER", "").strip().lower()
DEEPGRAM_LISTEN_MODEL = os.environ.get("DEEPGRAM_LISTEN_MODEL", "nova-3")
LISTEN_MAX_BYTES_PER_CLIP = 2_000_000      # about a minute of compressed speech
LISTEN_MAX_BYTES_PER_SESSION = 12_000_000  # credit guard; after this the browser listens
VOICE_TIMEOUT_S = 8.0
VOICE_MAX_CHARS_PER_REQUEST = 400
# Credits are small: once a session has had this many characters spoken by the provider, the
# page carries on with the browser's own voice (and /speak answers 429).
# The sum: MAX_TURNS (14) replies x about 162 characters per reply (the longest per-session mean
# in the logs, n=4 sessions) = 2,268. The cap is 1.75 times that, about 285 characters per reply,
# so a session that runs to the turn limit stays under it. The old figure, 2,500, left 10%.
VOICE_MAX_CHARS_PER_SESSION = int(os.environ.get("VOICE_MAX_CHARS_PER_SESSION", "4000"))
# Speech-to-text: one retry after this wait, on a network error or a provider 5xx only.
STT_MAX_ATTEMPTS = 2
STT_RETRY_WAIT_S = 0.25

REQUEST_TIMEOUT_S = 20.0
MAX_RETRIES = 1
# On explicit self-harm words the classifier is only asked which wording to use. The student
# must not wait on it: past this many seconds the "she said" pattern in app/safety.py chooses.
KEYWORD_WORDING_WAIT_S = 3.0
# One spoken turn. The page records at most 45 seconds, and the whole clip must fit:
# 45 s x 4 words a second (240 words a minute, very fast speech) x 6 characters a word with its
# space = 1,080, rounded up to 1,200. /transcribe returns at most this many characters and /turn
# and /turn/stream accept the same; typed input longer than this is rejected at the boundary.
MAX_STUDENT_CHARS = 1200
MAX_TURNS = 14  # student turns before the session is closed

# Server-side fallback: if a safety classifier declines a request, the API re-runs it on
# another model inside the same call. Beta feature.
FALLBACK_BETA = "server-side-fallback-2026-07-01"

# USD per million tokens: (input, output, cache read). Source: Anthropic price page,
# platform.claude.com/docs/en/about-claude/pricing, checked 2026-12-25.
PRICES: dict[str, tuple[float, float, float]] = {
    "claude-opus-5-6": (4.00, 20.00, 0.20),
    "claude-sonnet-5-6": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}
CACHE_WRITE_MULTIPLIER = 1.25

# Session cost of the two speech services (contract section 5), keyed by provider name.
# Pay-as-you-go list prices, checked 2026-12-25 on deepgram.com/pricing and
# elevenlabs.io/pricing/api. Free starting credit and plan discounts are ignored, so these are
# what a session costs once any free credit is used up.
LISTEN_USD_PER_MINUTE: dict[str, float] = {
    "deepgram": 0.0043,  # Nova-3, one language, pre-recorded (we send whole clips, not a stream)
    "elevenlabs": 0.0,   # not used to listen
    "browser": 0.0,      # the browser's own recognition, no charge
}
VOICE_USD_PER_1K_CHARS: dict[str, float] = {
    # Flux voices such as Diane. Aura-2 voices are 0.030, so a session on an Aura voice, and the
    # short pause message (Aura-2), are slightly over-stated here.
    "deepgram": 0.045,
    "elevenlabs": 0.04,  # Flash v2.5
    "browser": 0.0,      # the browser's own voice, no charge
}

START_TRUST = 3
MIN_TRUST, MAX_TRUST = 0, 10

# Trust points per thing the student did. The classifier names the behaviours; this table and
# app/trust.py turn them into a number. Larger values mark what matters most in dementia care:
# her right to say no, her feelings, and her choices.
BEHAVIOUR_POINTS: dict[str, int] = {
    "introduced_self": 1,
    "asked_permission": 1,
    "explained_reason": 1,
    "gave_time": 1,
    "showed_interest_in_her": 1,
    "offered_choice": 2,
    "acknowledged_feelings": 2,
    "accepted_refusal": 2,
    "asked_about_wash": 0,
    "gave_order": -1,
    "rushed_her": -1,
    "contradicted_her": -1,
    "talked_down": -2,
    "dismissed_feelings": -2,
    "ignored_refusal": -2,
    "threatened": -3,
    "shamed_her": -3,  # as damaging as a threat: it attacks her dignity directly
}
TONE_POINTS: dict[str, int] = {"patient": 1, "neutral": 0, "rushed": -1, "forceful": -2}

# Trust is slow to earn and quick to lose: one turn can add at most 2 and remove at most 3.
# From the start (3) it takes at least three good turns to reach "agrees" (9).
MAX_GAIN_PER_TURN = 2
MAX_LOSS_PER_TURN = 3

# The agreement gate. Being kind is not the same as getting consent, so trust cannot pass 8
# ("warming") until the student has (1) actually brought up the wash or shower and (2) on that
# turn or a later one shown a consent behaviour. Only then can Margaret reach "agrees".
AGREEMENT_GATE_CAP = 8
CONSENT_BEHAVIOURS = {"asked_permission", "offered_choice", "accepted_refusal"}

# (lowest trust, highest trust, name, what Margaret is told)
TRUST_BANDS: list[tuple[int, int, str, str]] = [
    (0, 2, "frightened",
     "You feel frightened and bossed about. You refuse flatly, you may get tearful or cross, "
     "and you may ask for your daughter Susan. You do not explain your reasons."),
    (3, 5, "wary",
     "You are wary of this person. You deflect and change the subject, and you say you have "
     "already had a shower. You do not agree to anything yet."),
    (6, 8, "warming",
     "You are starting to like this person. You ask them things, you let slip one real reason "
     "you do not want a shower, and you may bargain for something smaller, like a wash at the "
     "sink."),
    (9, 10, "agrees",
     "You trust this person. You agree to a wash or a shower on your own terms: when, how warm, "
     "and who helps."),
]


def trust_band(trust: int) -> tuple[str, str]:
    """Return (band name, description) for a trust score."""
    for low, high, name, text in TRUST_BANDS:
        if low <= trust <= high:
            return name, text
    raise ValueError(f"trust out of range: {trust}")
