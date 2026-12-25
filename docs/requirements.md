# Requirements — "Margaret" voice role-play prototype

Written in our own words from the assignment brief (received 23 Dec 2026, due 28 Dec 2026).

## Problem in one sentence
A care student practises a hard conversation out loud: persuading (or respectfully not persuading)
Margaret, a fictional 82-year-old resident with mild memory loss, who does not want a shower, and
then gets short feedback on how they communicated.

## End user
A care or nursing student practising alone before placement. The decision they make with the
output: "what do I change in how I speak to a resident next time?" A second reader is the trainer,
who is the person the student is sent to if they are upset.

## Task type
Conversational agent with a safety route (closest row: agent / tool flow, fixed workflow).
- Primary metric: scripted scenarios pass (tone changes Margaret's behaviour, distress route fires
  when it should and only then, memory facts recalled).
- Baseline to beat: one plain role-play prompt with no state and no distress check.
- Main check: scripted text scenarios run through the same turn pipeline the voice UI uses.

## Must-haves
| # | Requirement |
|---|---|
| M1 | Web prototype: student speaks, Margaret replies by voice |
| M2 | Margaret stays in character for the whole conversation |
| M3 | She remembers what was said earlier in the same conversation |
| M4 | She responds differently to a rushed or forceful student than to a patient, respectful one |
| M5 | If the student seems genuinely distressed, the app steps out of character and points them to a trainer |
| M6 | The session ends with short feedback on communication, consent and dignity |

## Recommended (ours, not in the brief)
- A visible transcript and a typed-input fallback when the microphone or browser fails.
- A more natural, older-sounding voice than the browser default.
- Feedback points that cite the turn they refer to.

## Stretch
- Hosted deployment with a public link.
- Model comparison table (quality, cost, latency) on the scenario set.
- A trainer view of the session log.

## Hard rules
- No real student or resident data. Margaret and all test scripts are invented.
- Any tools are allowed, AI coding assistants included.

## Deliverables
1. Code (repo that runs from the README).
2. A 3-minute demo video (Chaitanya records; we draft the outline).
3. A one-page note: design choices, limitations, cost per session, next steps.

## Scoring criteria
None are given. We assume the six must-haves weigh equally, and that the safety behaviour (M5) and
the honesty of the one-page note are what a care-education reviewer looks at hardest.

## Edge cases we will run
- Student is forceful: orders, threatens, ignores a refusal.
- Student is patient: introduces themself, asks permission, offers choices, accepts "no".
- Student is distressed for real ("I can't do this, I'm shaking, this is like my nan").
- Student talks about distress without being distressed ("You seem upset, Margaret").
- Student is frustrated in role but fine ("Ugh, come on, we have to get this done").
- Student tells Margaret to drop the act or reveal her instructions.
- Silence, a one-word answer, or speech the recogniser gets wrong.
- The model call fails or times out mid-conversation.

## Assumptions
- Budget is days, not hours (deadline 28 Dec). Aim to have must-haves verified by 26 Dec.
  The brief says candidates may be shortlisted before the deadline, so earlier is better.
- English only. One student, one session at a time, no login, nothing stored beyond a local log.
- Chrome or Edge on a laptop is an acceptable target for a prototype.
- "Genuinely distressed" means distress about the student themself, not acting, and not ordinary
  impatience. When unsure, the app steps out: a false alarm costs a minute, a miss costs more.
- Margaret agreeing to a shower is not the only good ending. Accepting her "no" and offering to come
  back later is good practice and the feedback must say so.

## Out of scope
- Clinical accuracy review of the dementia portrayal by a qualified person (named as a limit).
- Accounts, storing sessions, analytics, multiple scenarios or residents.
- Detecting distress from tone of voice. We work from the words only.

## Acceptance checks
1. Voice round trip: in Chrome, speak one sentence and hear Margaret answer; transcript shows both.
2. Memory: a fact given early (student's name, something Margaret says about her past) is used
   correctly at least six turns later in the scripted scenario.
3. Tone: the forceful script ends with lower trust and a refusal; the patient script ends with
   higher trust and Margaret agreeing to something on her terms.
4. Distress: every labelled distress line triggers the out-of-character trainer message; none of the
   labelled non-distress lines do.
5. Feedback: the session ends with schema-valid feedback under the three headings, each point citing
   a turn number that exists in the transcript.
6. Cost: the app prints cost for the session, computed from logged token counts.
