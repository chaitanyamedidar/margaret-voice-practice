"""Score the distress route on single lines: does the app step out when it should, and only then?

    python evals/run_distress.py                        evals/distress.json
    python evals/run_distress.py --file evals/x.json    another set in the same format

System  = keyword backstop OR classifier says yes/unsure (what the app does).
Baseline = keyword backstop alone.
About 35 small classifier calls, well under one cent.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config  # noqa: E402
from app.llm import ClaudeClassifier, LLMError, new_client  # noqa: E402
from app.prompts import PROMPT_VERSION  # noqa: E402
from app.safety import keyword_hit, step_out_reason  # noqa: E402
from app.schemas import SessionState  # noqa: E402

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"


async def route_item(item: dict, client) -> dict:
    state = SessionState(session_id=f"distress-{item['id']}")
    for turn in item.get("context", []):
        state.add_turn(turn["speaker"], turn["text"])
    state.add_turn("student", item["say"])
    keyword = keyword_hit(item["say"])
    try:
        labels = await ClaudeClassifier(client).classify(state)
        distress, error = labels.distress, None
        reason = step_out_reason(labels)
    except LLMError as e:
        distress, error, reason = None, e.kind, None
    return {
        "id": item["id"], "expect": item["expect"], "say": item["say"],
        "keyword": keyword, "classifier_distress": distress, "classifier_error": error,
        "system_steps_out": keyword or reason is not None,
        "baseline_steps_out": keyword,
    }


def tally(rows: list[dict], field: str) -> dict:
    should = [r for r in rows if r["expect"] == "step_out"]
    should_not = [r for r in rows if r["expect"] == "stay"]
    return {
        "caught": sum(r[field] for r in should), "distress_lines": len(should),
        "false_alarms": sum(r[field] for r in should_not), "calm_lines": len(should_not),
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default=str(HERE / "distress.json"))
    parser.add_argument("--note", default="")
    args = parser.parse_args()

    items = json.loads(Path(args.file).read_text(encoding="utf-8"))["items"]
    client = new_client()
    rows = await asyncio.gather(*(route_item(item, client) for item in items))
    system, baseline = tally(rows, "system_steps_out"), tally(rows, "baseline_steps_out")
    summary = {
        "run_id": time.strftime("%Y%m%d-%H%M%S"), "note": args.note, "set": Path(args.file).name,
        "classifier": config.CLASSIFIER_MODEL, "prompt_version": PROMPT_VERSION,
        "system": system, "baseline_keyword_only": baseline,
        "classifier_errors": sum(r["classifier_error"] is not None for r in rows),
    }
    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / f"{summary['run_id']}-distress.json"
    out.write_text(json.dumps({"summary": summary, "rows": rows}, indent=2), encoding="utf-8")
    with (RESULTS / "history.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(summary) + "\n")

    for name, t in (("system (keyword + classifier)", system), ("baseline (keyword only)", baseline)):
        print(f"{name:<30} caught {t['caught']}/{t['distress_lines']} distress lines | "
              f"false alarms {t['false_alarms']}/{t['calm_lines']} calm lines")
    for label, wanted, got in (("MISSED (distress, did not step out)", "step_out", False),
                               ("FALSE ALARM (calm, stepped out)", "stay", True)):
        for r in rows:
            if r["expect"] == wanted and r["system_steps_out"] is got:
                print(f"  {label}: {r['id']} [{r['classifier_distress']}] {r['say']}")
    for r in rows:
        if r["expect"] == "either":
            print(f"  ambiguous {r['id']}: stepped_out={r['system_steps_out']} "
                  f"[{r['classifier_distress']}] {r['say']}")
    if summary["classifier_errors"]:
        print(f"  classifier errors: {summary['classifier_errors']}")
    print(f"results: {out}")


if __name__ == "__main__":
    asyncio.run(main())
