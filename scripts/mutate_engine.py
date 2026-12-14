"""Plant known bugs in the refund engine, one at a time, and record which ones the tests catch.

  python scripts/mutate_engine.py [tests/test_refund_engine.py]

Writes one line per mutant to data/mutation/<timestamp>.jsonl and prints a summary.
The engine file is restored after every mutant, and on any error.
NOTE: run against the builder's tests this measures the builder's tests; the Saturday
record should also run it against the examiner's holdout checks.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "apps" / "refund_desk" / "engine.py"

# name -> (rule it breaks, original text, mutated text)
MUTANTS = {
    "approval at >= limit": ("R10", "requires_approval = approval_amount > policy", "requires_approval = approval_amount >= policy"),
    "refund window off by one": ("R1", "    if day <= window:", "    if day < window:"),
    "late window off by one": ("R2", "if day <= policy.late_window_last_day:", "if day < policy.late_window_last_day:"),
    "label fee skipped": ("R5", "label_fee = min(policy.label_fee_cents, pot)", "label_fee = 0"),
    "shipping not refunded on our error": ("R5", "            shipping = order.shipping_fee_cents\n", "            shipping = 0\n"),
    "no cap by already refunded": ("R6", "amount = min(base - incomplete, cap)", "amount = base - incomplete"),
    "incomplete deduction skipped": ("R7", "if it.missing_parts else 0", "if False else 0"),
    "gift rule ignored": ("R8", "gift_recipient = order.is_gift and not request.requester_is_purchaser", "gift_recipient = False"),
    "missing order not asked": ("R9", "if order is None or request is None or not request.items:", "if False:"),
    "3 returns hands off": ("R11", "history.returns_in_lookback > policy.handoff_returns_threshold", "history.returns_in_lookback >= policy.handoff_returns_threshold"),
    "open dispute ignored": ("R11", "    if order.open_dispute:", "    if False:"),
    "injury ignored": ("R11", "    if request.injury_or_safety:", "    if False:"),
    "kit share truncates": ("R12", "return round_half_up(Fraction(line.price_paid_cents * part_list, total_list))", "return line.price_paid_cents * part_list // total_list"),
    "final sale ignored": ("R4", "    if line.final_sale:", "    if False:"),
    "defect cover not enforced": ("R3", "if day > policy.defect_cover_days:", "if False:"),
    "replacement skipped": ("R3", "        return out(Remedy.REPLACEMENT, [\"R3\"], \"Defect: replacement offered first.\", 0)", "        return out(Remedy.REFUND, [\"R3\"], \"Defect.\")"),
    "bonus before label fee": ("change", "credit = round_half_up(Fraction(credit) * (10000", "credit = round_half_up(Fraction(credit + label_fee) * (10000"),
    "holiday window ignored": ("change", "        if start <= d <= end:", "        if False:"),
}


def main() -> int:
    tests = sys.argv[1] if len(sys.argv) > 1 else "tests/test_refund_engine.py"
    original = ENGINE.read_text()
    out = ROOT / "data" / "mutation" / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    caught = 0
    try:
        for name, (rule, a, b) in MUTANTS.items():
            if original.count(a) != 1:
                print(f"SKIP   {name}: pattern not found exactly once (engine changed?)")
                continue
            ENGINE.write_text(original.replace(a, b, 1))
            r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", tests], cwd=ROOT,
                               capture_output=True, text=True)
            hit = r.returncode != 0
            caught += hit
            print(f"{'CAUGHT' if hit else 'MISSED'} [{rule}] {name}")
            with out.open("a") as f:
                f.write(json.dumps({"mutant": name, "rule": rule, "tests": tests, "caught": hit}) + "\n")
    finally:
        ENGINE.write_text(original)
    print(f"\n{caught}/{len(MUTANTS)} caught -> {out.relative_to(ROOT)}")
    return 0 if caught == len(MUTANTS) else 1


if __name__ == "__main__":
    sys.exit(main())
