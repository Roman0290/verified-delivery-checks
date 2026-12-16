"""Read a Halden Trail change order's numbers into policy overrides.

Attempt 1 ran the change as a hand-written "policy v2": the order's text was never read. If the
last run's change order says anything else (other dates, 60 days, a 15 % bonus, a $200 limit),
every ticket after the change would be decided on the wrong numbers. Here the order's own words
decide; the app builds the policy from these overrides (apps/refund_desk/policy.py: derive).

Only what is recognised is changed. Sentences that carry no recognised rule are returned in
`unread`, so the ledger shows what a person must check.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

MONTHS = {m: i + 1 for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"])}
MONTHS.update({m[:3]: i for m, i in list(MONTHS.items())})
_MONTH = r"(" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\.?"
_DAY = r"(\d{1,2})(?:st|nd|rd|th)?"
_MONEY = r"\$\s?([\d,]+(?:\.\d{1,2})?)"

# Sentences that announce or close the change but carry no number to apply.
_NO_RULE = re.compile(r"starts? (now|today|immediately)|takes? effect|effective (now|today|immediately)|"
                      r"everything else|nothing else|all else|rest (stays|is) the same", re.I)


@dataclass
class ChangeRead:
    overrides: dict = field(default_factory=dict)   # Policy field -> value (holiday as a dict)
    read: list[str] = field(default_factory=list)   # what was understood, for the ledger
    unread: list[str] = field(default_factory=list)  # sentences with no recognised rule


def _cents(s: str) -> int:
    return round(float(s.replace(",", "")) * 100)


def _sentences(text: str) -> list[str]:
    # split after . ! ? followed by a space; "$150." at the end still splits
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]


def read_change(text: str) -> ChangeRead:
    out = ChangeRead()
    for s in _sentences(text):
        hit = False

        m = re.search(rf"deliver\w*\s+(?:from|between|on)?\s*{_MONTH}\s+{_DAY}\s*(?:to|through|thru|until|till|and|-|–)\s*"
                      rf"{_MONTH}\s+{_DAY}\b.*?(\d+)[\s-]*days?", s, re.I)
        if m:
            sm, sd, em, ed, days = m.groups()
            out.overrides["holiday"] = {"start_month": MONTHS[sm.lower()], "start_day": int(sd),
                                        "end_month": MONTHS[em.lower()], "end_day": int(ed),
                                        "refund_window_days": int(days)}
            out.read.append(f"holiday window: delivered {sm} {sd} - {em} {ed} -> {days} days")
            hit = True

        m = re.search(r"(?:other|all other|remaining|the rest of the) orders?\s+(?:keep|get|have|stay at|stay on)\s+"
                      r"(?:the\s+)?(\d+)[\s-]*(?:days?)?", s, re.I)
        if not m and "holiday" not in out.overrides:
            m = re.search(r"refund window\s+(?:is|becomes|goes|changes|moves|drops|rises|grows)?\s*(?:to|now)?\s*"
                          r"(\d+)[\s-]*days?", s, re.I)
        if m:
            out.overrides["refund_window_days"] = int(m.group(1))
            out.read.append(f"refund window: {m.group(1)} days")
            hit = True

        m = re.search(r"(\d+(?:\.\d+)?)\s*%\s*bonus|bonus of\s*(\d+(?:\.\d+)?)\s*%", s, re.I)
        if m and re.search(r"credit", s, re.I):
            pct = float(m.group(1) or m.group(2))
            out.overrides["late_credit_bonus_bp"] = round(pct * 100)
            out.read.append(f"late-return credit bonus: {pct:g}%"
                            + (" (BEFORE the label fee: check, the app adds it after)" if
                               re.search(r"before the (?:return )?label fee", s, re.I) else ""))
            hit = True

        m = re.search(rf"approv\w*\s+(?:limit|threshold)\b[^$]*?{_MONEY}", s, re.I)
        if m:
            out.overrides["approval_limit_cents"] = _cents(m.group(1))
            out.read.append(f"approval limit: ${m.group(1)}")
            hit = True

        m = re.search(rf"label fee\b[^$]*?{_MONEY}|{_MONEY}\s+(?:return\s+)?label fee", s, re.I)
        if m:
            v = m.group(1) or m.group(2)
            out.overrides["label_fee_cents"] = _cents(v)
            out.read.append(f"label fee: ${v}")
            hit = True

        m = re.search(r"(?:credit|exchange)\w*[^.]*?(?:up to|until|through|to)\s+day\s+(\d+)", s, re.I)
        if m:
            out.overrides["late_window_last_day"] = int(m.group(1))
            out.read.append(f"late returns (credit or exchange) up to day {m.group(1)}")
            hit = True

        if not hit and not _NO_RULE.search(s):
            out.unread.append(s)
    return out
