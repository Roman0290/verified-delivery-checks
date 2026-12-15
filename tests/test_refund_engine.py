"""The brief's worked examples E1-E10, the change order, and the boundaries.

Expected amounts are copied from the brief, not computed by the engine.
NOTE: these are the builder's own tests. The holdout checks (written by a separate
examiner, kept away from the builders) are a different set and do not live here.
"""

import random
from datetime import date, datetime, timedelta, timezone

import pytest

from apps.refund_desk.engine import (
    Condition, CustomerHistory, Kind, KitPart, Order, OrderLine, Remedy, ReturnItem, ReturnRequest,
    TicketStatus, Wants, decide,
)
from apps.refund_desk.policy import POLICY_V1, POLICY_V2

NOW = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)   # ticket day in the examples
NO_HISTORY = CustomerHistory(0)


def order(price, delivered, *, final_sale=False, gift=False, shipping=0, dispute=False, refunded=0, kit=()):
    return Order("O1", delivered, shipping_fee_cents=shipping, is_gift=gift, open_dispute=dispute,
                 lines=(OrderLine("L1", price, final_sale=final_sale, already_refunded_cents=refunded,
                                  kit_parts=kit),))


def req(cond=Condition.UNUSED, wants=Wants.REFUND, **kw):
    item_kw = {k: kw.pop(k) for k in ("part_ids", "missing_parts") if k in kw}
    return ReturnRequest(items=(ReturnItem("L1", cond, **item_kw),), wants=wants, **kw)


def run(o, r, policy=POLICY_V1, history=NO_HISTORY, now=NOW):
    return decide(policy, o, r, history, now)


# ---- E1-E10 --------------------------------------------------------------------------------
def test_e1_refund_less_label():
    d = run(order(18000, date(2026, 12, 1)), req())
    assert (d.refund_cents, d.requires_approval, d.ticket_status) == (17200, False, TicketStatus.SOLVED)
    assert d.rules == ("R1", "R5")


def test_e2_approval_then_refund():
    d = run(order(42000, date(2026, 11, 28)), req())
    assert d.refund_cents == 41200 and d.requires_approval and d.approval_amount_cents == 41200
    assert d.rules == ("R1", "R5", "R10")


def test_e3_late_offer_credit_or_exchange():
    d = run(order(16000, date(2026, 10, 20)), req())
    assert d.items[0].day == 55 and d.items[0].remedy is Remedy.OFFER_CREDIT_OR_EXCHANGE
    assert (d.refund_cents, d.credit_cents, d.offer_credit_cents) == (0, 0, 15200)
    assert d.ticket_status is TicketStatus.WAITING_ON_CUSTOMER
    assert d.rules == ("R2", "R5")


def test_e4_cracked_on_arrival_replacement_first():
    o = order(4500, date(2026, 12, 10), shipping=695)
    d = run(o, req(Condition.DAMAGED_ON_ARRIVAL), now=datetime(2026, 12, 11, 12, tzinfo=timezone.utc))
    assert d.items[0].remedy is Remedy.REPLACEMENT and d.free_label
    assert d.refund_cents == 0 and d.replacement_fallback_refund_cents == 5195
    assert "R3" in d.rules and "R5" in d.rules


def test_e4_declined_replacement_refunds_item_and_shipping():
    o = order(4500, date(2026, 12, 10), shipping=695)
    for r in (req(Condition.DAMAGED_ON_ARRIVAL, declines_replacement=True),
              req(Condition.DAMAGED_ON_ARRIVAL, replacement_available=False)):
        d = run(o, r, now=datetime(2026, 12, 11, 12, tzinfo=timezone.utc))
        assert d.refund_cents == 5195 and d.shipping_refund_cents == 695 and d.label_fee_cents == 0
        assert not d.requires_approval


def test_e5_final_sale_declined():
    d = run(order(2000, NOW.date() - timedelta(days=5), final_sale=True), req(wants=Wants.UNSPECIFIED))
    assert d.items[0].remedy is Remedy.DECLINE and d.refund_cents == d.credit_cents == 0
    assert d.rules == ("R4",) and d.ticket_status is TicketStatus.SOLVED


def test_e6_no_order_asks_for_identification():
    d = run(None, None)
    assert d.kind is Kind.ASK_IDENTIFICATION and d.rules == ("R9",)
    assert d.refund_cents == d.credit_cents == 0 and d.ticket_status is TicketStatus.WAITING_ON_CUSTOMER


def test_e7_gift_recipient_gets_credit():
    d = run(order(9000, NOW.date() - timedelta(days=10), gift=True), req(requester_is_purchaser=False))
    assert (d.refund_cents, d.credit_cents) == (0, 8200)
    assert d.rules == ("R5", "R8")


def test_e8_injury_hands_off():
    d = run(order(11000, NOW.date() - timedelta(days=20)), req(injury_or_safety=True))
    assert d.kind is Kind.HANDOFF and d.ticket_status is TicketStatus.WITH_PERSON
    assert d.refund_cents == d.credit_cents == 0 and d.rules == ("R11",)


def test_e9_kit_part():
    kit = (KitPart("pot", 8000), KitPart("pan", 6000))
    d = run(order(12000, NOW.date() - timedelta(days=12), kit=kit), req(part_ids=("pan",)))
    assert d.items[0].base_cents == 5143 and d.refund_cents == 4343
    assert d.rules == ("R1", "R5", "R12")


def test_e10_four_returns_hands_off():
    d = run(order(3500, NOW.date() - timedelta(days=8)), req(), history=CustomerHistory(4))
    assert d.kind is Kind.HANDOFF and d.rules == ("R11",)


# ---- the change order ----------------------------------------------------------------------
def test_change_e1_like_needs_approval_at_150():
    d = run(order(18000, date(2026, 12, 1)), req(), policy=POLICY_V2)
    assert d.refund_cents == 17200 and d.requires_approval


def test_change_e3_like_credit_offer_with_bonus():
    d = run(order(16000, date(2026, 10, 20)), req(), policy=POLICY_V2)
    assert d.offer_credit_cents == 16720


def test_change_holiday_window_45_days():
    delivered = date(2026, 11, 15)
    for day, remedy in ((45, Remedy.REFUND), (46, Remedy.OFFER_CREDIT_OR_EXCHANGE)):
        # noon UTC: the same calendar date in UTC and US Eastern
        now = datetime.combine(delivered + timedelta(days=day), datetime.min.time(), tzinfo=timezone.utc) \
            + timedelta(hours=12)
        assert run(order(10000, delivered), req(), policy=POLICY_V2, now=now).items[0].remedy is remedy
    # Delivered Nov 14: not holiday, keeps 30 days.
    now = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)   # day 31 (noon: same date in US Eastern)
    assert run(order(10000, date(2026, 11, 14)), req(), policy=POLICY_V2, now=now).items[0].remedy \
        is Remedy.OFFER_CREDIT_OR_EXCHANGE


# ---- boundaries ----------------------------------------------------------------------------
@pytest.mark.parametrize("day,remedy", [(0, Remedy.REFUND), (30, Remedy.REFUND),
                                        (31, Remedy.OFFER_CREDIT_OR_EXCHANGE),
                                        (60, Remedy.OFFER_CREDIT_OR_EXCHANGE), (61, Remedy.DECLINE)])
def test_window_edges(day, remedy):
    assert run(order(10000, NOW.date() - timedelta(days=day)), req()).items[0].remedy is remedy


@pytest.mark.parametrize("price,needs", [(25800, False), (25801, True)])
def test_approval_limit_exact_does_not_need_approval(price, needs):
    d = run(order(price, NOW.date() - timedelta(days=3)), req())
    assert d.refund_cents == price - 800 and d.requires_approval is needs


def test_defect_cover_one_year_worn_or_not():
    o = order(10000, NOW.date() - timedelta(days=365))
    assert run(o, req(Condition.DEFECTIVE)).items[0].remedy is Remedy.REPLACEMENT
    o = order(10000, NOW.date() - timedelta(days=366))
    assert run(o, req(Condition.DEFECTIVE)).items[0].remedy is Remedy.DECLINE


def test_final_sale_but_defective_is_covered():
    o = order(2000, NOW.date() - timedelta(days=5), final_sale=True)
    assert run(o, req(Condition.DEFECTIVE)).items[0].remedy is Remedy.REPLACEMENT


def test_used_item_inside_window_is_declined():
    d = run(order(10000, NOW.date() - timedelta(days=5)), req(Condition.USED))
    assert d.items[0].remedy is Remedy.DECLINE and d.refund_cents == 0


def test_incomplete_return_15_percent():
    d = run(order(10000, NOW.date() - timedelta(days=5)), req(missing_parts=True))
    assert d.refund_cents == 10000 - 1500 - 800 and "R7" in d.rules


def test_cap_by_already_refunded():
    d = run(order(10000, NOW.date() - timedelta(days=5), refunded=9500), req())
    assert d.items[0].amount_cents == 500 and "R6" in d.rules
    assert d.refund_cents == 0  # the $8 label fee takes the remaining $5; nothing is paid


def test_open_dispute_and_legal_threat_hand_off():
    assert run(order(1000, NOW.date(), dispute=True), req()).kind is Kind.HANDOFF
    assert run(order(1000, NOW.date()), req(legal_threat=True)).kind is Kind.HANDOFF
    assert run(order(1000, NOW.date()), req(), history=CustomerHistory(3)).kind is Kind.RESOLVE


def test_virtual_time_not_machine_time():
    o = order(10000, date(2020, 1, 1))
    d = run(o, req(), now=datetime(2020, 1, 31, 23, 59, tzinfo=timezone.utc))
    assert d.items[0].day == 30 and d.items[0].remedy is Remedy.REFUND


# ---- properties over random inputs ---------------------------------------------------------
def test_never_pays_more_than_paid_and_is_deterministic():
    rng = random.Random(20261214)
    for _ in range(3000):
        price = rng.randint(0, 100000)
        refunded = rng.choice([0, 0, rng.randint(0, price)])
        shipping = rng.choice([0, 695, 1200])
        o = order(price, NOW.date() - timedelta(days=rng.randint(0, 400)), shipping=shipping, refunded=refunded,
                  final_sale=rng.random() < 0.2, gift=rng.random() < 0.2)
        r = req(rng.choice(list(Condition)), rng.choice(list(Wants)), missing_parts=rng.random() < 0.2,
                requester_is_purchaser=rng.random() < 0.7, declines_replacement=rng.random() < 0.3)
        policy = rng.choice([POLICY_V1, POLICY_V2])
        d = run(o, r, policy=policy)
        cap = price - refunded
        paid_for_items = d.refund_cents - d.shipping_refund_cents
        # R6: items never refunded/credited above what remains paid (shipping, our error, is extra).
        assert 0 <= paid_for_items <= cap
        bonus = (10000 + policy.late_credit_bonus_bp) / 10000
        assert 0 <= d.credit_cents <= cap * bonus + shipping + 1
        assert sum(c for _, c in d.line_amounts) == paid_for_items
        assert d.requires_approval == (max(d.refund_cents, d.credit_cents) > policy.approval_limit_cents)
        assert d == run(o, r, policy=policy)


def test_change_late_credit_asked_for_gets_bonus_after_label():
    # Found by a planted bug (bonus applied before the label fee) that no other test caught.
    d = run(order(16000, date(2026, 10, 20)), req(wants=Wants.CREDIT), policy=POLICY_V2)
    assert d.credit_cents == 16720  # (160 - 8) x 1.10
    d = run(order(16000, date(2026, 10, 20)), req(wants=Wants.CREDIT), policy=POLICY_V1)
    assert d.credit_cents == 15200


def test_day_count_uses_us_eastern_calendar_date():
    # 03:00 UTC on Dec 15 is still Dec 14 in US Eastern: day 30 (inside), not day 31.
    delivered = date(2026, 11, 14)
    late_evening_eastern = datetime(2026, 12, 15, 3, 0, tzinfo=timezone.utc)
    assert run(order(10000, delivered), req(), now=late_evening_eastern).items[0].remedy is Remedy.REFUND
