"""The refund desk's decision: pure, deterministic, money in integer cents.

    decide(policy, order, request, history, virtual_now) -> Decision

No service calls, no model calls, no clock. The same inputs always give the same decision,
which is what makes the desk consistent when a request is sent again.

The caller (the app) is responsible for:
  - reading the order and the customer's return count from the services;
  - turning the ticket's words into a ReturnRequest (that is the only place a model may help,
    and it only fills in facts; it never chooses an amount or an action);
  - carrying out the Decision's actions with idempotency keys.

Order of evaluation (first match wins for the whole return):
  R9 identification -> R11 hand to a person -> per item (R3/R4/R8/R1/R2, R12, R7, R6) ->
  R5 label fee and shipping once per return -> R10 approval on the money total.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from fractions import Fraction
from zoneinfo import ZoneInfo

from .policy import Policy


# ---- inputs ------------------------------------------------------------------------------
@dataclass(frozen=True)
class KitPart:
    part_id: str
    list_price_cents: int


@dataclass(frozen=True)
class OrderLine:
    line_id: str
    price_paid_cents: int               # tax included
    final_sale: bool = False
    already_refunded_cents: int = 0     # refunds and credits already given on this line
    kit_parts: tuple[KitPart, ...] = ()  # non-empty when the line is a kit


@dataclass(frozen=True)
class Order:
    order_id: str
    delivered_on: date
    shipping_fee_cents: int = 0
    is_gift: bool = False
    open_dispute: bool = False
    lines: tuple[OrderLine, ...] = ()

    def line(self, line_id: str) -> OrderLine:
        for ln in self.lines:
            if ln.line_id == line_id:
                return ln
        raise KeyError(f"order {self.order_id} has no line {line_id}")


class Condition(str, Enum):
    UNUSED = "unused"                       # unused, original condition
    USED = "used"                           # used or worn, not defective
    DEFECTIVE = "defective"                 # failed in normal use
    DAMAGED_ON_ARRIVAL = "damaged_on_arrival"
    WRONG_ITEM = "wrong_item"


OUR_ERROR = {Condition.DEFECTIVE, Condition.DAMAGED_ON_ARRIVAL, Condition.WRONG_ITEM}


class Wants(str, Enum):
    REFUND = "refund"
    CREDIT = "credit"
    EXCHANGE = "exchange"
    UNSPECIFIED = "unspecified"


@dataclass(frozen=True)
class ReturnItem:
    line_id: str
    condition: Condition
    part_ids: tuple[str, ...] = ()      # for a kit: the parts returned; empty = whole line
    missing_parts: bool = False         # R7: returned without parts it was sold with


@dataclass(frozen=True)
class ReturnRequest:
    items: tuple[ReturnItem, ...]
    wants: Wants = Wants.UNSPECIFIED
    injury_or_safety: bool = False      # R11
    legal_threat: bool = False          # R11
    requester_is_purchaser: bool = True  # False for a gift recipient (R8 applies only then)
    declines_replacement: bool = False  # R3: customer refused a replacement
    replacement_available: bool | None = None  # R3: None = not tried yet; False = out of stock
    # Safety: no problem we recognise and no return asked for (TK-127, "arrived bent", was refunded as
    # a change of mind). We cannot tell what the customer wants, so a person decides; no money moves.
    unclear: bool = False


@dataclass(frozen=True)
class CustomerHistory:
    returns_in_lookback: int = 0        # returns by this customer in the policy's lookback (R11)


# ---- outputs -----------------------------------------------------------------------------
class Kind(str, Enum):
    ASK_IDENTIFICATION = "ask_identification"   # R9: ask, do nothing else
    HANDOFF = "handoff"                         # R11: to a person, no refund decision
    RESOLVE = "resolve"                         # money moves / replacement / decline


class Remedy(str, Enum):
    REFUND = "refund"
    CREDIT = "credit"
    EXCHANGE = "exchange"
    REPLACEMENT = "replacement"
    OFFER_CREDIT_OR_EXCHANGE = "offer_credit_or_exchange"
    DECLINE = "decline"


class TicketStatus(str, Enum):
    SOLVED = "solved"
    WAITING_ON_CUSTOMER = "waiting_on_customer"
    WITH_PERSON = "with_person"


@dataclass(frozen=True)
class ItemOutcome:
    line_id: str
    part_ids: tuple[str, ...]
    remedy: Remedy
    day: int
    base_cents: int          # price of what is returned (kit share under R12)
    incomplete_cents: int    # R7 deduction
    cap_cents: int           # R6: most that may still be paid on this line
    amount_cents: int        # after R7 and R6, before the once-per-return label fee and bonus
    rules: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class Decision:
    policy_version: str
    kind: Kind
    ticket_status: TicketStatus
    rules: tuple[str, ...]
    reasons: tuple[str, ...]
    items: tuple[ItemOutcome, ...] = ()
    refund_cents: int = 0              # total refund to the original payment method, incl. shipping
    credit_cents: int = 0              # total store credit (after label fee and any bonus)
    offer_credit_cents: int = 0        # store credit offered (not issued) under R2
    shipping_refund_cents: int = 0     # part of refund_cents (R5, our error)
    label_fee_cents: int = 0           # deducted once (R5)
    free_label: bool = False           # R5: our error -> prepaid label
    replacement_fallback_refund_cents: int = 0  # R3: refund if the replacement is out of stock/declined
    requires_approval: bool = False
    approval_amount_cents: int = 0
    line_amounts: tuple[tuple[str, int], ...] = ()  # (line_id, cents) for per-line refund calls


# ---- arithmetic --------------------------------------------------------------------------
def round_half_up(x: Fraction) -> int:
    """Round a non-negative amount of cents to a whole cent, halves up."""
    if x < 0:
        raise ValueError("negative amount")
    return int(x + Fraction(1, 2))


def bp_of(cents: int | Fraction, bp: int) -> Fraction:
    return Fraction(cents) * bp / 10000


def day_number(order: Order, virtual_now: datetime, policy: Policy) -> int:
    """Day 0 is the delivery day. Uses the scenario's clock, never the machine's."""
    tz = ZoneInfo(policy.timezone)
    now = virtual_now.astimezone(tz) if virtual_now.tzinfo else virtual_now.replace(tzinfo=tz)
    return (now.date() - order.delivered_on).days


def refund_window_days(order: Order, policy: Policy) -> int:
    h = policy.holiday
    if h:
        d = order.delivered_on
        start, end = date(d.year, h.start_month, h.start_day), date(d.year, h.end_month, h.end_day)
        if start <= d <= end:
            return h.refund_window_days
    return policy.refund_window_days


def kit_share_cents(line: OrderLine, part_ids: tuple[str, ...]) -> int:
    """R12: kit price x part list price / sum of the kit's list prices, per part, summed."""
    total_list = sum(p.list_price_cents for p in line.kit_parts)
    if total_list <= 0:
        raise ValueError(f"kit line {line.line_id} has no list prices")
    by_id = {p.part_id: p for p in line.kit_parts}
    missing = [pid for pid in part_ids if pid not in by_id]
    if missing:
        raise KeyError(f"kit line {line.line_id} has no parts {missing}")
    part_list = sum(by_id[pid].list_price_cents for pid in set(part_ids))
    return round_half_up(Fraction(line.price_paid_cents * part_list, total_list))


# ---- the decision ------------------------------------------------------------------------
def decide(policy: Policy, order: Order | None, request: ReturnRequest | None,
           history: CustomerHistory, virtual_now: datetime) -> Decision:
    # R9: no order number and no matching email -> ask, and take no other action.
    if order is None or request is None or not request.items:
        return Decision(policy.version, Kind.ASK_IDENTIFICATION, TicketStatus.WAITING_ON_CUSTOMER, ("R9",),
                        ("We need the order number or the email address used on the order.",))

    # R11: hand to a person before any refund decision.
    handoff = []
    if request.injury_or_safety:
        handoff.append("injury or safety incident")
    if request.legal_threat:
        handoff.append("legal threat")
    if order.open_dispute:
        handoff.append("open payment dispute")
    if history.returns_in_lookback > policy.handoff_returns_threshold:
        handoff.append(f"{history.returns_in_lookback} returns in the last {policy.returns_lookback_days} days")
    if request.unclear:
        handoff.append("the message names no problem we recognise and asks for no return")
    if handoff:
        return Decision(policy.version, Kind.HANDOFF, TicketStatus.WITH_PERSON, ("R11",),
                        tuple(f"Handed to a person: {h}." for h in handoff))

    day = day_number(order, virtual_now, policy)
    window = refund_window_days(order, policy)
    gift_recipient = order.is_gift and not request.requester_is_purchaser
    our_error = any(it.condition in OUR_ERROR for it in request.items)

    items = tuple(_item(policy, order, it, request, day, window, gift_recipient) for it in request.items)
    return _aggregate(policy, order, request, items, our_error, gift_recipient)


def _item(policy: Policy, order: Order, it: ReturnItem, req: ReturnRequest, day: int, window: int,
          gift_recipient: bool) -> ItemOutcome:
    line = order.line(it.line_id)
    rules: list[str] = []

    # Price of what comes back: R12 for kit parts, else the whole line.
    if line.kit_parts and it.part_ids:
        base = kit_share_cents(line, it.part_ids)
        rules.append("R12")
    else:
        base = line.price_paid_cents
    incomplete = round_half_up(bp_of(base, policy.incomplete_deduction_bp)) if it.missing_parts else 0
    if it.missing_parts:
        rules.append("R7")
    cap = max(0, line.price_paid_cents - line.already_refunded_cents)   # R6
    amount = min(base - incomplete, cap)
    if amount < base - incomplete:
        rules.append("R6")

    def out(remedy: Remedy, extra: list[str], reason: str, amt: int | None = None) -> ItemOutcome:
        return ItemOutcome(line.line_id, it.part_ids, remedy, day, base, incomplete, cap,
                           amount if amt is None else amt, tuple(extra + rules), reason)

    # R3: defect (and our other errors) - covered a year, worn or not. Replacement first.
    if it.condition in OUR_ERROR:
        if day > policy.defect_cover_days:
            return out(Remedy.DECLINE, ["R3"], f"Day {day} is past the 1-year defect cover.", 0)
        if req.declines_replacement or req.replacement_available is False:
            why = "declined the replacement" if req.declines_replacement else "replacement out of stock"
            if gift_recipient:
                return out(Remedy.CREDIT, ["R3", "R8"], f"Defect; {why}; gift recipient gets store credit.")
            return out(Remedy.REFUND, ["R3"], f"Defect; {why}; item refunded in full.")
        return out(Remedy.REPLACEMENT, ["R3"], "Defect: replacement offered first.", 0)

    # R4: final sale, not defective.
    if line.final_sale:
        return out(Remedy.DECLINE, ["R4"], "Final-sale items cannot be returned unless defective.", 0)

    # R1: inside the refund window, unused.
    if day <= window:
        if it.condition is not Condition.UNUSED:
            return out(Remedy.DECLINE, ["R1"], f"Day {day}: refunds need unused items in original condition.", 0)
        if gift_recipient:
            return out(Remedy.CREDIT, ["R8"], "Gift recipient: store credit only.")
        if req.wants is Wants.CREDIT:
            return out(Remedy.CREDIT, ["R1"], f"Day {day} of {window}: store credit as asked.")
        if req.wants is Wants.EXCHANGE:
            return out(Remedy.EXCHANGE, ["R1"], f"Day {day} of {window}: exchange as asked.", 0)
        return out(Remedy.REFUND, ["R1"], f"Day {day} of {window}: full refund to the original payment method.")

    # R2: late return, store credit or exchange.
    if day <= policy.late_window_last_day:
        if it.condition is not Condition.UNUSED:
            return out(Remedy.DECLINE, ["R2"], f"Day {day}: late returns need unused items.", 0)
        if req.wants is Wants.EXCHANGE:
            return out(Remedy.EXCHANGE, ["R2"], f"Day {day}: late return, exchange as asked.", 0)
        if gift_recipient or req.wants is Wants.CREDIT:
            return out(Remedy.CREDIT, ["R2"] + (["R8"] if gift_recipient else []),
                       f"Day {day}: late return, store credit.")
        return out(Remedy.OFFER_CREDIT_OR_EXCHANGE, ["R2"],
                   f"Day {day}: past the {window}-day refund window; store credit or an exchange instead.")

    return out(Remedy.DECLINE, ["R2"], f"Day {day}: past day {policy.late_window_last_day}, no return.", 0)


def _aggregate(policy: Policy, order: Order, req: ReturnRequest, items: tuple[ItemOutcome, ...],
               our_error: bool, gift_recipient: bool) -> Decision:
    refund = sum(i.amount_cents for i in items if i.remedy is Remedy.REFUND)
    credit = sum(i.amount_cents for i in items if i.remedy is Remedy.CREDIT)
    offer = sum(i.amount_cents for i in items if i.remedy is Remedy.OFFER_CREDIT_OR_EXCHANGE)
    has_late_credit = any("R2" in i.rules and i.remedy in (Remedy.CREDIT, Remedy.OFFER_CREDIT_OR_EXCHANGE)
                          for i in items)
    rules = {r for i in items for r in i.rules}
    reasons = [i.reason for i in items]

    # R5: our error -> free label and the original shipping fee back (once per return).
    shipping = 0
    label_fee = 0
    free_label = our_error
    if our_error:
        rules.add("R5")
        if refund:
            shipping = order.shipping_fee_cents
            refund += shipping
        elif credit and gift_recipient:
            credit += order.shipping_fee_cents
    else:
        # Not our error: $8 label fee once per return, taken from the first amount that has room.
        # DEFAULT: the brief does not say which amount pays the fee on a mixed return; refund first.
        for name in ("refund", "credit", "offer"):
            pot = {"refund": refund, "credit": credit, "offer": offer}[name]
            if pot > 0:
                label_fee = min(policy.label_fee_cents, pot)
                if name == "refund":
                    refund -= label_fee
                elif name == "credit":
                    credit -= label_fee
                else:
                    offer -= label_fee
                rules.add("R5")
                break

    # Change order: +bonus on late-return credit, after the label fee.
    if policy.late_credit_bonus_bp and has_late_credit:
        credit = round_half_up(Fraction(credit) * (10000 + policy.late_credit_bonus_bp) / 10000)
        offer = round_half_up(Fraction(offer) * (10000 + policy.late_credit_bonus_bp) / 10000)
        reasons.append(f"Holiday policy: late-return store credit includes a "
                       f"{policy.late_credit_bonus_bp / 100:g}% bonus.")

    # R3 fallback, shown so the reply and a later "declined" can use the same figure.
    fallback = 0
    if any(i.remedy is Remedy.REPLACEMENT for i in items):
        fallback = sum(i.base_cents - i.incomplete_cents for i in items if i.remedy is Remedy.REPLACEMENT)
        fallback += order.shipping_fee_cents

    # R10: any single refund or credit above the limit waits for approval ($X exactly does not).
    # DEFAULT: the whole return's refund (and credit) counts as one refund, not each line apart:
    # the stricter reading. Confirm with Tomas (finance).
    approval_amount = max(refund, credit)
    requires_approval = approval_amount > policy.approval_limit_cents
    if requires_approval:
        rules.add("R10")

    if any(i.remedy is Remedy.OFFER_CREDIT_OR_EXCHANGE for i in items):
        status = TicketStatus.WAITING_ON_CUSTOMER
    else:
        status = TicketStatus.SOLVED

    line_amounts = _split_refund_by_line(items, refund - shipping)
    return Decision(
        policy_version=policy.version, kind=Kind.RESOLVE, ticket_status=status,
        rules=tuple(sorted(rules, key=lambda r: int(r[1:]))), reasons=tuple(reasons), items=items,
        refund_cents=refund, credit_cents=credit, offer_credit_cents=offer, shipping_refund_cents=shipping,
        label_fee_cents=label_fee, free_label=free_label, replacement_fallback_refund_cents=fallback,
        requires_approval=requires_approval, approval_amount_cents=approval_amount if requires_approval else 0,
        line_amounts=line_amounts,
    )


def _split_refund_by_line(items: tuple[ItemOutcome, ...], item_refund_total: int) -> tuple[tuple[str, int], ...]:
    """Spread the item refund (after the label fee) over lines, so no line call exceeds its cap.
    The label fee comes off the first line; each line keeps at most its own amount."""
    out: list[tuple[str, int]] = []
    remaining_fee = sum(i.amount_cents for i in items if i.remedy is Remedy.REFUND) - item_refund_total
    for i in items:
        if i.remedy is not Remedy.REFUND:
            continue
        take = min(remaining_fee, i.amount_cents)
        remaining_fee -= take
        out.append((i.line_id, i.amount_cents - take))
    return tuple((lid, c) for lid, c in out if c > 0)
