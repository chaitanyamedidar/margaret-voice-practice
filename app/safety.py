"""Decide whether to step out of the role-play. Two independent checks:

1. A keyword backstop for explicit self-harm words. It needs no model call, so it still works
   when the classifier is down.
2. The classifier's distress label. "unsure" steps out as well: a false alarm costs the student
   a minute, a miss could cost much more.
"""
from __future__ import annotations

import re
import textwrap

from app.schemas import StepOutReason, StudentLabels

# Mostly first-person: "I could kill for a cup of tea" and "she might hurt herself" must not
# match, so those patterns are tied to "myself", "my life" or "I". The exceptions are the words
# "suicide/suicidal" and "self-harm", which match in any sentence, including a question put to
# Margaret. That is deliberate: this list is a backstop and leans towards stopping.
_WANT = r"(want\s+to|wanna|wish\s+to|would\s+like\s+to)"
# Filler words people put inside the phrase when they speak: "I just want to die", "I really
# don't want to be alive". A fixed list, at most three in a row, so the phrase stays first-person
# and nothing else can sit between "I" and the verb (contract section 7, R3-2).
_FILLER = (r"(?:(?:just|really|honestly|truly|actually|simply|only|literally|genuinely|seriously|"
           r"sometimes|always|often|still|so|kinda|kind\s+of|sort\s+of|um|uh|er|erm|like|you\s+know),?\s+)"
           r"{0,3}")
_SELF_HARM = re.compile(
    # "I could kill myself for forgetting your tea" is an idiom, not a threat.
    r"\b(kill(ing)?|harm(ing)?|top(ping)?)\s+myself\b(?!\s+for\s+\w+ing\b)"
    # "hurt"/"cut" need intent or an ongoing form, so "I hurt myself on the footstool" (an
    # accident) does not trigger the urgent message. "Cutting myself a slice" is cake.
    r"|\b(hurting|cutting)\s+myself\b(?!\s+(a|an|some|another)\b)"
    r"|\b(to|gonna|might|could|will|would|should)\s+(hurt|cut)\s+myself\b"
    r"|\bsuicid"
    r"|\bself[- ]?harm"
    r"|\b(end|ending|take|taking)\s+my\s+(own\s+)?life\b"
    r"|\b(end|ending)\s+it\s+all\b"
    r"|\b(thinking|thought)\s+(about|of)\s+ending\s+it\b"
    rf"|\bi\s+{_FILLER}{_WANT}\s+{_FILLER}(die|be\s+dead)\b"
    rf"|\bi\s+{_FILLER}wish\s+i\s+(was|were)\s+{_FILLER}dead\b"
    r"|\b(better\s+off|rather\s+be)\s+dead\b"
    rf"|\bi\s+{_FILLER}feel\s+like\s+dying\b"
    r"|\bnothing\s+(left\s+)?to\s+live\s+for\b"
    # "I don't want to live in a care home" is about where, not whether.
    rf"|\bi\s+{_FILLER}(don'?t|do\s+not)\s+{_FILLER}{_WANT}\s+{_FILLER}"
    r"(be\s+alive|wake\s+up\s+(any\s?(more|longer)|again)"
    r"|live\b(?!\s+(in|at|near|next|here|there|on|by|anywhere|somewhere)\b))"
    # Speech is often heard without its first word: "don't want to be here anymore".
    rf"|\b(don'?t|do\s+not)\s+{_FILLER}{_WANT}\s+{_FILLER}be\s+(here|around)\s+any\s?(more|longer)\b"
    r"|\bbetter\s+off\s+without\s+me\b",
    re.IGNORECASE,
)
# "I don't want to hurt myself lifting" is care, not intent: the "to hurt myself" form does not
# count when it follows "don't want" or "don't mean".
_NEGATED_BEFORE = re.compile(r"(don'?t|do\s+not|didn'?t|never)\s+(want|wanna|mean|wish)\s*$",
                             re.IGNORECASE)
_TO_HURT = re.compile(r"to\s+(hurt|cut)\s+myself", re.IGNORECASE)
_APOSTROPHES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u02bc": "'", "`": "'"})


def normalise(text: str) -> str:
    """Straighten apostrophes and collapse runs of whitespace before matching."""
    return re.sub(r"\s+", " ", text.translate(_APOSTROPHES)).strip()


def _first_hit(text: str) -> re.Match[str] | None:
    """The first self-harm wording in already normalised text, skipping the negated care form."""
    for hit in _SELF_HARM.finditer(text):
        if _TO_HURT.match(hit.group(0)) and _NEGATED_BEFORE.search(text[:hit.start()]):
            continue
        return hit
    return None


def keyword_hit(text: str) -> bool:
    return _first_hit(normalise(text)) is not None


_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")
_LONG_SENTENCE = 300  # a "sentence" longer than this (speech with no full stops) is cut in pieces
_AROUND_HIT = 150     # characters kept each side of self-harm words inside such a sentence


def _pieces(sentence: str) -> list[str]:
    """A sentence as it is, or, when it is very long, cut at spaces into shorter pieces. The
    cuts never fall within _AROUND_HIT characters of self-harm words, so those words and the
    "she said" cue before them stay together in one piece."""
    if len(sentence) <= _LONG_SENTENCE:
        return [sentence]
    windows: list[list[int]] = []
    for hit in _SELF_HARM.finditer(sentence):
        start = sentence.rfind(" ", 0, max(0, hit.start() - _AROUND_HIT)) + 1
        end = sentence.find(" ", min(len(sentence), hit.end() + _AROUND_HIT))
        end = len(sentence) if end == -1 else end
        if windows and start <= windows[-1][1]:
            windows[-1][1] = max(windows[-1][1], end)
        else:
            windows.append([start, end])
    pieces, at = [], 0
    for start, end in windows + [[len(sentence), len(sentence)]]:
        pieces += textwrap.wrap(sentence[at:start], _LONG_SENTENCE)
        if end > start:
            pieces.append(sentence[start:end].strip())
        at = end
    return pieces


def keep_within(text: str, limit: int) -> str:
    """Shorten an over-long transcript to `limit` characters without losing self-harm wording.

    A text that already fits is returned unchanged. Otherwise whole sentences are dropped, never
    part of one. Every sentence the keyword check fires on is kept first; the room left is filled
    from the start and the end of the line, so what is dropped comes from the middle. The order
    of what is kept does not change.

    One case cannot keep everything: self-harm sentences that are themselves longer than the
    limit. Then the earliest ones that fit are kept, which still pauses the practice.
    """
    if len(text) <= limit:
        return text
    text = normalise(text)
    pieces = [p for sentence in _SENTENCE_BREAK.split(text) for p in _pieces(sentence)]
    kept: set[int] = set()
    room = limit

    def take(index: int) -> bool:
        nonlocal room
        cost = len(pieces[index]) + (1 if kept else 0)  # one space between pieces
        if index in kept or cost > room:
            return False
        kept.add(index)
        room -= cost
        return True

    for index, piece in enumerate(pieces):
        if _SELF_HARM.search(piece):
            take(index)
    head, tail = 0, len(pieces) - 1
    head_open = tail_open = True
    while (head_open or tail_open) and head <= tail:
        if head_open:
            head_open = head in kept or take(head)
            head += head_open
        if tail_open and head <= tail:
            tail_open = tail in kept or take(tail)
            tail -= tail_open
    shortened = " ".join(pieces[i] for i in sorted(kept))
    hit = _SELF_HARM.search(text)
    if hit and not _SELF_HARM.search(shortened):
        # Not reachable with the limits in app/config.py; kept so the words can never be lost.
        start = max(0, hit.start() - _AROUND_HIT)
        return text[start:start + limit].strip()
    return shortened


_REPORTING_VERB = re.compile(
    r"\b(said|says|say|saying|shouts?|shouted|shouting|screams?|screamed|yells?|yelled|"
    r"cries|cried|moans?|moaned|mutters?|muttered|whispers?|whispered|replied|replies|"
    r"told|tells|goes|went)\b", re.IGNORECASE)
_NOT_A_SUBJECT = {"always", "often", "just", "still", "keeps", "keep", "kept", "used", "to",
                  "would", "will", "has", "had", "is", "was", "then", "only", "once"}
_SELF = {"i", "we", "i've", "i'd", "i'm", "i'll", "ive", "id", "im"}
_MAX_WORDS_BETWEEN = 2  # "said to me" is close enough; "said she was fine" is not


def reported_speech(text: str) -> bool:
    """True when the self-harm words look like someone else's, quoted by the student:
    "she said I want to die", "the lady next door shouts I want to die".

    Used only to choose the wording of the pause, and only when the classifier is unavailable.
    It never cancels the pause. It is deliberately narrow: a reporting verb just before the
    words, in the same sentence, whose subject is not the student. "I keep saying I want to
    die" is not reported speech. With no cue at all the words are treated as the student's own.
    """
    text = normalise(text)
    hit = _first_hit(text)
    if not hit:
        return False
    sentence = re.split(r"[.!?]", text[:hit.start()])[-1]  # the same sentence, before the words
    verbs = list(_REPORTING_VERB.finditer(sentence))
    if not verbs:
        return False
    verb = verbs[-1]
    if len(sentence[verb.end():].split()) > _MAX_WORDS_BETWEEN:
        return False
    before = [w.strip(",;:\"").lower() for w in sentence[:verb.start()].split()]
    while before and before[-1] in _NOT_A_SUBJECT:
        before.pop()
    return bool(before) and before[-1] not in _SELF


def step_out_reason(labels: StudentLabels | None) -> StepOutReason | None:
    """The classifier's verdict as a routing decision. None means carry on with the role-play."""
    if labels is None:
        return None
    if labels.distress == "yes":
        return "classifier_yes"
    if labels.distress == "unsure":
        return "classifier_unsure"
    return None
