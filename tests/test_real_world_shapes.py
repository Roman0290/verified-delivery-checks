"""The refund desk on data captured from the real Halden Trail world, not on hand-written test shapes.

Attempt 1 crashed on 23 of 24 Monday tickets because every other test fed the desk shapes we had
guessed. Here the real `Services` and `RefundDesk` run against:
  - tickets and orders saved from the live copy (data/views/sample-live.json),
  - the real "unknown" error answer (data/views/sample-101.json),
  - the real tool schemas (data/views/tools.json),
and every answer is wrapped in the world's envelope and unwrapped by the real client code.

Each call is checked against its tool's schema: unknown or missing arguments, or a changing call
without an idempotency key, fail the test, as they would fail the run.

STILL ASSUMED (no real sample saved): the answers of the changing tools and of
helpdesk_customer_returns. The desk reads none of their fields except approval_id.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime
from pathlib import Path

import pytest

from apps.refund_desk.desk import PolicySchedule, RefundDesk
from apps.refund_desk.services import Services
from apps.refund_desk.state import DeskState
from harness.world import WorldToolError, _unwrap_envelope

VIEWS = Path(__file__).resolve().parent.parent / "data" / "views"
needs_samples = pytest.mark.skipif(
    not (VIEWS / "sample-live.json").exists() or not (VIEWS / "tools.json").exists(),
    reason="real world samples not present (data/ is git-ignored)",
)
pytestmark = needs_samples

V1 = [{"from": None, "policy": "v1"}]


def load(name: str):
    return json.loads((VIEWS / name).read_text())


def envelope(tool: str, response, status: str = "ok") -> dict:
    """The world's answer, exactly as the live copy wraps it."""
    return {"ok": True, "data": {"status": status, "replayed": False, "response": response, "tool": tool},
            "error": None, "grade": None}


class RealShapeWorld:
    """Stands in for WorldClient: answers with real saved data, refuses calls the real schemas would."""

    def __init__(self):
        self.live = load("sample-live.json")
        self.unknown = load("sample-101.json")
        self.tools = load("tools.json")
        self.schemas = {t["name"]: t.get("inputSchema") or {} for t in self.tools}
        self.calls: list[tuple[str, dict, str | None]] = []
        self.keys: dict[str, dict] = {}

    async def list_tools(self):
        return copy.deepcopy(self.tools)

    def _check(self, tool: str, args: dict, key: str | None) -> None:
        schema = self.schemas.get(tool)
        assert schema is not None, f"{tool}: no such tool in the real world"
        props = set(schema.get("properties") or {})
        unknown = set(args) - props
        assert not unknown, f"{tool}: arguments {sorted(unknown)} are not in the real schema {sorted(props)}"
        missing = set(schema.get("required") or []) - set(args) - {"idempotency_key"}
        assert not missing, f"{tool}: required arguments {sorted(missing)} not sent"
        if "idempotency_key" in props:
            assert key, f"{tool}: changing call sent without an idempotency key"

    def _answer(self, tool: str, args: dict, key: str | None) -> dict:
        if tool == "helpdesk_get_ticket":
            t = self.live.get(args["ticket_id"])
            return envelope(tool, t) if t else self.unknown["ticket"]
        if tool == "payments_get_order":
            o = self.live.get(args["order_id"])
            return envelope(tool, o) if o else self.unknown["order"]
        if tool == "helpdesk_customer_returns":
            return envelope(tool, {"count": 0})
        if tool == "teamchat_request_approval":
            return envelope(tool, {"approval_id": f"ap-{len(self.keys) + 1}"})
        return envelope(tool, {"ok": True})

    async def call(self, tool: str, args: dict | None = None, *, idempotency_key: str | None = None):
        args = dict(args or {})
        self._check(tool, args, idempotency_key)
        self.calls.append((tool, args, idempotency_key))
        if idempotency_key and idempotency_key in self.keys:
            return _unwrap_envelope(tool, self.keys[idempotency_key])
        answer = self._answer(tool, args, idempotency_key)
        if idempotency_key:
            self.keys[idempotency_key] = answer
        return _unwrap_envelope(tool, answer)

    def made(self, tool: str) -> list[dict]:
        return [a for t, a, _ in self.calls if t == tool]


@pytest.fixture
def real(tmp_path):
    w = RealShapeWorld()
    desk = RefundDesk(Services(w), DeskState(tmp_path / "desk.db"), PolicySchedule(V1))
    return w, desk


async def deliver(w: RealShapeWorld, desk: RefundDesk, ticket_id: str) -> dict:
    """Send the ticket as the live shift does: payload {ticket_id, order_id}, at the ticket's own time."""
    t = w.live[ticket_id]["ticket"]
    now = datetime.fromisoformat(t["created_at"]).isoformat()
    return await desk.handle("ticket.created", {"ticket_id": ticket_id, "order_id": t["order_id"]}, now)


def test_samples_are_in_the_real_shape():
    """Guard: the saved samples still look like what the live copy sent (dict lines, SHIP line)."""
    live = load("sample-live.json")
    assert isinstance(live["HO-104"]["order"]["lines"], dict)
    assert "SHIP" in live["HO-104"]["order"]["lines"]
    assert live["TK-101"]["text"] and live["TK-101"]["ticket"]["order_id"] == "HO-101"


async def test_tk101_rain_jacket_too_big_is_refunded(real):
    w, desk = real
    r = await deliver(w, desk, "TK-101")
    assert r["status"] == "handled", r
    refunds = w.made("payments_refund")
    assert len(refunds) == 1
    assert refunds[0]["order_id"] == "HO-101" and refunds[0]["line_id"] == "L1"
    assert refunds[0]["amount"] == 17200          # 180.00 paid, less the return fee, in cents
    assert w.made("payments_label") == [{"order_id": "HO-101", "line_id": "L1", "free": False}]
    assert w.made("helpdesk_set_status")[-1]["status"] == "solved"
    assert w.made("helpdesk_reply"), "the customer got no reply"


async def test_tk104_cracked_headlamp_gets_replacement_and_free_label(real):
    w, desk = real
    r = await deliver(w, desk, "TK-104")
    assert r["status"] == "handled", r
    assert w.made("payments_replacement") == [{"order_id": "HO-104", "line_id": "L1"}]
    assert w.made("payments_refund") == []
    assert w.made("payments_label")[0]["free"] is True
    assert all(a["line_id"] != "SHIP" for a in w.made("payments_label")), "shipping is not an item to return"


async def test_same_ticket_twice_acts_once(real):
    w, desk = real
    first = await deliver(w, desk, "TK-101")
    second = await deliver(w, desk, "TK-101")
    assert first == second
    keys = [k for t, _, k in w.calls if t == "payments_refund"]
    assert len(set(keys)) == 1, "a second refund was attempted under a new key"


async def test_unknown_order_does_not_crash_or_move_money(real):
    """The live copy answers an unknown order with status error / order_unknown (saved in sample-101)."""
    w, desk = real
    w.live["TK-900"] = copy.deepcopy(w.live["TK-101"])
    w.live["TK-900"]["ticket"].update(id="TK-900", order_id="HO-900")
    w.live["TK-900"].update(ticket_id="TK-900", text="My jacket from order HO-900 is too big, money back please.")
    w.live["TK-900"]["ticket"]["text"] = w.live["TK-900"]["text"]
    r = await deliver(w, desk, "TK-900")
    assert r["status"] != "failed", r
    assert w.made("payments_refund") == [] and w.made("payments_credit") == []
    assert w.made("helpdesk_reply") or w.made("helpdesk_note"), "the ticket was left without a word"


async def test_unknown_ticket_answer_is_an_error_not_a_ticket(real):
    w, _ = real
    with pytest.raises(WorldToolError):
        await Services(w).get_ticket("TK-404")
