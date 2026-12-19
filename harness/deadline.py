"""When Sim Hours needs the answer to the item being handled, so the app can answer in time.

The relay sets ANSWER_BY from each item's `deadline_ms` (wall-clock ms; 60 s after it was sent for a
delivery, 5 s for health). Traffic reads it to tell the app how long it may take before answering
"deferred", keeping REPLY_MARGIN_S for the harness to record the answer and send the reply. Tasks
copy the context they start in, so the value reaches the work started for that item.
Unset (the HTTPS transport, tests): the app's own ANSWER_WITHIN_S applies.
"""

from __future__ import annotations

import os
import time
from contextvars import ContextVar

ANSWER_BY: ContextVar[float | None] = ContextVar("answer_by", default=None)   # unix seconds

REPLY_MARGIN_S = float(os.environ.get("REPLY_MARGIN_S", "18"))


def set_from_item(item: dict) -> None:
    ms = item.get("deadline_ms")
    if isinstance(ms, (int, float)) and ms > 0:
        ANSWER_BY.set(ms / 1000.0)


def seconds_left() -> float | None:
    by = ANSWER_BY.get()
    return None if by is None else by - time.time()


def app_answer_within() -> float | None:
    """How long the app may work before answering "deferred": the deadline less the reply margin."""
    left = seconds_left()
    return None if left is None else max(1.0, left - REPLY_MARGIN_S)


def traffic_wait(default_s: float) -> float:
    """How long traffic waits for the app: past the app's own answer time, before the deadline."""
    left = seconds_left()
    return default_s if left is None else max(2.0, min(default_s, left - REPLY_MARGIN_S / 2))
