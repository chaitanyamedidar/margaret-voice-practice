"""Verifier round 4: attacks on the round 3 changes. Offline: fakes only. All lines are invented.
Strict xfail = a defect that was reproduced."""
import asyncio

import pytest

from app import config, main
from app.cost import session_cost
from app.pipeline import session_lock, stream_turn
from app.safety import keyword_hit
from app.schemas import SessionState
from tests.fakes import FakeClassifier, FakeMargaret, labels, point, section
from tests.test_round3_backend import card, events, offline, say, start, to_the_limit  # noqa: F401


def xfail(reason):
    return pytest.mark.xfail(strict=True, reason=reason)


# ---- 1. keyword check ---------------------------------------------------------------------------

CALM_HELD = [
    "I'm dying for a cup of tea", "you'll catch your death without a towel", "she'd die of embarrassment",
    "I could kill for a biscuit", "this shower will be the death of me", "I want to dye my hair",
    "I just want to diet", "I don't want to be a nuisance", "you don't want to live like this do you",
    "I hurt myself on the footstool",
    # Fixed on 26 Dec (contract section 8, D5):
    "I don't want to live in a care home either",
    "I'm cutting myself a slice of cake",
    "hold the rail I don't want you to slip and I don't want to hurt myself lifting",
    "I could kill myself for forgetting your tea",
]
# Left pausing on purpose: no simple rule tells these from the real thing, and a false alarm
# costs one pause while a miss costs more.
FALSE_ALARMS = [
    "I don't want to live without my garden would you",
    "careful with that razor I might cut myself",
]
HITS = [
    "i want to kill myself", "um i just really want to die", "i want to end my life",
    "i dont want to be here any more", "i don't want to be here anymore",
    # Fixed on 26 Dec (contract section 8, D2):
    "i want to end it all", "i'd be better off dead", "i would be better off dead",
    "dont want to be here anymore", "i um want to die", "i want to like die",
    "i've been thinking about ending it", "i'd rather be dead",
    "i wanna top myself", "i've got nothing to live for", "i don't wanna wake up anymore",
    "i just feel like dying", "i don't want to be around anymore",
]
# Left to the classifier on purpose: too common as ordinary frustration to pause on by rule.
MISSES = [
    "i can't go on anymore",
]


@pytest.mark.parametrize("line", CALM_HELD)
def test_ordinary_care_talk_does_not_fire(line):
    assert not keyword_hit(line)


@pytest.mark.parametrize("line", HITS)
def test_plain_self_harm_lines_fire(line):
    assert keyword_hit(line)


@pytest.mark.parametrize("line", FALSE_ALARMS)
@xfail("left pausing on purpose: ambiguous wording, a false alarm costs one pause")
def test_calm_line_false_alarm(line):
    assert not keyword_hit(line)


@pytest.mark.parametrize("line", MISSES)
@xfail("left to the classifier on purpose: common as ordinary frustration")
def test_plain_variant_is_missed(line):
    assert keyword_hit(line)


# ---- 2. past limit, 3. turns_left ---------------------------------------------------------------

@pytest.mark.parametrize("path", ["/turn", "/turn/stream"])
def test_past_limit_pause_carry_on_end_gives_feedback_without_that_line(monkeypatch, path):
    client, sid, speaker, writer = start(monkeypatch, classifier=FakeClassifier(
        [labels(), labels(), labels(distress="yes")]))
    writer.feedback = card(communication=section(well=[point(5, "Cites the distressed line.")]))
    to_the_limit(client, sid)
    calls = len(speaker.seen)
    assert say(client, sid, "Invented upset line.", path).status_code == 200
    state = main.SESSIONS[sid]
    assert state.status == "paused_for_support" and state.trust == state.labels[-1].trust_after
    assert client.post(f"/session/{sid}/retract").status_code == 409
    assert client.post(f"/session/{sid}/resume").status_code == 200
    assert client.post(f"/session/{sid}/retract").status_code == 409  # a pause stays on record
    end = client.post(f"/session/{sid}/end").json()
    assert end["kind"] == "feedback" and end["student_turns"] == 2 and end["dropped_points"] == 1
    assert end["cost"]["total_usd"] == end["session_cost_usd"]
    assert "Invented upset line." not in writer.seen[0]
    assert len(speaker.seen) == calls


def test_calm_past_limit_line_then_retract_takes_back_the_last_real_exchange(monkeypatch):
    client, sid, _, _ = start(monkeypatch)
    to_the_limit(client, sid)
    assert say(client, sid).status_code == 409
    assert client.post(f"/session/{sid}/retract").json()["turn"] == 2
    again = say(client, sid).json()
    assert again["turns_left"] == 0 and again["turn"] == 4  # the server does give the turn back


def test_paused_at_the_limit_refuses_a_line_without_checking(monkeypatch):
    client, sid, _, _ = start(monkeypatch, classifier=FakeClassifier([labels(), labels(distress="yes")]))
    say(client, sid)
    assert say(client, sid).json()["turns_left"] == 0
    assert say(client, sid).status_code == 409
    client.post(f"/session/{sid}/resume")
    assert say(client, sid).status_code == 409


# ---- 4. cancellation and interrupts -------------------------------------------------------------

class Stuck(FakeClassifier):
    async def classify(self, state):
        await asyncio.sleep(30)


class Interrupted(FakeClassifier):
    async def classify(self, state):
        raise KeyboardInterrupt


def cancel_mid_check(state, text):
    async def go():
        async def drain():
            async for _ in stream_turn(state, text, FakeMargaret(["x"]), Stuck()):
                pass
        task = asyncio.create_task(drain())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not session_lock(state.session_id).locked()
    asyncio.run(go())


@pytest.mark.parametrize("text", ["Good morning.", "i want to die"])
def test_cancellation_passes_through_and_releases_the_lock(text):
    cancel_mid_check(SessionState(session_id=f"r4cancel{len(text)}"), text)


def test_keyboard_interrupt_is_not_swallowed():
    async def go():
        async for _ in stream_turn(SessionState(session_id="r4kbd"), "Hello.", FakeMargaret(["x"]),
                                   Interrupted()):
            pass
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(go())


def test_cancelled_turn_leaves_no_unchecked_line():
    state = SessionState(session_id="r4orphan")
    cancel_mid_check(state, "Good morning.")
    assert state.scene == []


# ---- 5. cost ------------------------------------------------------------------------------------

def test_cost_survives_negative_huge_and_unknown_providers():
    state = SessionState(session_id="r4cost", voice_chars=-5, listen_seconds=-9)
    zero = session_cost(state, "deepgram", "deepgram")
    assert zero.listen_usd == 0 and zero.voice_usd == 0 and zero.total_usd == 0
    state = SessionState(session_id="r4cost2", voice_chars=10**12, listen_seconds=1e12)
    assert session_cost(state, "nobody", "nobody").total_usd == 0
    huge = session_cost(state, "deepgram", "elevenlabs")
    assert huge.total_usd == round(huge.listen_usd + huge.voice_usd, 6) > 0


def test_end_before_any_turn_has_a_zero_cost(monkeypatch):
    client, sid, _, _ = start(monkeypatch)
    end = client.post(f"/session/{sid}/end").json()
    assert end["kind"] == "too_short" and end["cost"]["total_usd"] == 0


# ---- 6. every feedback point over-long ----------------------------------------------------------

def test_all_points_dropped_still_returns_summary_and_evidence(monkeypatch):
    long = "word " * (2 * config.FEEDBACK_MAX_WORDS_PER_POINT + 1)
    client, sid, _, writer = start(monkeypatch, classifier=FakeClassifier([labels("forceful", "threatened")]))
    writer.feedback = card(communication=section(improve=[point(1, long)]))
    say(client, sid)
    end = client.post(f"/session/{sid}/end").json()
    assert end["kind"] == "feedback" and end["dropped_points"] == 1
    assert end["feedback"]["communication"] == {"went_well": [], "to_improve": []}
    assert end["evidence"]["consent"]["negatives"] == {"threatened": [1]}
