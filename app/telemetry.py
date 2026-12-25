"""One JSON line per step. Ids and numbers only: no speech text goes into the log."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from app import config
from app.prompts import PROMPT_VERSION
from app.schemas import CallRecord


def cost_usd(model: str, record: CallRecord) -> float:
    """Cost of one call from its token counts. Unknown models cost 0 and are flagged in the log."""
    if model not in config.PRICES:
        return 0.0
    price_in, price_out, price_cache_read = config.PRICES[model]
    total = (
        record.input_tokens * price_in
        + record.cache_write_tokens * price_in * config.CACHE_WRITE_MULTIPLIER
        + record.cache_read_tokens * price_cache_read
        + record.output_tokens * price_out
    )
    return round(total / 1_000_000, 6)


def log_step(session_id: str, request_id: str, record: CallRecord, **extra: Any) -> None:
    line = {
        "ts": round(time.time(), 3),
        "session_id": session_id,
        "request_id": request_id,
        "prompt_version": PROMPT_VERSION,
        "price_known": record.model in config.PRICES,
        **record.model_dump(),
        **extra,
    }
    log_file(session_id).parent.mkdir(parents=True, exist_ok=True)
    with log_file(session_id).open("a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")


def log_file(session_id: str) -> Path:
    return config.LOG_DIR / f"{session_id}.jsonl"
