# Blueprint — "Margaret" voice role-play prototype

Status: APPROVED by Chaitanya on 23 Dec 2026, with the latency plan in section e added at his request.

Data stage: there is no dataset. The only "data" is the scenario set we write ourselves
(synthetic student lines with labels), which doubles as the eval.

## a. Diagram

```mermaid
flowchart TD
    A[Student speaks] --> B[POST /transcribe: Deepgram Nova-3<br/>one retry; then the browser recogniser;<br/>typed input always works]
    B --> C[POST /turn/stream<br/>session id + text]
    C --> D[Keyword check<br/>explicit self-harm words]
    D --> E[Classifier call<br/>distress? tone? behaviours?]
    D -->|hit: always pauses| W{Classifier, or the<br/>'she said' pattern if it is down:<br/>is it a quote?}
    W -->|own words| S
    W -->|quote: standard wording| S
    E -->|call failed| S2[TECHNICAL PAUSE<br/>line could not be checked<br/>Margaret is not called]
    E -->|distress = yes or unsure| S[STEP OUT<br/>fixed trainer message<br/>role-play paused]
    E -->|no distress| F[Code updates trust score 0 to 10<br/>capped at 8 until the student asks<br/>about the wash and shows consent]
    S2 --> M
    F --> G[Margaret call<br/>persona + trust band + full transcript]
    G -->|failed after retry| G2[Fixed in-character holding line<br/>'Sorry dear, say that again?']
    G --> H[Reply text streamed to browser]
    G2 --> H
    H --> I[POST /speak per sentence: Deepgram voice<br/>browser voice if a clip fails]
    I --> J{End?<br/>student clicks End,<br/>agreement, or turn cap}
    J -->|no| A
    J -->|yes| K[Feedback call<br/>transcript + per-turn labels]
    K --> L[Feedback card:<br/>communication, consent, dignity]
    S --> M{Student chooses}
    M -->|Resume| A
    M -->|End session| K2[No scoring feedback<br/>trainer message stays on screen]
```

## b. Components

| Component | Job | Choice | Why | In → Out |
|---|---|---|---|---|
| Web page | Mic button, transcript, feedback card (the trust score is not shown to the student) | One static HTML + JS file | M1; smallest interface that shows the behaviour | voice → text; text → voice |
| Speech-to-text | Turn speech into text | Deepgram Nova-3 through `POST /transcribe` (`app/stt.py`); browser Web Speech API as fallback (changed 25 Dec, see the end of this file) | The browser recogniser cut lines off after one word; typed box if all else fails | audio → text |
| Text-to-speech | Speak Margaret's reply | Deepgram "Diane" through `POST /speak` (`app/voice.py`); browser `speechSynthesis` as fallback (changed 25 Dec) | A natural voice; the browser voice keeps M1 alive when the provider fails | text → audio |
| API server | Hold sessions, run the turn pipeline | Python, FastAPI, pydantic | Typed boundaries; keys stay server-side | HTTP JSON |
| Orchestrator | Order of steps per turn | Fixed workflow in code, no agent loop | Steps are known in advance; nothing for a model to plan | turn text → reply |
| Session state | See table below | In-memory dict keyed by session id | Sessions last minutes; a restart losing them is acceptable for a prototype | — |
| Keyword backstop | Catch explicit self-harm words even if the model call fails | Short regex list | M5 must not depend on one API call | text → hit / no hit |
| Classifier | Label the student's line: distress (yes / unsure / no), tone, behaviours (asked permission, offered choice, acknowledged feelings, gave an order, ignored a refusal…) | One structured-output call, small fast model (Claude Haiku 5.5) | M4 and M5; a separate call means Margaret never answers a distressed student | text + last 4 turns → typed labels |
| Trust score | Turn labels into Margaret's mood | Code: integer 0–10, starts at 3, fixed points per behaviour | M4; arithmetic in code is explainable and testable, a prompt is not | labels → trust + band |
| Margaret | Speak in character | One call (Claude Haiku 5.5, low effort, streamed; changed from Opus 5.6 on 23 Dec after measuring first-token time), prompt = persona + current trust band + full transcript | M2, M3; a 12-turn transcript is small, so full history is the simplest memory that works | state → 1–3 spoken sentences |
| Step-out | Leave the role-play | Hand-written message, not model-generated; role-play pauses until the student chooses | M5; safety wording should never vary | — → fixed text |
| Feedback | Short feedback at the end | One structured-output call with a written rubric; each point cites a turn number | M6; traceable to the transcript | transcript + labels → feedback schema |
| Telemetry | One JSON line per step | Standard library logging | Diagnose a bad turn from the log; cost per session from token counts | — → `logs/*.jsonl` |
| Evals | Scripted scenarios through the text pipeline | pytest + a small runner writing a results file | Acceptance checks 2–5 without a microphone | scenario file → pass/fail table |

### State (one object per session)
| Field | Written by | Meaning |
|---|---|---|
| `session_id` | server | Follows every log line |
| `turns` | server | Ordered list of student and Margaret lines, numbered |
| `labels` | classifier | Per student turn: tone, behaviours, distress |
| `trust` | trust-score code | 0–10 |
| `status` | orchestrator | `active` / `paused_for_support` / `ended` |
| `usage` | server | Tokens and latency per call, for the cost figure |

### Trust bands (what Margaret is told)
0–2 frightened, refuses, may ask for her daughter · 3–5 wary, deflects, repeats herself ·
6–8 warming, asks questions, bargains ("not a shower, a wash") · 9–10 agrees on her terms.
Accepting her "no" raises trust. Repeating the demand lowers it.

## c. Alternative we rejected
A single speech-to-speech realtime model doing everything. It would sound more natural and answer
faster. We rejected it because the distress route and the tone rule would live inside one prompt,
where we cannot test them with text scripts or explain why a turn went the way it did; it also
costs more per minute. Quality of voice: better. Latency: better. Cost: worse. Control and
testability: much worse, and M4 and M5 are the requirements a reviewer will probe.

## d. Scope
- Built now: everything in the diagram, browser voices, six or more scripted scenarios, cost printout.
- After must-haves are verified: a natural cloud voice; a model comparison on the scenario set.
- Design note only: hosting, storing sessions, trainer dashboard, tone-of-voice distress detection.

## e. Risks
1. Voice latency. Two model calls in a row may make Margaret slow to answer. Check: latency logged
   per call; if p50 is over about 3 s, move Margaret to a faster model and compare on the scenarios.
2. Distress misfires in either direction. Check: labelled distress and non-distress lines in the
   eval; "unsure" is routed to step-out by design.
3. Browser speech support. Web Speech API works in Chrome and Edge, not reliably elsewhere, and
   sends audio to the browser vendor. Check: typed fallback; stated in the README and the note.

### Latency plan (prepared before we measure)
Target: from the end of the student's speech to Margaret's first spoken word, p50 under 2.5 s and
p95 under 4 s. Every call logs time-to-first-token and total time, so we know which step is slow.
Built in from the start, because they cost nothing:
- Model per step lives in one config file, so a swap is a one-line change.
- Margaret's reply is streamed and capped at 1 to 3 sentences; the page starts speaking the first
  sentence while the rest is still arriving.
- The persona prompt is a fixed prefix so it can be cached.

If the target is missed, take these steps in order, one per ITERATE round, rerunning the scenarios:
| Step | Change | Costs us |
|---|---|---|
| L1 | Move Margaret to a faster model. DONE 23 Dec: now Claude Haiku 5.5. If the scenarios show the character slipping, move up to Claude Sonnet 5.6 | Possibly weaker character; the scenario set decides |
| L2 | Play an instant in-character filler ("Hmm… what's that, dear?") while the reply is generated | Nothing real; an 82-year-old pausing is in character |
| L3 | Run the classifier and Margaret at the same time; throw Margaret's reply away if distress is flagged | Her reaction to tone lags one turn. Changes the architecture, so needs re-approval |
| L4 | Merge classifier and Margaret into one call | Loses the separate safety check. Last resort; needs re-approval |

The distress check is never removed or delayed to save time.

Also needed: Claude API access with credits.

## f. Spec coverage
| Must-have | Delivered by |
|---|---|
| M1 voice in, voice out | Web page, speech-to-text, text-to-speech |
| M2 stays in character | Margaret prompt; scenario "drop the act" |
| M3 remembers | Full transcript in every Margaret call; memory scenario |
| M4 reacts to tone | Classifier → trust score → trust band in Margaret's prompt |
| M5 steps out, points to trainer | Keyword backstop + classifier → fixed step-out message |
| M6 feedback | Feedback call with rubric and turn citations |

## Slices (after approval)
1. Text-only turn: server, state, Margaret call, log line. Smallest end-to-end path.
2. Classifier + trust score + scenarios for tone.
3. Distress route + scenarios for distress.
4. Feedback call + schema check.
5. Web page with microphone and speech output.
6. README, cost figure, one-page note, demo outline.

## Changes since approval (23 Dec 2026) — NOT YET APPROVED

Built while Chaitanya was away. Each is small; each needs his yes or a revert.

| Change | Why | Where |
|---|---|---|
| Two step-out messages instead of one: a standard one, and an urgent one for explicit self-harm words that also names emergency help | A single wording could not fit both "this feels hard" and "I want to die" | `app/prompts.py` |
| Feedback model set to Claude Opus 5.6 (blueprint named none) | One call, nobody waiting, needs judgement | `app/config.py` |
| Server-side refusal fallback on the Margaret call | A refused reply falls back instead of failing | `app/llm.py` |
| `/session/{id}/timing` endpoint; state fields `step_outs`, `last_wait_ms` | Measures real wait from end of speech to first sound | `app/main.py`, `app/schemas.py` |
| One turn at a time per session (a lock) | Verifier found overlapping requests could leave a distressed line in the scene | `app/pipeline.py` |
| Agreement and the 14-turn cap suggest ending; the cap also refuses further turns | Lets the student decide when to stop | `app/main.py` |
| A notice and a Start button before the microphone is used | Fresh-eyes review: no disclosure of where speech goes | `web/index.html` |

## Open decision raised by the fresh-eyes review

Box E2 above says a failed classifier call is treated as neutral and Margaret carries on. The
requirements say "when unsure, the app steps out". With the classifier down, only the keyword
list protects M5, and it caught 0/14 held-out distress lines. Proposed change: after the SDK's
one retry, treat a failed classifier call as "unsure" and step out with a plain technical-pause
message. Cost: during a model outage every turn pauses instead of continuing.

**Approved by Chaitanya on 24 Dec 2026 and built.** Box E2 now reads: classifier call failed
(after the SDK's one retry) → fixed technical-pause message, session paused, Margaret not called.
A backup on a second model (Sonnet) was built and removed the same day at his call: it shares the
same key and API, so it only helps in model-specific failures, and no classifier failure has been
observed in a few hundred calls. A second-provider fallback is a production design note. A student who ends from a technical pause still gets feedback on the checked turns.
Built 24 Dec (item 2): a keyword hit always pauses; the wording is urgent unless the classifier
reads the line as not about the student, in which case the standard message is used. Classifier
down: `reported_speech` in `app/safety.py` picks. Cost: about 1 s before the message.
Also approved the same day; this sentence lists the full set, items 3 and 4 not yet built: on a keyword hit the classifier (or, when it is down, a
narrow "she said" pattern) chooses urgent or gentle wording; an agreement gate
(`asked_about_wash` plus a consent behaviour); a `shamed_her` label.

## Change requested by Chaitanya on 25 Dec 2026: Margaret's voice from a provider

- New component, backend track, `app/voice.py` + `POST /speak`, `GET /voice` in `app/main.py`:
  the page sends each sentence of Margaret's reply to our server, which asks Deepgram or
  ElevenLabs for MP3 and returns it. Keys stay on the server.
- Choice: `VOICE_PROVIDER`, else the first provider with a key (Deepgram, then ElevenLabs), else
  the browser voice. Why Deepgram first: it lists a British, mature, female voice.
- Failure path: any provider error, a missing key, or the per-session character limit makes the
  page say that sentence, and the rest of the session, with the browser voice.
- The support message always uses the browser voice, so a pause never sounds like Margaret.
- Only Margaret's words go to the provider. Log line per sentence: step `tts`, provider, characters,
  latency, outcome. No text.
- NOT YET RUN against a real provider: Chaitanya asked that no voice credits be spent on tests.
  Offline tests only (`tests/test_voice.py`). The first real call is his, in the browser.
- Still to build if he wants it: speech-to-text through Deepgram (`/transcribe`).

## Changes requested by Chaitanya later on 25 Dec 2026

- Margaret's voice: Deepgram "Diane" (`flux-diane-en`, served from `/v2/speak`), his choice by ear.
- Speech-to-text through Deepgram, backend track, `app/stt.py` + `POST /transcribe`: the page
  records one line (until a 2-second pause or a second button press) and the server returns the
  text. Why: the browser's recogniser cut him off after the first word. Fallback: any failure
  switches the page back to the browser's recogniser. Guards: 2 MB per clip, 12 MB per session.
- Automatic interrupt, frontend track, `web/index.html`: with the microphone open, sustained
  speech over Margaret stops her and starts listening. Checkbox to turn it off. Known limits:
  speakers can make her interrupt herself; the first 0.3 s of an interrupting line is not recorded.
- None of this has been run against a real provider by TEMPO (no voice credits spent on tests);
  checked offline and in the pane with a synthetic microphone and stand-in services.
- Pause message voice, backend track, `app/main.py` `speak_support`: a second provider voice
  reads the fixed pause messages only (any other text is refused), audio made once and kept in
  `voice_cache/`. Why: the browser voice was jarring next to Diane, and the message must not sound
  like Margaret. Fallback: the browser voice.
- The two checkboxes became one hands-free switch (on by default with Deepgram listening):
  listening starts when the student speaks, and stops Margaret if she is talking.

## Fix rounds of 25 Dec 2026 (evening), after the audit in `docs/problem-list.md`

Interfaces for all of this are in `docs/contracts.md`. These supersede the failure paths written
above where they differ.

- Self-harm keyword route: the classifier only chooses the wording, and that wait is capped at
  3 seconds; past it the "she said" pattern chooses. Why: the student must not wait up to 40 s.
- Line length: 1,200 characters (a 45-second clip at fast speech fits). A longer transcript drops
  whole sentences from the middle and always keeps sentences the keyword check fires on.
- Listening: the server retries once on a network error or provider 5xx. The page switches to the
  browser recogniser only after two failures in a row; a new conversation goes back to Deepgram.
- Hands-free: two rolling recorders keep about half a second of lead-in so the first word is not
  lost; a line spoken while Margaret is thinking is held and sent next; only a transcript with
  words stops her reply, noise alone does not.
- Undo: `POST /session/{id}/retract` removes the latest exchange and restores trust and counted
  behaviours. Why: a misheard line should not be scored.
- Voice: cap raised to 4,000 characters a session; one failed clip uses the browser voice for
  that sentence only, two in a row for the rest of the session, and the student is told once.
- The pause message is read by a second provider voice (cached), not the browser voice as the
  25 Dec morning section says.
- Session cost: every end response carries Claude, listening and voice cost (`app/cost.py`,
  prices in `app/config.py`), shown under the feedback card.
- `POST /turn` on a paused or ended session answers 409, never 500. Ending with nothing left to
  review no longer says the student said nothing.
- Not proven with a real microphone or the real speech services at the time of writing.
