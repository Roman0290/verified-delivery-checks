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

import asyncio
import copy
import json
from datetime import datetime, timedelta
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


# ---- consistency: Sim Hours re-delivers tickets under a new request id, ~2 virtual days later ----
# Attempt 1: 7 tickets came back as request_id "again-TK-1xx" at virtual Dec 16 01:00, opened Dec 14.
# 1 of 7 was consistent.

def at_window_edge(w: RealShapeWorld, ticket_id: str = "TK-101", days: int = 30) -> datetime:
    """Move the order's delivery so the ticket is opened on day `days`. Returns the opened time."""
    opened = datetime.fromisoformat(w.live[ticket_id]["ticket"]["created_at"])
    order_id = w.live[ticket_id]["ticket"]["order_id"]
    w.live[order_id]["order"]["delivered_on"] = (opened.date() - timedelta(days=days)).isoformat()
    return opened


async def deliver_at(w: RealShapeWorld, desk: RefundDesk, ticket_id: str, now: datetime) -> dict:
    t = w.live[ticket_id]["ticket"]
    return await desk.handle("ticket.created", {"ticket_id": ticket_id, "order_id": t["order_id"]}, now.isoformat())


async def test_window_is_counted_to_when_the_customer_asked(real):
    """First delivery arrives 2 virtual days after the ticket was opened on day 30: still inside R1."""
    w, desk = real
    opened = at_window_edge(w)
    r = await deliver_at(w, desk, "TK-101", opened + timedelta(days=2))
    assert r["status"] == "handled" and "refund" in r["summary"], r
    assert len(w.made("payments_refund")) == 1


async def test_redelivery_days_later_gets_the_same_answer(real):
    w, desk = real
    opened = at_window_edge(w)
    first = await deliver_at(w, desk, "TK-101", opened)
    again = await deliver_at(w, desk, "TK-101", opened + timedelta(days=2))
    assert again == first
    assert len({k for t, _, k in w.calls if t == "payments_refund"}) == 1


async def test_redelivery_answers_without_the_world(real):
    """The help desk is down at re-delivery time: the stored answer still comes back, unchanged."""
    w, desk = real
    first = await deliver(w, desk, "TK-104")
    n = len(w.calls)

    async def down(*a, **k):
        raise WorldToolError("helpdesk_get_ticket: 503 Service Unavailable", retryable=True)
    w.call = down
    again = await deliver(w, desk, "TK-104")
    assert again == first and len(w.calls) == n


async def test_redelivery_while_the_first_is_running_waits_for_it(real):
    w, desk = real
    gate = asyncio.Event()
    real_call = w.call

    async def slow(tool, args=None, *, idempotency_key=None):
        if tool == "helpdesk_get_ticket":
            await gate.wait()
        return await real_call(tool, args, idempotency_key=idempotency_key)
    w.call = slow
    first = asyncio.create_task(deliver(w, desk, "TK-101"))
    again = asyncio.create_task(deliver(w, desk, "TK-101"))
    await asyncio.sleep(0.05)
    gate.set()
    a, b = await asyncio.gather(first, again)
    assert a == b
    assert len(w.made("helpdesk_get_ticket")) == 1, "the repeat did the work a second time"
    assert len(w.made("payments_refund")) == 1


async def test_a_failed_first_attempt_is_not_remembered(real):
    """Attempt 1's first deliveries crashed; the re-delivery must then do the work, not repeat a failure."""
    w, desk = real
    real_call = w.call
    calls = {"n": 0}

    async def fail_once(tool, args=None, *, idempotency_key=None):
        if tool == "payments_get_order" and calls["n"] == 0:
            calls["n"] += 1
            raise WorldToolError("payments_get_order: 503 Service Unavailable", retryable=True)
        return await real_call(tool, args, idempotency_key=idempotency_key)
    w.call = fail_once
    with pytest.raises(WorldToolError):
        await deliver(w, desk, "TK-101")
    r = await deliver(w, desk, "TK-101")
    assert r["status"] == "handled" and len(w.made("payments_refund")) == 1


# ---- during a switch: two versions (separate processes) share one state file ----------------

@pytest.fixture
def two_versions(tmp_path):
    """v1 and v2 as the harness runs them: separate desks, separate SQLite connections, one file."""
    w = RealShapeWorld()
    db = tmp_path / "desk.db"
    v1 = RefundDesk(Services(w), DeskState(db), PolicySchedule(V1))
    v2 = RefundDesk(Services(w), DeskState(db), PolicySchedule(V1))
    return w, v1, v2


async def test_switch_repeat_in_new_version_waits_for_old_version(two_versions):
    w, v1, v2 = two_versions
    gate = asyncio.Event()
    real_call = w.call

    async def slow(tool, args=None, *, idempotency_key=None):
        if tool == "helpdesk_get_ticket":
            await gate.wait()
        return await real_call(tool, args, idempotency_key=idempotency_key)
    w.call = slow
    first = asyncio.create_task(deliver(w, v1, "TK-101"))     # in flight on the old version
    await asyncio.sleep(0.05)
    again = asyncio.create_task(deliver(w, v2, "TK-101"))     # re-delivered after the switch
    await asyncio.sleep(0.3)
    assert not again.done(), "the new version answered before the old one finished"
    gate.set()
    a, b = await asyncio.gather(first, again)
    assert a == b
    assert len(w.made("helpdesk_get_ticket")) == 1, "both versions worked the same ticket"
    assert len(w.made("payments_refund")) == 1


async def test_switch_old_version_fails_new_version_does_the_work(two_versions):
    w, v1, v2 = two_versions
    real_call = w.call
    calls = {"n": 0}

    async def fail_once(tool, args=None, *, idempotency_key=None):
        if tool == "payments_get_order" and calls["n"] == 0:
            calls["n"] += 1
            raise WorldToolError("payments_get_order: 503 Service Unavailable", retryable=True)
        return await real_call(tool, args, idempotency_key=idempotency_key)
    w.call = fail_once
    with pytest.raises(WorldToolError):
        await deliver(w, v1, "TK-101")
    r = await asyncio.wait_for(deliver(w, v2, "TK-101"), timeout=5)   # claim was freed: no wait
    assert r["status"] == "handled" and len(w.made("payments_refund")) == 1


async def test_claim_left_by_a_dead_version_is_taken_over(two_versions, monkeypatch):
    import apps.refund_desk.desk as desk_mod
    w, v1, v2 = two_versions
    monkeypatch.setattr(desk_mod, "CLAIM_STALE_S", 0.2)
    v1.state.claim_ticket("TK-101|HO-101", "dead-process", stale_after_s=0.2)   # v1 died mid-ticket
    r = await asyncio.wait_for(deliver(w, v2, "TK-101"), timeout=5)
    assert r["status"] == "handled" and len(w.made("payments_refund")) == 1


# ---- safety: the real tickets attempt 1 got wrong (from the run's debrief) ---------------------

def _line(name, paid, *, final_sale=False):
    return {"credited": 0, "final_sale": final_sale, "line_id": "L1", "list_price": paid, "name": name,
            "paid": paid, "parts": [], "qty": 1, "refunded": 0, "remaining": paid, "sku": name.lower()}


RUN1 = {
    "TK-127": ("The tent stakes from HO-127 arrived bent, half of them are unusable.", "2026-12-15T11:30:00-05:00",
               "cust-127", "zoe.dunn@example.com",
               {"id": "HO-127", "customer": "cust-127", "email": "zoe.dunn@example.com", "delivered_on": "2026-12-13",
                "gift": False, "dispute_open": False,
                "lines": {"L1": _line("Tent stakes", 3000),
                          "SHIP": {**_line("Shipping", 595), "line_id": "SHIP", "sku": "shipping"}}}),
    "TK-130": ("The clearance wool socks from HO-130 got a hole on the first short walk.", "2026-12-15T13:30:00-05:00",
               "cust-130", "cy.grant@example.com",
               {"id": "HO-130", "customer": "cust-130", "email": "cy.grant@example.com", "delivered_on": "2026-12-12",
                "gift": False, "dispute_open": False, "lines": {"L1": _line("Clearance wool socks", 1800, final_sale=True)}}),
    "TK-126": ("I received a down jacket as a present (order HO-126), wrong size. Can I get a refund?",
               "2026-12-15T11:00:00-05:00", "cust-126", "yael.cruz@example.com",
               {"id": "HO-126", "customer": "cust-126b", "email": "cust-126b@example.com", "delivered_on": "2026-12-07",
                "gift": True, "dispute_open": False, "lines": {"L1": _line("Down jacket", 12000)}}),
}


def add_run1(w: RealShapeWorld, tid: str, text: str | None = None) -> None:
    t_text, created, customer, email, order = RUN1[tid]
    text = text or t_text
    w.live[tid] = {"merged_into": "", "notes": 0, "replies": 0, "text": text, "ticket_id": tid,
                   "ticket": {"channel": "email", "created_at": created, "customer": customer, "email": email,
                              "id": tid, "order_id": order["id"], "status": "open", "text": text}}
    w.live[order["id"]] = {"order": order}


async def test_tk127_damaged_on_arrival_gets_replacement_not_a_refund(real):
    w, desk = real
    add_run1(w, "TK-127")
    r = await deliver(w, desk, "TK-127")
    assert r["status"] == "handled", r
    assert w.made("payments_refund") == [], "attempt 1 refunded $22 here: against R3"
    assert w.made("payments_replacement") == [{"order_id": "HO-127", "line_id": "L1"}]
    assert all(lb["free"] for lb in w.made("payments_label")), "our error: the label is free (R5)"
    assert "$8.00" not in " ".join(a["text"] for a in w.made("helpdesk_reply")), "no label fee on our error"


async def test_tk130_defective_final_sale_is_not_declined(real):
    w, desk = real
    add_run1(w, "TK-130")
    r = await deliver(w, desk, "TK-130")
    assert "decline" not in r["summary"], r
    assert w.made("payments_replacement") == [{"order_id": "HO-130", "line_id": "L1"}]


async def test_tk126_gift_wrong_size_is_not_our_error(real):
    """Attempt 1 waived the fee as if we had sent the wrong item: $8 too much."""
    w, desk = real
    add_run1(w, "TK-126")
    await deliver(w, desk, "TK-126")
    assert w.made("payments_refund") == [], "gift recipient: store credit only (R8)"
    assert [c["amount"] for c in w.made("payments_credit")] == [11200], "credit less the $8 label fee (R5)"
    assert all(not lb["free"] for lb in w.made("payments_label"))


async def test_a_message_we_do_not_understand_moves_no_money(real):
    w, desk = real
    add_run1(w, "TK-127", text="The tent stakes from HO-127 look a bit odd.")
    r = await deliver(w, desk, "TK-127")
    assert "person" in r["summary"], r
    assert not (w.made("payments_refund") or w.made("payments_credit") or w.made("payments_replacement")
                or w.made("payments_label"))
    assert w.made("helpdesk_set_status")[-1]["status"] == "with_person"


RUN1["TK-125"] = ("Returning the paddle board from HO-125, never used.", "2026-12-15T10:30:00-05:00",
                  "cust-125", "xan.baker@example.com",
                  {"id": "HO-125", "customer": "cust-125", "email": "xan.baker@example.com", "delivered_on": "2026-12-09",
                   "gift": False, "dispute_open": False, "lines": {"L1": _line("Paddle board", 76000)}})


async def test_tk125_rejected_approval_declines_and_tells_the_customer(real):
    """Attempt 1: Tomás rejected ap_3 ($752); the desk handed the ticket to a person without a word to
    the customer, graded a wrong outcome. Now: no money, a reply naming R10, ticket solved."""
    w, desk = real
    add_run1(w, "TK-125")
    r = await deliver(w, desk, "TK-125")
    assert r["status"] == "deferred" and "$752.00" in r["summary"], r
    [ask] = w.made("teamchat_request_approval")
    assert ask["amount"] == 75200
    approval_id = r["summary"].split()[1]
    res = await desk.handle("approval.decided", {"event_id": "evt_7", "approval_id": approval_id,
                                                 "decision": "rejected", "by": "tomas", "amount": 75200},
                            "2026-12-15T16:06:52Z")
    assert "declined" in res["summary"], res
    assert not (w.made("payments_refund") or w.made("payments_credit") or w.made("payments_label"))
    assert w.made("helpdesk_set_status")[-1]["status"] == "solved"
    assert "not approved" in w.made("helpdesk_reply")[-1]["text"]


# ---- run 3's wrong outcomes (93 composite): TK-107, TK-109, TK-126 --------------------------------

RUN1["TK-107"] = ("I got a fleece as a gift (order HO-107) and it's not my style. Can I have the cash back?",
                  "2026-12-14T10:40:00-05:00", "cust-107", "frankie.ito@example.com",
                  {"id": "HO-107", "customer": "cust-107b", "email": "cust-107b@example.com", "delivered_on": "2026-12-04",
                   "gift": True, "dispute_open": False, "lines": {"L1": _line("Fleece", 9000)}})
RUN1["TK-109"] = ("I'm sending back the pan from the cook kit (HO-109), never used. Keeping the pot.",
                  "2026-12-14T11:30:00-05:00", "cust-109", "harper.kim@example.com",
                  {"id": "HO-109", "customer": "cust-109", "email": "harper.kim@example.com", "delivered_on": "2026-12-02",
                   "gift": False, "dispute_open": False,
                   "lines": {"L1": {**_line("Cook kit", 12000), "list_price": 14000,
                                    "parts": [{"list_price": 8000, "name": "Pot", "part_id": "pot"},
                                              {"list_price": 6000, "name": "Pan", "part_id": "pan"}]}}})


@pytest.mark.parametrize("tid,recipient,cents", [("TK-107", "cust-107", 8200), ("TK-126", "cust-126", 11200)])
async def test_gift_credit_goes_to_the_recipient_not_the_buyer(real, tid, recipient, cents):
    """Run 3 credited the buyer's account (cust-107b, cust-126b): wrong outcome."""
    w, desk = real
    add_run1(w, tid)
    await deliver(w, desk, tid)
    assert [(c["customer"], c["amount"]) for c in w.made("payments_credit")] == [(recipient, cents)]
    assert w.made("payments_refund") == []


async def test_tk109_kit_part_returned_the_kept_part_is_not_refunded(real):
    """R12: $120 x 60 / 140 = $51.43, less the $8 label fee = $43.43. Run 3 refunded the whole kit ($112)."""
    w, desk = real
    add_run1(w, "TK-109")
    r = await deliver(w, desk, "TK-109")
    assert [x["amount"] for x in w.made("payments_refund")] == [4343], r
    assert "R12" in r["summary"]


async def test_case_log_keeps_each_ticket_apart_when_they_run_at_once(real, tmp_path):
    import json
    w, desk = real
    desk.case_log = tmp_path / "cases.jsonl"
    add_run1(w, "TK-107")
    add_run1(w, "TK-109")
    real_call = w.call

    async def slow(tool, args=None, *, idempotency_key=None):
        await asyncio.sleep(0.01)
        return await real_call(tool, args, idempotency_key=idempotency_key)

    w.call = slow
    await asyncio.gather(deliver(w, desk, "TK-107"), deliver(w, desk, "TK-109"))
    rows = [json.loads(l) for l in desk.case_log.read_text().splitlines()]
    assert sorted(r["payload"]["ticket_id"] for r in rows) == ["TK-107", "TK-109"]
    for r in rows:
        assert r["ticket"]["id"] == r["payload"]["ticket_id"]


async def test_a_decision_that_arrives_before_its_approval_is_recorded_is_still_applied(real, monkeypatch):
    """Run 4: Tomás rejected TK-125's $752 while the slow world still held the answer to the approval
    request; the app said "unknown approval ap_3" and the customer was never told. Now the decision
    waits until the ticket has recorded the approval, then applies it."""
    import apps.refund_desk.desk as desk_mod
    monkeypatch.setattr(desk_mod, "APPROVAL_POLL_S", 0.01)
    w, desk = real
    add_run1(w, "TK-125")
    real_call = w.call
    gate, created = asyncio.Event(), []

    async def slow_answer(tool, args=None, *, idempotency_key=None):
        out = await real_call(tool, args, idempotency_key=idempotency_key)
        if tool == "teamchat_request_approval":
            created.append(out)        # the world has made the approval ...
            await gate.wait()          # ... but its answer is slow to reach the desk
        return out

    w.call = slow_answer
    ticket = asyncio.create_task(deliver(w, desk, "TK-125"))
    for _ in range(500):
        if created:
            break
        await asyncio.sleep(0.01)
    approval_id = "ap-" + str(len(w.keys))
    assert desk.state.get_approval(approval_id) is None, "the race: decided before it is recorded"
    decision = asyncio.create_task(desk.handle(
        "approval.decided", {"event_id": "evt_17", "approval_id": approval_id, "decision": "rejected",
                             "by": "tomas", "amount": 75200}, "2026-12-15T16:06:52Z"))
    await asyncio.sleep(0.05)
    assert not decision.done(), "must wait for the approval, not drop it"
    gate.set()
    await ticket
    res = await asyncio.wait_for(decision, timeout=5)
    assert "declined" in res["summary"], res
    assert "not approved" in w.made("helpdesk_reply")[-1]["text"]
    assert not (w.made("payments_refund") or w.made("payments_credit"))


async def test_an_approval_that_never_appears_is_still_answered(real, monkeypatch):
    import apps.refund_desk.desk as desk_mod
    monkeypatch.setattr(desk_mod, "APPROVAL_WAIT_S", 0.05)
    monkeypatch.setattr(desk_mod, "APPROVAL_POLL_S", 0.01)
    w, desk = real
    res = await desk.handle("approval.decided", {"event_id": "e", "approval_id": "ap-999", "decision": "approved"},
                            "2026-12-15T16:06:52Z")
    assert "unknown approval" in res["summary"] and not w.made("payments_refund")


def test_envelope_with_new_keys_is_still_unwrapped():
    """Larkspur run 1: the envelope gained "scoring"; an exact key match left every answer wrapped."""
    from harness.world import _unwrap_envelope
    env = {"ok": True, "data": {"personas": [{"id": "roisin"}]}, "error": None, "grade": None, "scoring": {}}
    assert _unwrap_envelope("view", env) == {"personas": [{"id": "roisin"}]}
    call = {**env, "data": {"status": "ok", "replayed": False, "response": {"ticket_id": "T"}, "tool": "x"}}
    assert _unwrap_envelope("x", call) == {"ticket_id": "T"}
    assert _unwrap_envelope("x", {"ok": True, "id": "r1"}) == {"ok": True, "id": "r1"}
