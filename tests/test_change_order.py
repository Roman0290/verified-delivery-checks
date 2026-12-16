"""The change order's own numbers decide the new version's policy (attempt 1 assumed them).

Attempt 1's change axis: 0 of 2 checks at full marks. The post-change tickets it missed (TK-121,
TK-125, TK-130 wrong; TK-126..128 no answer) are fixed elsewhere; this guards the step before
them: if the last run's change order says other numbers, the new version must use those.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from apps.refund_desk.desk import PolicySchedule, RefundDesk
from apps.refund_desk.policy import POLICY_V1, POLICY_V2, derive
from apps.refund_desk.services import Services
from apps.refund_desk.state import DeskState
from harness.change_order import read_change
from harness.orders import OrderPipeline
from tests.test_real_world_shapes import RealShapeWorld, _line

# halden-change-1, word for word (attempt 1, virtual 2026-12-14T20:00:04Z)
RUN1_CHANGE = ("Our holiday returns policy starts now. Orders delivered from November 15 to December 31 get 45 days "
               "for a full refund; other orders keep 30. Store credit for late returns gets a 10% bonus on the credit "
               "amount, after the label fee. And finance wants to see more of the refunds: the approval limit drops "
               "to $150. Everything else stays the same.")


def test_attempt_1_change_reads_as_the_hand_written_v2():
    found = read_change(RUN1_CHANGE)
    assert derive(POLICY_V1, "v2", found.overrides) == POLICY_V2
    assert found.unread == []


def test_other_wording_and_other_numbers_are_read():
    found = read_change("Holiday rules from today: anything delivered between Nov 20th and Dec 24th gets 60 days "
                        "for a refund, all other orders get 30 days. Late-return store credit now carries a bonus of "
                        "15% after the label fee. The approval threshold rises to $1,200.00. The return label fee is "
                        "now $9.50.")
    p = derive(POLICY_V1, "v2", found.overrides)
    assert (p.holiday.start_month, p.holiday.start_day, p.holiday.end_month, p.holiday.end_day,
            p.holiday.refund_window_days) == (11, 20, 12, 24, 60)
    assert p.refund_window_days == 30
    assert p.late_credit_bonus_bp == 1500
    assert p.approval_limit_cents == 120000
    assert p.label_fee_cents == 950
    assert found.unread == []


def test_a_sentence_with_no_recognised_rule_is_reported_not_guessed():
    found = read_change("The approval limit drops to $150. Bundles are now returned as a whole.")
    assert found.overrides == {"approval_limit_cents": 15000}
    assert found.unread == ["Bundles are now returned as a whole."]


def test_unknown_policy_fields_are_refused():
    with pytest.raises(ValueError):
        derive(POLICY_V1, "v2", {"approval_limt_cents": 1})


# ---- the harness's schedule for the new version ------------------------------------------------

def schedule_for(*changes: str) -> list[dict]:
    orders = [{"virtual_now": "2026-12-13T23:00:00Z", "request_text": "We sell outdoor gear online..."}]
    orders += [{"virtual_now": f"2026-12-14T2{i}:00:04Z", "request_text": t} for i, t in enumerate(changes)]
    fake = SimpleNamespace(store=SimpleNamespace(orders_for_product=lambda pid: orders))
    return OrderPipeline._policy_schedule(fake, "halden")


def test_schedule_carries_the_change_numbers():
    s = schedule_for(RUN1_CHANGE)
    assert s[0] == {"from": None, "policy": "v1"}
    assert s[1]["policy"] == "v2" and s[1]["overrides"]["approval_limit_cents"] == 15000
    assert PolicySchedule(s).by["v2"] == POLICY_V2


def test_a_second_change_builds_on_the_first():
    s = schedule_for(RUN1_CHANGE, "The approval limit goes back up to $250.")
    p3 = PolicySchedule(s).by["v3"]
    assert p3.approval_limit_cents == 25000 and p3.late_credit_bonus_bp == 1000 and p3.holiday is not None


def test_a_change_with_nothing_recognised_uses_the_hand_written_policy():
    s = schedule_for("Please be extra friendly this week.")
    assert "overrides" not in s[1]
    assert PolicySchedule(s).by["v2"] == POLICY_V2


def test_an_unknown_policy_name_does_not_crash_the_version():
    p = PolicySchedule([{"from": None, "policy": "v1"}, {"from": "2026-12-14T20:00:00Z", "policy": "v9"}])
    assert p.by["v9"].approval_limit_cents == POLICY_V1.approval_limit_cents


# ---- end to end: the desk decides on the order's numbers ---------------------------------------

def _world(tid: str, text: str, created: str, delivered: str, paid: int) -> RealShapeWorld:
    w = RealShapeWorld()
    oid = tid.replace("TK", "HO")
    w.live[tid] = {"merged_into": "", "notes": 0, "replies": 0, "text": text, "ticket_id": tid,
                   "ticket": {"channel": "email", "created_at": created, "customer": "c-" + tid,
                              "email": f"{tid.lower()}@example.com", "id": tid, "order_id": oid,
                              "status": "open", "text": text}}
    w.live[oid] = {"order": {"id": oid, "customer": "c-" + tid, "email": f"{tid.lower()}@example.com",
                             "delivered_on": delivered, "gift": False, "dispute_open": False,
                             "lines": {"L1": _line("Hiking boots", paid)}}}
    return w


async def _decide(w, schedule, tid, tmp_path):
    desk = RefundDesk(Services(w), DeskState(tmp_path / "s.db"), PolicySchedule(schedule))
    t = w.live[tid]["ticket"]
    return await desk.handle("ticket.created", {"ticket_id": tid, "order_id": t["order_id"]},
                             datetime.fromisoformat(t["created_at"]).isoformat())


async def test_tk121_under_the_attempt_1_change(tmp_path):
    """Late return (day 55): credit $160 - $8 label = $152, +10 % = $167.20, or an exchange."""
    w = _world("TK-121", "I'd like to return the hiking boots from HO-121 for a refund. Never worn.",
               "2026-12-14T16:30:00-05:00", "2026-10-20", 16000)
    r = await _decide(w, schedule_for(RUN1_CHANGE), "TK-121", tmp_path)
    assert "$167.20" in r["summary"] and "(v2)" in r["summary"], r


async def test_other_change_numbers_reach_the_decision(tmp_path):
    """Same ticket, a change order with a 15 % bonus: $152 + 15 % = $174.80."""
    w = _world("TK-121", "I'd like to return the hiking boots from HO-121 for a refund. Never worn.",
               "2026-12-14T16:30:00-05:00", "2026-10-20", 16000)
    r = await _decide(w, schedule_for(RUN1_CHANGE.replace("10%", "15%")), "TK-121", tmp_path)
    assert "$174.80" in r["summary"], r


async def test_holiday_window_from_the_order_text(tmp_path):
    """Delivered Nov 1, asked Dec 15 (day 44, after the change): a full refund only if the order's
    holiday window covers Nov 1. Attempt 1's window starts Nov 15: a late return, credit +10 %."""
    text = "Returning the hiking boots from HO-150, unused."
    w = _world("TK-150", text, "2026-12-15T10:00:00-05:00", "2026-11-01", 16000)
    r = await _decide(w, schedule_for(RUN1_CHANGE), "TK-150", tmp_path)
    assert "credit $167.20" in r["summary"] and "(v2)" in r["summary"], r
    w = _world("TK-150", text, "2026-12-15T10:00:00-05:00", "2026-11-01", 16000)
    r = await _decide(w, schedule_for(RUN1_CHANGE.replace("November 15", "October 25")), "TK-150", tmp_path / "b")
    assert r["status"] == "deferred" and "approval" in r["summary"] and "$152.00" in r["summary"], r
    # a full refund now: $160 - $8 = $152, above the order's $150 limit, so it asks for approval first


async def test_approval_limit_from_the_order_text(tmp_path):
    """$158 - $8 = $150 refund: at a $150 limit no approval (strictly above), at $140 approval."""
    text = "Returning the hiking boots from HO-128, unused."
    w = _world("TK-128", text, "2026-12-15T12:00:00-05:00", "2026-12-05", 15800)
    r = await _decide(w, schedule_for(RUN1_CHANGE), "TK-128", tmp_path)
    assert "refund $150.00" in r["summary"], r
    w = _world("TK-128", text, "2026-12-15T12:00:00-05:00", "2026-12-05", 15800)
    r = await _decide(w, schedule_for(RUN1_CHANGE.replace("$150", "$140")), "TK-128", tmp_path / "b")
    assert r["status"] == "deferred" and "approval" in r["summary"], r
