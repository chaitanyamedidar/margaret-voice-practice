"""Verifier break-tests for POST /turn/stream. Offline, using the fakes."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config, main
from app.prompts import HOLDING_LINE
from app.schemas import TurnRequest
from tests.fakes import FakeClassifier, FakeMargaret, labels


@pytest.fixture(autouse=True)
def temp_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LOG_DIR", tmp_path)


def setup(monkeypatch, margaret, classifier=None):
    monkeypatch.setattr(main, "get_speaker", lambda: margaret)
    monkeypatch.setattr(main, "get_classifier", lambda: classifier or FakeClassifier())
    client = TestClient(main.app)
    return client, client.post("/session").json()["session_id"]


def parse(body: str) -> list[dict]:
    # Split on "\n" only, as the page does; every line must be valid JSON.
    return [json.loads(line) for line in body.split("\n") if line.strip()]


@pytest.mark.parametrize("reply", [
    "I was just sitting here",
    "Mr. Hale... well. I don't know, love.",
    "Well... no. Not today... e.g. later?",
    "No.",
    "No",
    "Hello, dear.\nWho are you?\r\nSit down.",
    'She said "no". So did I.',
    'My Susan says "you must". I say not.',
    '"Hello there. Who are you?"',
    "Back\\slash and a \u2028 separator. Fine.",
    # A quotation that starts a sentence.
    'I told her. "Not today," I said.',
    # A sentence that ends a quotation with a space after the full stop inside it.
    'You sound like Susan. "Have a wash, Mum." That is what she says.',
    # A stage direction holding a full stop (the prompt forbids them; code removes them).
    "(Looks away. Sighs.) No thank you.",
])
def test_sentences_join_to_the_done_reply_without_replace(monkeypatch, reply):
    client, sid = setup(monkeypatch, FakeMargaret([reply]))
    response = client.post("/turn/stream", json={"session_id": sid, "text": "Good morning."})
    assert response.status_code == 200
    events = parse(response.text)
    assert [e["type"] for e in events].count("done") == 1 and events[-1]["type"] == "done"
    assert not [e for e in events if e["type"] == "replace"], events
    joined = " ".join(e["text"] for e in events if e["type"] == "sentence")
    assert joined == events[-1]["reply"]


@pytest.mark.parametrize("reply", ["", "*sighs*", "(She looks away.)"])
def test_reply_with_nothing_to_say_becomes_the_holding_line(monkeypatch, reply):
    client, sid = setup(monkeypatch, FakeMargaret([reply]))
    events = parse(client.post("/turn/stream", json={"session_id": sid, "text": "Hi."}).text)
    spoken = [e for e in events if e["type"] in ("sentence", "replace")]
    # Changed by the builder after the fix: the holding line now arrives as ordinary sentence
    # events (two of them), so compare what is spoken in total rather than the last event.
    assert " ".join(e["text"] for e in spoken) == HOLDING_LINE
    assert events[-1]["reply"] == HOLDING_LINE


# Changed by the builder on 25 Dec: the limit moved from 600 to config.MAX_STUDENT_CHARS (1,200).
@pytest.mark.parametrize("text", ["", "   ", " \n\t ", "x" * (config.MAX_STUDENT_CHARS + 1)])
def test_bad_text_is_422(monkeypatch, text):
    client, sid = setup(monkeypatch, FakeMargaret(["Yes."]))
    assert client.post("/turn/stream", json={"session_id": sid, "text": text}).status_code == 422


def test_unknown_session_404_and_ended_session_409(monkeypatch):
    client, sid = setup(monkeypatch, FakeMargaret(["Yes."]))
    assert client.post("/turn/stream",
                       json={"session_id": "nope", "text": "Hi"}).status_code == 404
    assert client.post(f"/session/{sid}/end").status_code == 200
    assert client.post("/turn/stream", json={"session_id": sid, "text": "Hi"}).status_code == 409


class SlowMargaret(FakeMargaret):
    async def reply(self, state):
        async for chunk in super().reply(state):
            await asyncio.sleep(0.01)
            yield chunk


def test_two_overlapping_requests_keep_their_own_replies(monkeypatch):
    client, sid = setup(monkeypatch, SlowMargaret(["First answer. Yes.", "Second answer. No."]))

    async def run():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            return await asyncio.gather(*[
                http.post("/turn/stream", json={"session_id": sid, "text": t})
                for t in ("Hello one.", "Hello two.")])

    replies = []
    for response in asyncio.run(run()):
        events = parse(response.text)
        joined = " ".join(e["text"] for e in events if e["type"] == "sentence")
        assert joined == events[-1]["reply"]
        replies.append(events[-1]["reply"])
    assert sorted(replies) == ["First answer. Yes.", "Second answer. No."]
    assert [t.speaker for t in main.SESSIONS[sid].turns] == ["student", "margaret"] * 2


class NoTrailingSpaceMargaret(FakeMargaret):
    """Like the real model: the last chunk has no space after it, so the last sentence is the
    tail that the server sends after the turn has finished."""

    async def reply(self, state):
        words = self.replies.pop(0).split(" ")
        for i, word in enumerate(words):
            await asyncio.sleep(0.01)
            yield word if i == len(words) - 1 else word + " "


async def _open(sid: str, text: str):
    response = await main.turn_stream(TurnRequest(session_id=sid, text=text))
    return response.body_iterator


def test_done_event_is_not_taken_from_the_next_queued_request(monkeypatch):
    """The last sentence is written to the socket (an await) before "done" is built. A queued
    request runs in that gap; the first request's "done" must still describe its own turn."""
    _, sid = setup(monkeypatch, NoTrailingSpaceMargaret(["One. Two.", "Three. Four."]))

    async def run():
        first = await _open(sid, "Hello one.")
        second = await _open(sid, "Hello two.")
        lines = [await first.__anext__()]
        queued = asyncio.create_task(second.__anext__())
        await asyncio.sleep(0)
        lines.append(await first.__anext__())  # the tail; the turn lock is now released
        await asyncio.sleep(0.001)             # the network send: the queued request runs
        lines.append(await first.__anext__())  # done
        await queued
        async for _ in second:
            pass
        return [json.loads(line) for line in lines]

    done = asyncio.run(run())[-1]
    assert done["type"] == "done"
    assert (done["reply"], done["speaker"], done["turn"]) == ("One. Two.", "margaret", 2), done


def test_request_queued_behind_a_step_out_does_not_break_the_stream(monkeypatch):
    """Both pass the 'is it active' check; the first pauses the session. The second must get a
    clean refusal or a done event, not an exception after the 200 has been sent."""
    _, sid = setup(monkeypatch, FakeMargaret(["x", "y"]),
                   FakeClassifier([labels(distress="yes")]))

    async def run():
        first = await _open(sid, "I can't do this.")
        second = await _open(sid, "Hello?")
        async for _ in first:
            pass
        return [line async for line in second]

    asyncio.run(run())
