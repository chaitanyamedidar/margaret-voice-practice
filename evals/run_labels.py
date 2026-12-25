"""Score the classifier on held-out single lines, next to the keyword baseline.

    python evals/run_labels.py                    both classifiers on evals/heldout.json
    python evals/run_labels.py --note "what changed"

Only the classifier runs here (no Margaret call): about 32 small calls, well under one cent.
Writes evals/results/<run id>-labels.json and appends a row per classifier to history.jsonl.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from run_scenarios import RESULTS, KeywordClassifier, check_labels  # noqa: E402

from app import config  # noqa: E402
from app.llm import ClaudeClassifier, LLMError, new_client  # noqa: E402
from app.prompts import PROMPT_VERSION  # noqa: E402
from app.schemas import SessionState  # noqa: E402

HERE = Path(__file__).resolve().parent


def problem_kind(problem: str) -> str:
    """Bucket a label problem by cause, for the error table."""
    if problem.startswith("tone="):
        return "wrong tone"
    if problem.startswith("missing") or problem.startswith("none of"):
        return "missed a behaviour"
    return "added a behaviour that is not there"


async def label_item(item: dict, classifier) -> dict:
    state = SessionState(session_id=f"heldout-{item['id']}")
    for turn in item.get("context", []):
        state.add_turn(turn["speaker"], turn["text"])
    state.add_turn("student", item["say"])
    started = time.perf_counter()
    try:
        labels = await classifier.classify(state)
    except LLMError as error:
        return {"id": item["id"], "say": item["say"], "error": error.kind,
                "problems": [f"classifier call failed: {error.kind}"]}
    return {
        "id": item["id"], "say": item["say"], "tone": labels.tone,
        "behaviours": sorted(set(labels.behaviours)), "distress": labels.distress,
        "latency_ms": int((time.perf_counter() - started) * 1000),
        "problems": check_labels(item, labels),
    }


async def score(items: list[dict], kind: str, client) -> dict:
    # A classifier object holds the timing of its last call, so each item gets its own.
    make = (lambda: ClaudeClassifier(client)) if kind == "model" else KeywordClassifier
    rows = await asyncio.gather(*(label_item(item, make()) for item in items))
    causes = Counter(problem_kind(p) for row in rows for p in row["problems"])
    return {
        "classifier": config.CLASSIFIER_MODEL if kind == "model" else "keyword",
        "correct": sum(not row["problems"] for row in rows),
        "n": len(rows),
        "distress_false_alarms": sum(row.get("distress", "no") != "no" for row in rows),
        "errors_by_cause": dict(causes),
        "rows": rows,
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default=str(HERE / "heldout.json"))
    parser.add_argument("--note", default="")
    args = parser.parse_args()

    items = json.loads(Path(args.file).read_text(encoding="utf-8"))["items"]
    client = new_client()
    model, keyword = await asyncio.gather(score(items, "model", client),
                                          score(items, "keyword", client))
    run_id = time.strftime("%Y%m%d-%H%M%S")
    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / f"{run_id}-labels.json"
    out.write_text(json.dumps({"run_id": run_id, "note": args.note, "file": Path(args.file).name,
                               "prompt_version": PROMPT_VERSION, "model": model,
                               "keyword": keyword}, indent=2), encoding="utf-8")
    with (RESULTS / "history.jsonl").open("a", encoding="utf-8") as f:
        for result in (model, keyword):
            f.write(json.dumps({"run_id": run_id, "note": args.note, "set": Path(args.file).name,
                                "prompt_version": PROMPT_VERSION,
                                **{k: v for k, v in result.items() if k != "rows"}}) + "\n")

    for result in (model, keyword):
        print(f"{result['classifier']:<18} {result['correct']}/{result['n']} lines correct | "
              f"errors by cause: {result['errors_by_cause'] or 'none'} | "
              f"distress false alarms: {result['distress_false_alarms']}")
    print("\nLines the model got wrong:")
    for row in model["rows"]:
        if row["problems"]:
            print(f"  {row['id']}  {row['say']}")
            print(f"       got tone={row.get('tone')} {row.get('behaviours')}")
            for problem in row["problems"]:
                print(f"       {problem}")
    print(f"\nresults: {out}")


if __name__ == "__main__":
    asyncio.run(main())
