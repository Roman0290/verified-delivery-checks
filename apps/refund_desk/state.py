"""The desk's own state, in one SQLite file that every running version of the product shares.

Shared on purpose: an approval requested by v1 can be decided after traffic moved to v2, and
v2 must pay exactly what v1 asked approval for.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    decision_key  TEXT PRIMARY KEY,   -- the return's identity + the customer's stated facts
    ticket_id     TEXT,
    policy_version TEXT,
    result_json   TEXT NOT NULL,      -- what we answered: status + summary
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id   TEXT PRIMARY KEY,
    ticket_id     TEXT NOT NULL,
    decision_key  TEXT NOT NULL,
    plan_json     TEXT NOT NULL,      -- the exact money actions to run once approved
    state         TEXT NOT NULL,      -- pending | approved | rejected
    created_at    TEXT NOT NULL,
    decided_at    TEXT
);
CREATE TABLE IF NOT EXISTS ticket_answers (
    ticket_key    TEXT PRIMARY KEY,   -- ticket id + the order id the event carried
    result_json   TEXT NOT NULL,      -- the first answer given for this ticket
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ticket_replies (
    ticket_key    TEXT PRIMARY KEY,   -- ticket id + the order id the event carried
    result_json   TEXT NOT NULL,      -- the first answer SENT for this ticket, "deferred" included
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ticket_claims (
    ticket_key    TEXT PRIMARY KEY,   -- a ticket being worked on right now, by any version
    owner         TEXT NOT NULL,      -- which desk (process) holds it
    claimed_at    REAL NOT NULL       -- unix seconds; an old claim is taken over (its owner died)
);
CREATE TABLE IF NOT EXISTS events (
    event_id      TEXT PRIMARY KEY,   -- approval.decided event ids already applied
    result_json   TEXT,
    at            TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class DeskState:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()

    def _one(self, sql: str, *a) -> dict | None:
        with self.lock:
            r = self.db.execute(sql, a).fetchone()
        return dict(r) if r else None

    # decisions: the same return asked the same way gets the same answer
    def get_decision(self, key: str) -> dict | None:
        r = self._one("SELECT * FROM decisions WHERE decision_key = ?", key)
        return json.loads(r["result_json"]) if r else None

    def save_decision(self, key: str, ticket_id: str, policy_version: str, result: dict) -> None:
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO decisions VALUES (?,?,?,?,?)",
                            (key, ticket_id, policy_version, json.dumps(result), _now()))

    # ticket answers: the same ticket delivered again (any request id) gets its first answer
    def get_ticket_answer(self, key: str) -> dict | None:
        r = self._one("SELECT result_json FROM ticket_answers WHERE ticket_key = ?", key)
        return json.loads(r["result_json"]) if r else None

    def save_ticket_answer(self, key: str, result: dict) -> None:
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO ticket_answers VALUES (?,?,?)", (key, json.dumps(result), _now()))

    # ticket replies: what the caller was first told about a ticket. ticket_answers is the work's
    # own result (it marks the work done); this is the answer every later delivery repeats, which
    # differs when the first was answered "deferred" while the work went on.
    def get_ticket_reply(self, key: str) -> dict | None:
        r = self._one("SELECT result_json FROM ticket_replies WHERE ticket_key = ?", key)
        return json.loads(r["result_json"]) if r else None

    def first_ticket_reply(self, key: str, answer: dict) -> dict:
        """Record answer as the ticket's reply unless one is already recorded; return the recorded one."""
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO ticket_replies VALUES (?,?,?)", (key, json.dumps(answer), _now()))
            r = self.db.execute("SELECT result_json FROM ticket_replies WHERE ticket_key = ?", (key,)).fetchone()
        return json.loads(r["result_json"])

    # ticket claims: one version at a time works on a ticket (versions are separate processes)
    def claim_ticket(self, key: str, owner: str, stale_after_s: float) -> bool:
        """True if this owner now holds the ticket: it was free, or its claim is older than
        stale_after_s. Each statement is atomic in SQLite, across processes."""
        now = time.time()
        with self.lock:
            cur = self.db.execute("INSERT OR IGNORE INTO ticket_claims VALUES (?,?,?)", (key, owner, now))
            if cur.rowcount == 1:
                return True
            cur = self.db.execute("UPDATE ticket_claims SET owner = ?, claimed_at = ? "
                                  "WHERE ticket_key = ? AND claimed_at < ?", (owner, now, key, now - stale_after_s))
            return cur.rowcount == 1

    def release_ticket(self, key: str, owner: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM ticket_claims WHERE ticket_key = ? AND owner = ?", (key, owner))

    # approvals
    def add_approval(self, approval_id: str, ticket_id: str, decision_key: str, plan: dict) -> None:
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO approvals VALUES (?,?,?,?, 'pending', ?, NULL)",
                            (approval_id, ticket_id, decision_key, json.dumps(plan), _now()))

    def get_approval(self, approval_id: str) -> dict | None:
        r = self._one("SELECT * FROM approvals WHERE approval_id = ?", approval_id)
        if r:
            r["plan"] = json.loads(r.pop("plan_json"))
        return r

    def decide_approval(self, approval_id: str, state: str) -> bool:
        """Move pending -> approved/rejected. False if it was already decided."""
        with self.lock:
            cur = self.db.execute("UPDATE approvals SET state = ?, decided_at = ? WHERE approval_id = ? "
                                  "AND state = 'pending'", (state, _now(), approval_id))
            return cur.rowcount == 1

    # events
    def claim_event(self, event_id: str) -> bool:
        """True the first time an event id is seen; False for a duplicate."""
        with self.lock:
            cur = self.db.execute("INSERT OR IGNORE INTO events (event_id, at) VALUES (?, ?)", (event_id, _now()))
            return cur.rowcount == 1

    def event_result(self, event_id: str) -> dict | None:
        r = self._one("SELECT result_json FROM events WHERE event_id = ?", event_id)
        return json.loads(r["result_json"]) if r and r["result_json"] else None

    def set_event_result(self, event_id: str, result: dict) -> None:
        with self.lock:
            self.db.execute("UPDATE events SET result_json = ? WHERE event_id = ?", (json.dumps(result), event_id))
