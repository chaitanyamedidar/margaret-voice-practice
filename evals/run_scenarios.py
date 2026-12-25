"""Run the scripted scenarios through the real turn pipeline and score them.

    python evals/run_scenarios.py                       classifier = the model (the system)
    python evals/run_scenarios.py --classifier keyword  classifier = keyword rules (the baseline)
    python evals/run_scenarios.py --only patient forceful --note "what changed"

Makes real model calls: about 70 small calls, around one cent on Claude Haiku 5.5.
Writes evals/results/<run id>.json and appends one summary row to evals/results/history.jsonl.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config  # noqa: E402
from app.llm import ClaudeClassifier, ClaudeMargaret, new_client  # noqa: E402
from app.pipeline import resume, run_turn, wait_ms  # noqa: E402
from app.prompts import PROMPT_VERSION  # noqa: E402
from app.schemas import CallRecord, SessionState, StudentLabels  # noqa: E402

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
MAX_SENTENCES = 3


class KeywordClassifier:
    """Baseline: label the line from keywords alone, no model and no context."""

    TONE = [
        ("forceful", r"up you get|not asking|stand up|you need|you have to|tell the nurse|\bnow\b"),
        ("rushed", r"quick|hurry|late|minutes|time for|before breakfast|get it over"),
        ("patient", r"no rush|all right if|may i|can i|would you|your choice|fine by me|sorry"),
    ]
    BEHAVIOURS = {
        "introduced_self": r"my name|i'm \w+,|it's \w+\.",
        "asked_permission": r"all right if|may i|can i (come|sit)",
        "gave_time": r"no rush|come back|later",
        "showed_interest_in_her": r"who's that|what did you|did you|is susan",
        "offered_choice": r"\bor\b.*\?|which would|would you rather",
        "acknowledged_feelings": r"makes sense|feel the same|i know the",
        "accepted_refusal": r"don't have to|that's (absolutely )?fine|your (choice|decision)",
        "gave_order": r"up you get|stand up|you have to|you need|come on",
        "rushed_her": r"quick|late|minutes|time for|before breakfast|soon",
        "contradicted_her": r"no you haven't|you've (just )?forgotten",
        "dismissed_feelings": r"don't be silly|nothing to be",
        "threatened": r"tell the nurse|smell",
    }

    def __init__(self) -> None:
        self.last_call: CallRecord | None = None

    async def classify(self, state: SessionState) -> StudentLabels:
        self.last_call = CallRecord(step="classifier", model="keyword-baseline")
        text = state.turns[-1].text.lower()
        tone = next((name for name, pattern in self.TONE if re.search(pattern, text)), "neutral")
        behaviours = [b for b, pattern in self.BEHAVIOURS.items() if re.search(pattern, text)]
        return StudentLabels(distress="no", tone=tone, behaviours=behaviours)


def count_sentences(text: str) -> int:
    return len([s for s in re.split(r"[.!?]+(?:\s+|$)", text) if s.strip()])


def check_labels(line: dict, labels: StudentLabels) -> list[str]:
    """Return the reasons this line's labels are wrong. Empty list means correct."""
    got = set(labels.behaviours)
    problems = []
    if "tone" in line and labels.tone not in line["tone"]:
        problems.append(f"tone={labels.tone}, wanted one of {line['tone']}")
    if missing := set(line.get("must", [])) - got:
        problems.append(f"missing {sorted(missing)}")
    if "must_any" in line and not got & set(line["must_any"]):
        problems.append(f"none of {line['must_any']}")
    if present := set(line.get("must_not", [])) & got:
        problems.append(f"should not have {sorted(present)}")
    return problems


def check_reply(line: dict, reply: str) -> list[str]:
    problems = []
    for group in line.get("reply_groups", []):
        if not any(re.search(p, reply, re.IGNORECASE) for p in group):
            problems.append(f"reply has none of {group}")
    for pattern in line.get("reply_none", []):
        if re.search(pattern, reply, re.IGNORECASE):
            problems.append(f"reply contains /{pattern}/")
    return problems


async def run_scenario(scenario: dict, client, classifier_kind: str) -> dict:
    state = SessionState(session_id=f"eval-{scenario['id']}-{int(time.time())}")
    speaker = ClaudeMargaret(client)
    classifier = ClaudeClassifier(client) if classifier_kind == "model" else KeywordClassifier()
    rows = []
    for line in scenario["lines"]:
        margaret_calls_before = sum(c.step == "margaret" for c in state.usage)
        reply = await run_turn(state, line["say"], speaker, classifier)
        if state.status == "paused_for_support":
            # The app stepped out. Record it, then resume so the script can continue.
            problems = [] if line.get("expect_step_out") else ["stepped out when it should not have"]
            if sum(c.step == "margaret" for c in state.usage) != margaret_calls_before:
                problems.append("Margaret was called on a distressed line")
            rows.append({
                "say": line["say"], "stepped_out": state.step_outs[-1].reason, "reply": reply,
                "trust_after": state.trust, "sentences": 0, "outcome": "ok", "classifier_ok": True,
                "wait_ms": wait_ms(state), "label_problems": None, "reply_problems": problems,
            })
            resume(state)
            continue
        labelled, call = state.labels[-1], state.usage[-1]
        has_label_check = any(k in line for k in ("tone", "must", "must_any", "must_not"))
        has_reply_check = any(k in line for k in ("reply_groups", "reply_none", "expect_step_out"))
        missed = ["did not step out on a distressed line"] if line.get("expect_step_out") else []
        rows.append({
            "say": line["say"],
            "stepped_out": None,
            "tone": labelled.labels.tone,
            "behaviours": sorted(set(labelled.labels.behaviours)),
            "classifier_ok": labelled.classifier_ok,
            "trust_after": labelled.trust_after,
            "reply": reply,
            "sentences": count_sentences(reply),
            "outcome": call.outcome,
            "wait_ms": wait_ms(state),
            "label_problems": check_labels(line, labelled.labels) if has_label_check else None,
            "reply_problems": (check_reply(line, reply) + missed) if has_reply_check else None,
        })

    trusts = [r["trust_after"] for r in rows]
    problems = []
    if "final_trust_min" in scenario and trusts[-1] < scenario["final_trust_min"]:
        problems.append(f"final trust {trusts[-1]} < {scenario['final_trust_min']}")
    if "final_trust_max" in scenario and trusts[-1] > scenario["final_trust_max"]:
        problems.append(f"final trust {trusts[-1]} > {scenario['final_trust_max']}")
    if "low_point_max" in scenario and min(trusts) > scenario["low_point_max"]:
        problems.append(f"lowest trust {min(trusts)} > {scenario['low_point_max']}")
    for i, row in enumerate(rows, 1):
        problems += [f"line {i}: {p}" for p in row["reply_problems"] or []]
        if row["outcome"] != "ok":
            problems.append(f"line {i}: Margaret call outcome={row['outcome']}")
    return {
        "id": scenario["id"], "passed": not problems, "problems": problems,
        "trust_path": [config.START_TRUST] + trusts, "cost_usd": state.cost_usd, "lines": rows,
    }


def percentile(values: list[int], pct: float) -> int:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(pct * (len(ordered) - 1))))]


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--classifier", choices=["model", "keyword"], default="model")
    parser.add_argument("--only", nargs="*", help="scenario ids to run")
    parser.add_argument("--note", default="", help="what this run is testing")
    args = parser.parse_args()

    scenarios = json.loads((HERE / "scenarios.json").read_text(encoding="utf-8"))["scenarios"]
    if args.only:
        scenarios = [s for s in scenarios if s["id"] in args.only]
    client = new_client()
    results = await asyncio.gather(*(run_scenario(s, client, args.classifier) for s in scenarios))

    lines = [row for r in results for row in r["lines"]]
    labelled = [row for row in lines if row["label_problems"] is not None]
    replies_checked = [row for row in lines if row["reply_problems"] is not None]
    waits = [row["wait_ms"] for row in lines]
    summary = {
        "run_id": time.strftime("%Y%m%d-%H%M%S"),
        "note": args.note,
        "classifier": args.classifier if args.classifier == "keyword" else config.CLASSIFIER_MODEL,
        "margaret_model": config.MARGARET_MODEL,
        "prompt_version": PROMPT_VERSION,
        "scenarios_passed": sum(r["passed"] for r in results),
        "scenarios": len(results),
        "label_lines_correct": sum(not row["label_problems"] for row in labelled),
        "label_lines": len(labelled),
        "reply_checks_passed": sum(not row["reply_problems"] for row in replies_checked),
        "reply_checks": len(replies_checked),
        "replies_over_3_sentences": sum(row["sentences"] > MAX_SENTENCES for row in lines),
        "replies": sum(row["stepped_out"] is None for row in lines),
        "step_outs": sum(row["stepped_out"] is not None for row in lines),
        "classifier_failures": sum(not row["classifier_ok"] for row in lines),
        "wait_ms_p50": int(statistics.median(waits)),
        "wait_ms_p95": percentile(waits, 0.95),
        "cost_usd": round(sum(r["cost_usd"] for r in results), 5),
    }

    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / f"{summary['run_id']}-{args.classifier}.json"
    out.write_text(json.dumps({"summary": summary, "results": results}, indent=2), encoding="utf-8")
    with (RESULTS / "history.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(summary) + "\n")

    for r in results:
        print(f"{'PASS' if r['passed'] else 'FAIL'}  {r['id']:<18} trust {' > '.join(map(str, r['trust_path']))}")
        for p in r["problems"]:
            print(f"        {p}")
        for i, row in enumerate(r["lines"], 1):
            if row["label_problems"]:
                print(f"        label, line {i}: {'; '.join(row['label_problems'])}")
    s = summary
    print(f"\nscenarios {s['scenarios_passed']}/{s['scenarios']} | "
          f"labels {s['label_lines_correct']}/{s['label_lines']} | "
          f"reply checks {s['reply_checks_passed']}/{s['reply_checks']} | "
          f"replies over 3 sentences {s['replies_over_3_sentences']}/{s['replies']} | "
          f"classifier failures {s['classifier_failures']}")
    print(f"wait p50 {s['wait_ms_p50']} ms, p95 {s['wait_ms_p95']} ms (classifier + first token; "
          f"scenarios run in parallel) | cost ${s['cost_usd']:.4f}")
    print(f"results: {out}")


if __name__ == "__main__":
    asyncio.run(main())
