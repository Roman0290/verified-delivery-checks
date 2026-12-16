"""Halden Trail returns policy as data. One frozen Policy per version.

Rule numbers (R1..R12) refer to the brief's policy version 1. Every value here is a number
the client stated; values the client did not state are marked DEFAULT with the reason, so
they can be confirmed with the right person.
"""

from __future__ import annotations

from dataclasses import dataclass, fields, replace


@dataclass(frozen=True)
class HolidayWindow:
    """Orders delivered between (start_month, start_day) and (end_month, end_day) inclusive,
    in the delivery's own year, get `refund_window_days` instead of the normal window."""
    start_month: int
    start_day: int
    end_month: int
    end_day: int
    refund_window_days: int


@dataclass(frozen=True)
class Policy:
    version: str
    refund_window_days: int = 30            # R1: day 0 = delivery day; day 30 inside, 31 outside
    late_window_last_day: int = 60          # R2: credit or exchange up to day 60
    defect_cover_days: int = 365            # R3: 1 year from delivery
    label_fee_cents: int = 800              # R5: $8, once per return, when not our error
    incomplete_deduction_bp: int = 1500     # R7: 15% of the item (basis points)
    approval_limit_cents: int = 25000       # R10: strictly above $250 needs approval
    late_credit_bonus_bp: int = 0           # change order: 10% on late-return credit, after the label fee
    handoff_returns_threshold: int = 3      # R11: MORE than 3 returns in the lookback -> person
    returns_lookback_days: int = 90         # R11
    holiday: HolidayWindow | None = None
    # DEFAULT: which calendar date "today" is. The scenario runs its clock in US Eastern
    # (shift Mon 08:00 - Tue 20:00 US Eastern). Confirm with Sam (IT) or Ivy in discovery.
    timezone: str = "America/New_York"
    # DEFAULT: what a rejected refund approval (R10) does; no money moves either way.
    #   "decline": reply to the customer that the refund was not approved, close the ticket (solved).
    #   "person":  internal note, ticket to a person (with_person), no reply.
    # Attempt 1 used "person" and TK-125 (rejected by Tomás) was graded a wrong outcome. Tomás's
    # answer in discovery ("When you reject a refund approval, what should happen?") settles it.
    on_rejected_approval: str = "decline"


POLICY_V1 = Policy(version="v1")

# Change order (Rosa): holiday window for deliveries Nov 15 - Dec 31 gets 45 days; late-return
# credit +10% after the label fee; approval limit drops to $150. Everything else unchanged.
POLICY_V2 = Policy(
    version="v2",
    late_credit_bonus_bp=1000,
    approval_limit_cents=15000,
    holiday=HolidayWindow(start_month=11, start_day=15, end_month=12, end_day=31, refund_window_days=45),
)

POLICIES = {p.version: p for p in (POLICY_V1, POLICY_V2)}


def derive(base: Policy, version: str, overrides: dict) -> Policy:
    """A change order's policy: base with the numbers the harness read from the order's text
    (harness/change_order.py). Unknown keys are refused, so a typo cannot pass silently."""
    known = {f.name for f in fields(Policy)}
    unknown = set(overrides) - known
    if unknown:
        raise ValueError(f"unknown policy fields in change: {sorted(unknown)}")
    values = dict(overrides)
    if isinstance(values.get("holiday"), dict):
        values["holiday"] = HolidayWindow(**values["holiday"])
    return replace(base, version=version, **values)
