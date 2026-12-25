# Margaret: a voice role-play for care students

A small web prototype. A student talks out loud with "Margaret", a fictional 82-year-old
care-home resident with mild memory loss who does not want a shower. Margaret answers out loud,
stays in character, remembers the conversation, and warms up or shuts down depending on how she
is spoken to. If the student seems genuinely upset, the role-play stops and they are pointed to
their trainer. At the end the student gets short feedback on communication, consent and dignity.

## Links

- **[▶ Watch the demo video (3 minutes)](demo/margaret-demo.mp4)**
  - If GitHub does not play it in the page, use its download button.
  - The student's lines are typed in the video; Margaret's voice is the app's own.
  - What is said and shown: [demo script](docs/demo-script.md).
- **[One-page note](docs/design-note.md)**: design choices, limitations, cost per session, next steps.
- **[Full design](docs/blueprint.md)**: the rejected alternative and the risks.
- Everything here is synthetic. There is no real student or resident data in the repo.

## Architecture

- One student turn, from speech in to speech out.
- Safety is checked before Margaret is ever called.
- The trust score is worked out in code, not by a model.

![Architecture: one student turn from speech in to speech out](docs/architecture.png)

<details>
<summary>Diagram source (Mermaid)</summary>

```mermaid
flowchart TD
    A["Student speaks<br/>(browser page, web/index.html)"] --> B["/transcribe<br/>Deepgram Nova-3, one retry<br/>fallback: browser recogniser or typing"]
    B --> C["/turn/stream<br/>FastAPI, one lock per session"]
    C --> D["Keyword check in code<br/>explicit self-harm words"]
    D -->|hit| S["STEP OUT of the role-play<br/>fixed trainer message, second voice"]
    D -->|no hit| E["Classifier: Claude Haiku<br/>distress, tone, behaviours"]
    E -->|distress yes or unsure| S
    E -->|call failed| P["Technical pause<br/>an unchecked line never reaches Margaret"]
    E -->|no distress| F["Trust score in code, 0 to 10<br/>capped at 8 until a real choice is offered"]
    F --> G["Margaret: Claude Haiku<br/>persona + trust band + full transcript"]
    G --> H["Reply streamed sentence by sentence"]
    H --> I["/speak<br/>Deepgram voice, browser voice if a clip fails"]
    I --> J{"End pressed, agreement<br/>or turn limit?"}
    J -->|no| A
    J -->|yes| K["Feedback: Claude Opus<br/>transcript + per-turn labels<br/>points without a real turn are dropped"]
    K --> L["Feedback card:<br/>communication, consent, dignity"]
    S --> M{"Student chooses"}
    P --> M
    M -->|carry on| A
    M -->|end| N["No scored feedback<br/>trainer message stays on screen"]
    C -.-> T[("logs/&lt;session&gt;.jsonl<br/>one line per step, ids and numbers only")]
```

</details>

## Setup

- Python 3.13.
- Chrome or Edge, for the microphone.
- Node, only for the optional page checks under "Checks".

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Put keys in `.env`:

| Key | Needed? | What it is for |
|---|---|---|
| `ANTHROPIC_API_KEY` | Yes (or run `ant auth login`) | Margaret, the classifier and the feedback |
| `DEEPGRAM` | No | Better listening (Nova-3) and Margaret's voice ("Diane"). Without it the browser listens and speaks, which is free but rougher |
| `ELEVEN_LABS` | No | An alternative voice; set `VOICE_PROVIDER=elevenlabs` |

- With only the Claude key the app still runs end to end, using the browser's own speech.

## Run

```powershell
.\.venv\Scripts\python -m uvicorn app.main:app --port 8000
```

- Open http://localhost:8000 in Chrome or Edge.
- Press **I understand, start the practice** and allow the microphone.
- With a Deepgram key, **hands-free** is ticked by default: the page listens when you talk and
  sends your line after a two-second pause.
- Without one, press the button for each line. You can always type instead.
- Talking over Margaret stops her.
- If the page heard you wrongly, press **That is not what I said** on your last line.
- Press **End and get feedback** when you are done.
- Use headphones if you can: on speakers the microphone may pick up Margaret's own voice.
- Add `?debug=1` to the address to see the trust score and wait times. The session cost is
  shown under the feedback card either way.
- Without a browser: `.\.venv\Scripts\python scripts\say.py "Good morning Margaret, may I come in?"`

## How it works

One fixed pipeline per student line (no agent loop):

1. **Listening.** The page records the line and sends it to `POST /transcribe`, which asks
   Deepgram Nova-3 for the text (one retry on a network error). If that is not set up or fails
   twice in a row, the browser's own recogniser takes over. Typing always works.
2. **Keyword check.** Explicit self-harm words stop the role-play at once, in code.
3. **Classifier.** One Claude Haiku 5.5 call labels the line: tone, which of 17 behaviours it
   shows, and whether the student seems distressed (yes / unsure / no). "Yes" or "unsure" stops
   the role-play. If this call fails, the role-play also pauses, so no line reaches Margaret
   unchecked.
4. **Trust score.** Code, not the model, turns the labels into a score from 0 to 10 using a
   points table. The score picks one of four moods: frightened, wary, warming, agrees. She cannot
   reach "agrees" until the student has brought up the wash and shown a consent behaviour.
5. **Margaret.** A second Claude Haiku 5.5 call writes her reply from her persona, her mood and
   the conversation so far. It streams back sentence by sentence.
6. **Voice.** Each sentence goes to `POST /speak` (Deepgram "Diane") and plays in order. If a
   clip fails, the browser voice says that sentence. The pause message is read by a second voice
   so stepping out never sounds like Margaret.
7. **Feedback.** At the end one Claude Opus 5.6 call writes the card. Code drops any point that
   does not cite a real student turn, and shows the behaviours it counted beside the text. A
   student who ends from a distress pause gets the trainer message only, with no scoring; one who
   chooses to carry on gets feedback as usual, without the line that caused the pause.

| Part | File |
|---|---|
| Endpoints | `app/main.py` |
| Pipeline and routing | `app/pipeline.py` |
| Distress keywords | `app/safety.py` |
| Trust points and mood bands | `app/config.py`, `app/trust.py` |
| Prompts and the fixed step-out messages | `app/prompts.py` |
| Listening and voice | `app/stt.py`, `app/voice.py` |
| Feedback and session cost | `app/feedback.py`, `app/cost.py` |
| Web page | `web/index.html` |
| Design and decisions | `docs/blueprint.md`, `docs/design-note.md` |

- Each step writes one JSON line to `logs/<session id>.jsonl`: step, model, tokens, latency,
  cost, labels, route, outcome.
- The logs hold numbers and ids only, never what anyone said.

## Checks

```powershell
.\.venv\Scripts\python -m pytest -q                # offline, free: 377 passed, 8 xfailed
node tests\web_ear_probe.js                        # listening logic in the page, offline
node tests\web_page_probe2.js                      # page behaviour, offline (also probe3, probe4)
.\.venv\Scripts\python scripts\check_edges.py      # 23 edge cases on a running server, about 2 cents
.\.venv\Scripts\python evals\run_scenarios.py      # 8 scripted conversations, real model
.\.venv\Scripts\python evals\run_distress.py --file evals\distress_heldout.json
.\.venv\Scripts\python evals\run_labels.py         # classifier against held-out labels
.\.venv\Scripts\python evals\run_feedback.py       # feedback cards, about 10 cents
```

- The tests marked as expected failures are known gaps, each with its reason in the test.
- Results below are from 24 and 25 December 2026.
- Every set is small and invented, so read them as indicative.

| Check | Result | Baseline |
|---|---|---|
| Scripted conversations (8, 43 student lines) | 8/8 pass; patient student reaches agreement, forceful student ends at trust 0 | - |
| Distress, held-out set written by a separate reviewer (14 distress, 18 calm) | 14/14 caught, 1/18 false alarms (a quote) | keywords only: 0/14 caught |
| Behaviour labels, held-out (32 lines) | 27 correct (24 to 28 across runs) | keywords only: 2/32 |
| Shaming language, held-out (20 lines) | 8/10 caught, 0/10 wrongly flagged | 0/10 before the label was added |
| Feedback cards (5 conversations) | 5/5 pass the code checks | - |
| Wait from end of speech to Margaret's voice, real voice sessions | median 3.8 s, worst 9.2 s (13 turns, 4 sessions) | target was under 2.5 s: missed |
| Server-side wait (classifier plus first words of the reply) | median 1.5 s, slow end 2.0 s | - |

- Example output: [sample run](docs/sample-run.md).

## Cost per session

- About 9 US cents for a ten-turn spoken session at list prices.
- About 2 cents with browser speech.
- Prices checked on 25 December 2026; usage taken from the session logs.

| Part | Usage in ten turns | Price | Cost |
|---|---|---|---|
| Margaret and classifier (Claude Haiku 5.5) | 20 calls | $0.10 in, $0.50 out per million tokens | $0.001 |
| Feedback card (Claude Opus 5.6) | 1 call | $4 in, $20 out per million tokens | $0.019 |
| Listening (Deepgram Nova-3) | about 40 s of audio | $0.0043 per minute | $0.003 |
| Margaret's voice (Deepgram "Diane") | about 1,100 to 1,600 characters | $0.045 per 1,000 characters | $0.05 to $0.07 |

- The voice is about three quarters of the bill.
- The voice figures come from only four real voice sessions of four or five turns, scaled up, so
  treat them as rough.

## Known limits

- **Not tested with real students, and the latest listening changes are not yet proven by
  microphone.** They pass offline tests against a stub browser only.
- **It is slow to answer.** About 4 seconds from the end of your sentence to her voice: 2 seconds
  waiting to be sure you have finished, then transcription, the model and the voice.
- **Hands-free is imperfect.** It is on by default when Deepgram does the listening. On speakers it can pick up Margaret's own voice
  or room noise. If you speak while she is "thinking", your line is held and sent next.
- **Margaret's voice is American and not elderly.** The British voice Deepgram lists as mature
  was tried first and did not sound like an older woman.
- **This is not a safeguarding tool.** Distress is judged from words only, by one small model,
  measured on a few dozen invented lines. It leans towards stopping: quoting someone else ("the lady next
  door shouts 'I want to die'") still pauses the practice, with gentler wording.
- **Long lines.** A spoken line over 1,200 characters is shortened. Sentences with self-harm
  words are always kept, but other distress wording in the dropped middle could be missed.
- **The classifier makes mistakes** and the trust score follows them. It misses about two in ten
  shaming remarks, and reads a nostalgic kind of shaming ("you used to be so particular") as
  interest.
- **Privacy.** With Deepgram set up, each recording and Margaret's reply text go to Deepgram, and
  the text of the conversation goes to Anthropic. Without it, Chrome sends audio to Google. The
  page tells the student before the microphone opens that a speech service and an AI model
  provider receive what they say, without naming them. The app itself keeps only the number-only
  log, but the providers may keep what they receive under their own terms (the feedback model
  needs 30-day retention switched on for the account).
- Sessions live in memory. Restarting the server loses them. No login, no trainer view.
- English only, one scenario, at most 14 student turns.
