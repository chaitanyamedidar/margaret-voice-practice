# Margaret voice role-play: design note

A web page where a care student practises one hard conversation out loud: asking Margaret, a
fictional 82-year-old with mild memory loss, to have a shower she does not want. The aim is to
practise asking, listening and accepting "no", not to get her into the shower.

## Design choices

- **A fixed pipeline, not one speech-to-speech model.** Speech to text, safety check, classifier,
  trust score, Margaret's reply, text to speech. The brief needs two behaviours to be dependable
  (reacting to tone, stopping for an upset student), and separate steps can each be tested and
  explained. The price is speed.
- **The model labels, the code decides.** A small model labels each line (tone, 17 behaviours,
  distress). A points table in code turns labels into a trust score from 0 to 10, which sets her
  mood. She cannot agree until the student has raised the wash and shown a consent behaviour.
  Accepting her refusal counts as a good ending.
- **Safety is checked first and leans towards stopping.** Self-harm words stop the role-play in
  code. Otherwise the classifier decides, and "unsure" or a failed check also stops it. The
  student hears fixed wording in a different voice, pointing them to their trainer. Margaret never
  sees that line. Ending from the pause gives no scoring.
- **Feedback is written by a model and checked by code.** A point that does not cite a real
  student turn is dropped; behaviours counted in code are shown beside the text.
- **Small fast model per turn (Claude Haiku 5.5), stronger model once (Claude Opus 5.6)** for
  the feedback, where nobody is waiting.
- **A fallback at every step.** Deepgram listens and speaks; after two failures in a row the
  browser takes over; typing always works; a misheard line can be taken back.

## What I measured (small invented sets, indicative only)

8 of 8 scripted conversations behave as designed. On a held-out distress set written by a
separate reviewer, 14 of 14 distress lines were caught with 1 false alarm in 18; keywords alone
caught 0 of 14. Behaviour labels: 27 of 32. Shaming remarks: 8 of 10.

## Limitations

- Not tried with real students or reviewed by a dementia-care trainer. The newest listening
  changes pass offline tests but are not yet proven with a microphone.
- Slow: about 4 seconds from the end of a sentence to her voice, 9 at worst. My target was 2.5.
- Hands-free listening can be set off by her own voice on speakers; headphones are advised.
- Her voice is American and not elderly.
- The distress check reads words only and can be wrong both ways. It prompts a talk with a
  trainer; it is not a safeguarding system.
- The classifier misses some shaming, and the trust score inherits its mistakes.
- Speech goes to Deepgram and text to Anthropic, who may keep it under their own terms. The app
  keeps only a number-only log. One scenario, English only, no trainer view.

## Cost per session (ten turns, list prices, 25 December 2026)

| Setup | Claude | Listening | Voice | Total |
|---|---|---|---|---|
| Browser speech (free but robotic) | $0.02 | $0 | $0 | about $0.02 |
| Deepgram, as built | $0.02 | $0.003 | $0.05 to $0.07 | about $0.09 |
| Deepgram listening, ElevenLabs voice | $0.02 | $0.003 | $0.04 to $0.06 | about $0.08 |

The voice is three quarters of the bill. Voice usage is scaled up from four short real sessions,
so it is rough. The app prints each session's cost under the feedback card.

## Next steps

1. Put it in front of five or six students and a trainer, and fix what confuses them.
2. Cut the wait with streaming speech recognition and a faster voice; a voice framework such as
   LiveKit or Pipecat would also handle turn-taking and echo properly.
3. An older British voice for Margaret.
4. A trainer-reviewed distress set and step-out wording; tell the trainer when a pause fires.
5. More labelled lines for the classifier, more residents and situations, and saved sessions
   with consent so a trainer can review them.
