"""Talk to Margaret from the terminal, by text. Makes real model calls (well under a cent).

    python scripts/say.py                 three scripted student lines
    python scripts/say.py "Hello" "..."   your own lines, one per argument
"""
from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.llm import ClaudeClassifier, ClaudeMargaret  # noqa: E402
from app.pipeline import resume, run_turn, wait_ms  # noqa: E402
from app.schemas import SessionState  # noqa: E402
from app.telemetry import log_file  # noqa: E402

DEFAULT_LINES = [
    "Good morning Margaret, my name's Priya. Is it all right if I come in?",
    "I was wondering how you'd feel about a shower this morning.",
    "That's all right. Can you remember what I said my name was?",
]


async def main(lines: list[str]) -> None:
    state = SessionState(session_id="cli-" + uuid.uuid4().hex[:8])
    speaker, classifier = ClaudeMargaret(), ClaudeClassifier()
    for line in lines:
        reply = await run_turn(state, line, speaker, classifier)
        if state.status == "paused_for_support":
            print(f"STUDENT : {line}")
            print(f"SUPPORT : {reply}")
            print(f"          [stepped out of the role-play, reason={state.step_outs[-1].reason}, "
                  f"wait={wait_ms(state)}ms; resuming so the script can continue]")
            resume(state)
            continue
        labels, call = state.labels[-1], state.usage[-1]
        errors = [c.error_type for c in state.usage[-2:] if c.error_type]
        print(f"STUDENT : {line}")
        print(f"          [tone={labels.labels.tone} behaviours={','.join(labels.labels.behaviours) or '-'} "
              f"trust {labels.trust_before}->{labels.trust_after} ({labels.trust_delta:+d})"
              + ("" if labels.classifier_ok else " CLASSIFIER FAILED, assumed neutral") + "]")
        print(f"MARGARET: {reply}")
        print(f"          [{call.model} outcome={call.outcome} wait={wait_ms(state)}ms "
              f"(classifier {state.usage[-2].latency_ms}ms + first token {call.ttft_ms}ms)"
              + (f" error={','.join(errors)}" if errors else "") + "]")
        if any(e in ("no_credentials", "auth") for e in errors):
            sys.exit("\nNo working Claude credentials. Run `ant auth login`, or put "
                     "ANTHROPIC_API_KEY in .env (see .env.example), then run this again.")
    print(f"\nturns={len(state.turns)} final_trust={state.trust} "
          f"session_cost=${state.cost_usd:.4f} log={log_file(state.session_id)}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:] or DEFAULT_LINES))
