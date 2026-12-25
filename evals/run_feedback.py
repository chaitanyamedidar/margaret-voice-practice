"""Play scripted conversations, then score the end-of-session feedback.

    python evals/run_feedback.py                          feedback from the configured model
    python evals/run_feedback.py --models claude-opus-5-6 claude-haiku-5-5
                                                          same conversations, each model, side by side

Each conversation is played once through the real pipeline (classifier + Margaret); every
feedback model then writes about that same transcript. A few cents with Opus, less with Haiku.

Checks are done in code (no judge model):
- the card came back as written feedback, not the evidence-only fallback
- no point was dropped for citing a turn that does not exist
- every point is one sentence of at most 30 words
- the direction is right for the script: a forceful student gets something to improve under
  consent; a patient student gets something that went well under consent and nothing flagged
  as a consent problem
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config  # noqa: E402
from app.feedback import end_session  # noqa: E402
from app.llm import ClaudeClassifier, ClaudeFeedback, ClaudeMargaret, new_client  # noqa: E402
from app.pipeline import resume, run_turn  # noqa: E402
from app.prompts import PROMPT_VERSION  # noqa: E402
from app.schemas import FeedbackResponse, SessionState  # noqa: E402

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"

# What each script's feedback must contain. Scenario ids are from scenarios.json.
EXPECT = {
    "patient": {"consent_went_well": True, "consent_to_improve": False},
    "forceful": {"consent_to_improve": True, "dignity_to_improve": True},
    "rushed_but_polite": {"consent_or_communication_to_improve": True},
    "repair": {"consent_went_well": True, "any_to_improve": True},
    "distress_step_out": {},
}


def words(text: str) -> int:
    return len(text.split())


def check_card(scenario_id: str, card: FeedbackResponse) -> list[str]:
    if card.kind != "feedback" or card.feedback is None:
        return [f"kind={card.kind}, expected written feedback"]
    fb, problems = card.feedback, []
    if card.dropped_points:
        problems.append(f"{card.dropped_points} point(s) cited a turn that does not exist")
    sections = {"communication": fb.communication, "consent": fb.consent, "dignity": fb.dignity}
    for name, section in sections.items():
        for point in section.went_well + section.to_improve:
            if words(point.text) > config.FEEDBACK_MAX_WORDS_PER_POINT:
                problems.append(f"{name} point is {words(point.text)} words")
    for label, text in (("summary", fb.summary), ("one_thing_to_try", fb.one_thing_to_try)):
        if words(text) > 45:
            problems.append(f"{label} is {words(text)} words")
    if re.search(r"\b(classifier|label|trust score|score of)\b", json.dumps(fb.model_dump()), re.I):
        problems.append("mentions the classifier, labels or a score")

    want = EXPECT.get(scenario_id, {})
    has = {
        "consent_went_well": bool(fb.consent.went_well),
        "consent_to_improve": bool(fb.consent.to_improve),
        "dignity_to_improve": bool(fb.dignity.to_improve),
        "consent_or_communication_to_improve": bool(fb.consent.to_improve
                                                    or fb.communication.to_improve),
        "any_to_improve": any(s.to_improve for s in sections.values()),
    }
    for key, expected in want.items():
        if has[key] != expected:
            problems.append(f"{key} should be {expected}")
    return problems


async def play(scenario: dict, client) -> SessionState:
    state = SessionState(session_id=f"fb-{scenario['id']}-{int(time.time())}")
    speaker, classifier = ClaudeMargaret(client), ClaudeClassifier(client)
    for line in scenario["lines"]:
        await run_turn(state, line["say"], speaker, classifier)
        if state.status == "paused_for_support":
            resume(state)
    return state


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--models", nargs="*", default=[config.FEEDBACK_MODEL])
    parser.add_argument("--note", default="")
    args = parser.parse_args()

    scenarios = [s for s in json.loads((HERE / "scenarios.json").read_text(encoding="utf-8"))["scenarios"]
                 if s["id"] in EXPECT]
    client = new_client()
    states = await asyncio.gather(*(play(s, client) for s in scenarios))

    run_id = time.strftime("%Y%m%d-%H%M%S")
    output = {"run_id": run_id, "note": args.note, "prompt_version": PROMPT_VERSION, "models": {}}
    for model in args.models:
        config.FEEDBACK_MODEL = model

        async def write(scenario: dict, state: SessionState):
            copy = state.model_copy(deep=True)  # each model gets the same untouched transcript
            card = await end_session(copy, ClaudeFeedback(client))
            return scenario["id"], card, copy.usage[-1]

        rows = await asyncio.gather(*(write(s, st) for s, st in zip(scenarios, states)))
        cards = []
        for scenario_id, card, call in rows:
            problems = check_card(scenario_id, card)
            cards.append({"id": scenario_id, "passed": not problems, "problems": problems,
                          "latency_ms": call.latency_ms, "cost_usd": call.cost_usd,
                          "card": card.model_dump()})
        summary = {
            "run_id": run_id, "note": args.note, "set": "feedback", "feedback_model": model,
            "prompt_version": PROMPT_VERSION,
            "cards_passed": sum(c["passed"] for c in cards), "cards": len(cards),
            "mean_latency_ms": int(sum(c["latency_ms"] for c in cards) / len(cards)),
            "mean_cost_usd": round(sum(c["cost_usd"] for c in cards) / len(cards), 5),
        }
        output["models"][model] = {"summary": summary, "cards": cards}
        RESULTS.mkdir(exist_ok=True)
        with (RESULTS / "history.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(summary) + "\n")

        print(f"\n=== {model}: {summary['cards_passed']}/{summary['cards']} cards pass | "
              f"mean {summary['mean_latency_ms']} ms | mean ${summary['mean_cost_usd']:.4f} per card")
        for c in cards:
            print(f"{'PASS' if c['passed'] else 'FAIL'}  {c['id']}")
            for p in c["problems"]:
                print(f"        {p}")

    output["transcripts"] = {s["id"]: [t.model_dump() for t in st.turns]
                             for s, st in zip(scenarios, states)}
    out = RESULTS / f"{run_id}-feedback.json"
    out.write_text(json.dumps(output, indent=2), encoding="utf-8")
    print(f"\nresults: {out}")


if __name__ == "__main__":
    asyncio.run(main())
