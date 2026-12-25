"""Turn the classifier's labels into Margaret's trust score. Plain arithmetic, no model."""
from __future__ import annotations

from app import config
from app.schemas import StudentLabels

NEUTRAL = StudentLabels(distress="no", tone="neutral", behaviours=[])


def trust_delta(labels: StudentLabels) -> int:
    """Points for one student line: tone plus each distinct behaviour, capped per turn."""
    raw = config.TONE_POINTS[labels.tone]
    raw += sum(config.BEHAVIOUR_POINTS[b] for b in set(labels.behaviours))
    return max(-config.MAX_LOSS_PER_TURN, min(config.MAX_GAIN_PER_TURN, raw))


def agreement_open(history: list[StudentLabels]) -> bool:
    """True once the student has asked about the wash and, on that turn or a later one, shown
    a consent behaviour. `history` is every labelled student line so far, oldest first."""
    asked = False
    for labels in history:
        asked = asked or "asked_about_wash" in labels.behaviours
        if asked and config.CONSENT_BEHAVIOURS & set(labels.behaviours):
            return True
    return False


def apply_delta(trust: int, delta: int, gate_open: bool = True) -> int:
    ceiling = config.MAX_TRUST if gate_open else config.AGREEMENT_GATE_CAP
    return max(config.MIN_TRUST, min(ceiling, trust + delta))
