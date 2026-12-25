"""HTTP entry point. Run with: uvicorn app.main:app"""
from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from collections.abc import AsyncIterator

import anthropic
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, StringConstraints
from typing import Annotated, Literal

from app import config
from app.cost import session_cost
from app.feedback import end_session
from app.llm import (ClaudeClassifier, ClaudeFeedback, ClaudeMargaret, FeedbackWriter,
                     MargaretSpeaker, StudentClassifier, new_client)
from app.pipeline import (RetractError, TurnLimitReached, clean_reply, resume, retract,
                          session_lock, turn_in_lock, wait_ms)
from app.prompts import STEP_OUT_MESSAGE, STEP_OUT_MESSAGE_UNCHECKED, STEP_OUT_MESSAGE_URGENT
from app.safety import keep_within
from app.schemas import CallRecord, FeedbackResponse, SessionState, TurnRequest, TurnResponse
from app.telemetry import log_step
from app.stt import DeepgramEar, make_ear
from app.voice import Voice, VoiceError, make_voice, provider_name

app = FastAPI(title="Margaret role-play")


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, error: RequestValidationError) -> JSONResponse:
    """FastAPI's usual 422 body. The one difference: when the rejected input cannot itself be
    written as UTF-8 (a lone surrogate), echoing it back would turn the 422 into a 500, so the
    echoed input is left out."""
    errors = jsonable_encoder(error.errors(), custom_encoder={ValueError: str})
    try:
        json.dumps(errors, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        errors = [{key: value for key, value in item.items() if key not in ("input", "ctx")}
                  for item in errors]
    return JSONResponse(status_code=422, content={"detail": errors})

# Sessions live in memory: they last minutes and a restart losing them is acceptable here.
SESSIONS: dict[str, SessionState] = {}
FEEDBACK: dict[str, FeedbackResponse] = {}
_client: anthropic.AsyncAnthropic | None = None


def get_client() -> anthropic.AsyncAnthropic:
    """One shared connection pool for the whole server."""
    global _client
    if _client is None:
        _client = new_client()
    return _client


# A fresh wrapper per turn: each one holds the timing of its own call, so two sessions
# talking at the same moment cannot mix up their numbers.
def get_speaker() -> MargaretSpeaker:
    return ClaudeMargaret(get_client())


def get_classifier() -> StudentClassifier:
    return ClaudeClassifier(get_client())


def get_feedback_writer() -> FeedbackWriter:
    return ClaudeFeedback(get_client())


@app.post("/session")
def create_session() -> dict[str, str]:
    session_id = uuid.uuid4().hex[:12]
    SESSIONS[session_id] = SessionState(session_id=session_id)
    return {"session_id": session_id}


def _session(session_id: str) -> SessionState:
    state = SESSIONS.get(session_id)
    if state is None:
        raise HTTPException(404, "Unknown session. Create one with POST /session.")
    return state


@app.post("/session/{session_id}/resume")
def resume_session(session_id: str) -> dict[str, str]:
    """After a step-out: the student chooses to carry on with the practice."""
    state = _session(session_id)
    if state.status != "paused_for_support":
        raise HTTPException(409, f"Session is {state.status}, not paused.")
    resume(state)
    return {"session_id": session_id, "status": state.status}


class RetractResponse(BaseModel):
    status: Literal["active"]
    turn: int  # the last turn that remains, 0 if none
    trust: int


@app.post("/session/{session_id}/retract", response_model=RetractResponse)
async def retract_last_exchange(session_id: str) -> RetractResponse:
    """For a line the recogniser got wrong: remove the latest exchange and put the trust score
    and counted behaviours back. Only the latest exchange, once, while the session is active."""
    state = _session(session_id)
    lock = session_lock(session_id)
    if lock.locked():  # refused, not queued: the exchange to take back is not finished yet
        raise HTTPException(409, "A turn is in progress. Try again when Margaret has replied.")
    async with lock:
        try:
            remaining = retract(state)
        except RetractError as error:
            raise HTTPException(409, str(error))
    return RetractResponse(status="active", turn=remaining, trust=state.trust)


@app.post("/turn", response_model=TurnResponse)
async def turn(request: TurnRequest) -> TurnResponse:
    state = _session(request.session_id)
    if refusal := _refusal(state):
        raise HTTPException(409, refusal)
    request_id = uuid.uuid4().hex[:12]
    # The lock is taken here, not inside the pipeline, so the session can be checked again once
    # this request has it: a request that queued behind a turn which paused or ended the session
    # is refused with 409 and a reason instead of failing inside the turn.
    async with session_lock(state.session_id):
        if refusal := _refusal(state):
            raise HTTPException(409, refusal)
        # Past the turn limit the line is still checked for distress, and only a line that is
        # not distress is refused (contract section 7, R3-1).
        try:
            async for _ in turn_in_lock(state, request.text, get_speaker(), get_classifier(),
                                        request_id, past_limit=_at_limit(state)):
                pass
        except TurnLimitReached:
            raise HTTPException(409, TURN_LIMIT) from None
        return _turn_response(state, request_id)


def _turn_response(state: SessionState, request_id: str) -> TurnResponse:
    suggest_end = None
    if state.student_turns >= config.MAX_TURNS:
        suggest_end = "turn_limit"
    elif state.status == "active" and config.trust_band(state.trust)[0] == "agrees":
        suggest_end = "agreed"
    return TurnResponse(
        session_id=state.session_id,
        request_id=request_id,
        turn=state.turns[-1].n,
        reply=state.turns[-1].text,
        speaker=state.turns[-1].speaker,
        status=state.status,
        trust=state.trust,
        wait_ms=wait_ms(state),
        suggest_end=suggest_end,
        turns_left=max(0, config.MAX_TURNS - state.student_turns),
        session_cost_usd=state.cost_usd,
    )


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


@app.post("/turn/stream")
async def turn_stream(request: TurnRequest) -> StreamingResponse:
    """Same as /turn, but the reply arrives sentence by sentence so the page can start speaking
    the first sentence while the rest is still being written.

    The body is one JSON object per line:
      {"type": "sentence", "speaker": "margaret" | "support", "text": "..."}
      {"type": "replace", "text": "..."}   the reply failed part-way; say this instead
      {"type": "done", ...}                the same fields as /turn
    """
    state = _session(request.session_id)
    if refusal := _refusal(state):
        raise HTTPException(409, refusal)
    request_id = uuid.uuid4().hex[:12]

    if _at_limit(state):
        # Past the turn limit there is no reply to stream, only a distress check, so it is run
        # here, before the response starts: a line that is not distress can then still be a
        # plain 409, and distress sends the fixed support message as usual.
        async with session_lock(state.session_id):
            if refusal := _refusal(state):
                raise HTTPException(409, refusal)
            try:
                async for _ in turn_in_lock(state, request.text, get_speaker(), get_classifier(),
                                            request_id, past_limit=True):
                    pass
            except TurnLimitReached:
                raise HTTPException(409, TURN_LIMIT) from None
            final = state.turns[-1]
            lines = [_line(type="sentence", speaker=final.speaker, text=sentence)
                     for sentence in _sentences(final.text)]
            lines.append(_line(type="done", **_turn_response(state, request_id).model_dump()))
        return StreamingResponse(iter(lines), media_type="application/x-ndjson")

    async def body() -> AsyncIterator[str]:
        # The lock is held until "done" has been built, so a second request queued on this
        # session cannot change the state this one reports.
        async with session_lock(state.session_id):
            refusal = _refusal(state)
            if refusal:  # the session was paused or ended while this request waited its turn
                yield _line(type="error", detail=refusal, status=state.status)
                return
            raw, sent = "", []
            turn_chunks = turn_in_lock(state, request.text, get_speaker(), get_classifier(),
                                       request_id, past_limit=_at_limit(state))
            while True:
                try:
                    chunk = await anext(turn_chunks)
                except StopAsyncIteration:
                    break
                except TurnLimitReached:
                    # This request queued behind the turn that used the last turn; the response
                    # has already started, so the refusal goes out as an error line.
                    yield _line(type="error", detail=TURN_LIMIT, status=state.status)
                    return
                raw += chunk
                if _open_aside(raw):
                    continue  # wait for the stage direction to close; it is removed, not spoken
                ready = _sentences(clean_reply(raw))[:-1]  # the last one may still be growing
                if ready[:len(sent)] == sent:
                    for sentence in ready[len(sent):]:
                        sent.append(sentence)
                        yield _line(type="sentence", speaker=_reply_speaker(state), text=sentence)
            final = state.turns[-1]
            final_sentences = _sentences(final.text)
            if final_sentences[:len(sent)] == sent:
                for sentence in final_sentences[len(sent):]:
                    yield _line(type="sentence", speaker=final.speaker, text=sentence)
            else:
                # The model call failed after some sentences went out: say the final line instead.
                yield _line(type="replace", speaker=final.speaker, text=final.text)
            done = _line(type="done", **_turn_response(state, request_id).model_dump())
        yield done

    return StreamingResponse(body(), media_type="application/x-ndjson")


TURN_LIMIT = "Turn limit reached. End the session to see your feedback."


def _refusal(state: SessionState) -> str | None:
    """Why this session takes no line at all. The turn limit is not here: a line past the limit
    is still checked for distress before it is refused (see `_at_limit`)."""
    if state.status != "active":
        return f"Session is {state.status}."
    return None


def _at_limit(state: SessionState) -> bool:
    return state.student_turns >= config.MAX_TURNS


def _sentences(text: str) -> list[str]:
    return [s for s in _SENTENCE_END.split(text) if s]


def _open_aside(text: str) -> bool:
    """True while a bracketed or starred stage direction has been opened but not closed."""
    return (text.count("(") > text.count(")") or text.count("[") > text.count("]")
            or text.count("*") % 2 == 1)


def _reply_speaker(state: SessionState) -> str:
    return "support" if state.status == "paused_for_support" else "margaret"


def _line(**fields) -> str:
    return json.dumps(fields) + "\n"


class ClientTiming(BaseModel):
    turn: int
    speech_end_to_audio_ms: int = Field(ge=0, le=120_000)


@app.post("/session/{session_id}/timing")
def client_timing(session_id: str, timing: ClientTiming) -> dict[str, bool]:
    """The page reports how long the student really waited: from the end of their speech to the
    moment Margaret's voice started. This is the number the latency target is about."""
    state = _session(session_id)
    log_step(state.session_id, uuid.uuid4().hex[:12], CallRecord(step="client_timing", model="none"),
             turn=timing.turn, speech_end_to_audio_ms=timing.speech_end_to_audio_ms)
    return {"ok": True}


_voice_http: httpx.AsyncClient | None = None


def get_voice() -> Voice | None:
    """Margaret's voice provider, or None to let the browser speak. A fresh wrapper per call
    (it holds that call's timing) over one shared connection pool."""
    global _voice_http
    if _voice_http is None:
        _voice_http = httpx.AsyncClient()
    return make_voice(_voice_http)


def get_support_voice() -> Voice | None:
    """The second voice, for the pause message."""
    get_voice()
    return make_voice(_voice_http, support=True)


def support_sentences() -> set[str]:
    """The only text the support voice will say: the fixed pause messages, split the same way
    /turn/stream sends them to the page."""
    messages = (STEP_OUT_MESSAGE, STEP_OUT_MESSAGE_URGENT, STEP_OUT_MESSAGE_UNCHECKED)
    return {sentence for message in messages for sentence in [message, *_sentences(message)]}


async def speak_support(state: SessionState, text: str, request_id: str) -> bytes:
    """Fixed text: made once per voice and reused from disk, so it costs credit only the first
    time and is not counted against a session's budget. The session whose request had the audio
    made carries its characters in the session cost; a session served from disk does not."""
    voice = get_support_voice()
    if voice is None:
        raise HTTPException(503, "No voice provider is set up. Use the browser voice.")
    if text not in support_sentences():
        raise HTTPException(422, "The support voice only says the fixed pause message.")
    model = f"{voice.provider}:{voice.model}"
    name = hashlib.sha256(f"{model}|{text}".encode()).hexdigest()[:32] + ".mp3"
    cached = config.VOICE_CACHE_DIR / name
    if cached.exists():
        log_step(state.session_id, request_id, CallRecord(step="tts", model=model, outcome="cached"),
                 chars=len(text), role="support")
        return cached.read_bytes()
    state.support_voice_chars += len(text)  # sent to the provider, so it is in the session cost
    try:
        audio = await voice.speak(text)
    except VoiceError as error:
        log_step(state.session_id, request_id,
                 CallRecord(step="tts", model=model, latency_ms=voice.last_latency_ms,
                            outcome="error", error_type=error.kind), chars=len(text), role="support")
        raise HTTPException(502, f"Voice provider failed ({error.kind}). Use the browser voice.")
    config.VOICE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(audio)
    log_step(state.session_id, request_id,
             CallRecord(step="tts", model=model, latency_ms=voice.last_latency_ms),
             chars=len(text), role="support", audio_bytes=len(audio))
    return audio


class SpeakRequest(BaseModel):
    role: Literal["margaret", "support"] = "margaret"
    session_id: str
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1,
                                           max_length=config.VOICE_MAX_CHARS_PER_REQUEST)]


@app.get("/voice")
def voice_info() -> dict[str, str]:
    """Tells the page whose voice Margaret has, so it knows whether to ask /speak."""
    listen, voice = providers()
    return {"provider": voice, "listen": listen}


def providers() -> tuple[str, str]:
    """(listening provider, voice provider) as resolved now; "browser" means no paid service."""
    return ("deepgram" if get_ear() else "browser",
            provider_name() if get_voice() else "browser")


def get_ear() -> DeepgramEar | None:
    """Speech-to-text provider, or None to let the browser listen."""
    get_voice()  # makes sure the shared connection pool exists
    return make_ear(_voice_http)


@app.post("/transcribe")
async def transcribe(request: Request, session_id: str, language: str = "en") -> dict[str, str]:
    """One recorded student line (the raw audio is the request body) as text. Any failure is a
    plain error status and the page goes back to the browser's own recognition."""
    state = _session(session_id)
    ear = get_ear()
    if ear is None:
        raise HTTPException(503, "No speech-to-text provider is set up. Use the browser.")
    audio = await request.body()
    if not audio:
        raise HTTPException(422, "No audio was sent.")
    if len(audio) > config.LISTEN_MAX_BYTES_PER_CLIP:
        raise HTTPException(413, "That recording is too long. Say one thing at a time.")
    request_id = uuid.uuid4().hex[:12]
    model = f"{ear.provider}:{ear.model}"
    if state.listen_bytes + len(audio) > config.LISTEN_MAX_BYTES_PER_SESSION:
        log_step(state.session_id, request_id, CallRecord(step="stt", model=model, outcome="over_budget"),
                 audio_bytes=len(audio))
        raise HTTPException(429, "Listening budget for this session is used up. Use the browser.")
    state.listen_bytes += len(audio)
    content_type = request.headers.get("content-type", "audio/webm")
    try:
        heard = await ear.transcribe(audio, content_type, language)
    except VoiceError as error:
        log_step(state.session_id, request_id,
                 CallRecord(step="stt", model=model, latency_ms=ear.last_latency_ms,
                            outcome="error", error_type=error.kind),
                 audio_bytes=len(audio), attempts=ear.last_attempts)
        raise HTTPException(502, f"Speech-to-text failed ({error.kind}). Use the browser.")
    # Never a plain cut. A transcript over the turn limit loses whole sentences from its
    # middle, and never a sentence the self-harm keyword check fires on (contract section 1).
    text = keep_within(heard.text, config.MAX_STUDENT_CHARS)
    if math.isfinite(heard.duration_s) and heard.duration_s > 0:
        state.listen_seconds += heard.duration_s  # for the session cost (contract section 5)
    log_step(state.session_id, request_id,
             CallRecord(step="stt", model=model, latency_ms=ear.last_latency_ms,
                        outcome="ok" if heard.text else "no_words"),
             audio_bytes=len(audio), audio_s=round(heard.duration_s, 2), words=heard.words,
             confidence=round(heard.confidence, 3), attempts=ear.last_attempts,
             chars_heard=len(heard.text), chars_returned=len(text))
    return {"text": text}


@app.post("/speak")
async def speak(request: SpeakRequest) -> Response:
    """One sentence of Margaret's reply as MP3. Any failure is a plain error status: the page
    then says the sentence with the browser's own voice, so the conversation never goes silent."""
    state = _session(request.session_id)
    request_id = uuid.uuid4().hex[:12]
    if request.role == "support":
        audio = await speak_support(state, request.text, request_id)
        return Response(content=audio, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})
    voice = get_voice()
    if voice is None:
        raise HTTPException(503, "No voice provider is set up. Use the browser voice.")
    chars = len(request.text)
    if state.voice_chars + chars > config.VOICE_MAX_CHARS_PER_SESSION:
        log_step(state.session_id, request_id,
                 CallRecord(step="tts", model=f"{voice.provider}:{voice.model}", outcome="over_budget"),
                 chars=chars, session_voice_chars=state.voice_chars)
        raise HTTPException(429, "Voice budget for this session is used up. Use the browser voice.")
    state.voice_chars += chars  # counted before the call, so parallel sentences cannot overshoot
    try:
        audio = await voice.speak(request.text)
    except VoiceError as error:
        log_step(state.session_id, request_id,
                 CallRecord(step="tts", model=f"{voice.provider}:{voice.model}",
                            latency_ms=voice.last_latency_ms, outcome="error", error_type=error.kind),
                 chars=chars, session_voice_chars=state.voice_chars)
        raise HTTPException(502, f"Voice provider failed ({error.kind}). Use the browser voice.")
    log_step(state.session_id, request_id,
             CallRecord(step="tts", model=f"{voice.provider}:{voice.model}",
                        latency_ms=voice.last_latency_ms),
             chars=chars, session_voice_chars=state.voice_chars, audio_bytes=len(audio))
    return Response(content=audio, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@app.get("/")
def index() -> FileResponse:
    return FileResponse(config.ROOT / "web" / "index.html")


@app.post("/session/{session_id}/end", response_model=FeedbackResponse)
async def end(session_id: str) -> FeedbackResponse:
    """Close the session and return the feedback card. Ending twice returns the same card."""
    state = _session(session_id)
    # Wait for any turn still in flight, and let only one End build the card: a double click
    # must not pay for two, and a turn that is about to step out must finish stepping out first.
    async with session_lock(session_id):
        first = session_id not in FEEDBACK
        if first:
            FEEDBACK[session_id] = await end_session(state, get_feedback_writer())
        # Worked out on every call, not stored with the card: a sentence may still be sent to
        # the voice provider after the first End, and the card itself must stay the same.
        cost = session_cost(state, *providers())
        if first:
            log_step(session_id, uuid.uuid4().hex[:12], CallRecord(step="session_cost", model="none"),
                     **cost.model_dump())
    return FEEDBACK[session_id].model_copy(update={"cost": cost})
