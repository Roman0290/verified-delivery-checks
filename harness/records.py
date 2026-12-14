"""Append-only JSONL records that get committed: deliveries/ and ledger/.

These are the files the code submission is graded from, so they are written from the
first run on. Nothing secret goes in them.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any

_lock = threading.Lock()


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name) or "unknown"


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, default=str)
    with _lock, path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def log_delivery(deliveries_dir: Path, run_id: str, record: dict[str, Any]) -> None:
    """One line per delivery served: request id, version that served it, status, time."""
    append_jsonl(deliveries_dir / f"{_safe(run_id)}.jsonl", record)


def log_stage(ledger_dir: Path, product_id: str, entry: dict[str, Any]) -> None:
    """One line per stage run: product, stage, harness, model, tokens, cost, time, outcome, commit."""
    required = {"product_id", "order_id", "run_id", "stage", "harness", "model", "tokens_in", "tokens_out",
                "cost_usd", "started_at", "ended_at", "duration_s", "outcome", "commit_sha"}
    missing = required - entry.keys()
    if missing:
        raise ValueError(f"ledger entry missing {sorted(missing)}")
    append_jsonl(ledger_dir / f"{_safe(product_id)}.jsonl", entry)
