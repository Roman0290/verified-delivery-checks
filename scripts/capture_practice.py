"""Save the world's real answers from the PRACTICE copy, raw, so tests can use real shapes.

Use only in Phase 1 (order and build), with the factory token: service calls then go to the
practice copy, which `practice_reset` restores. Each answer is stored exactly as the world sent it
(the CallToolResult, envelope and errors included) under data/views/practice/<time>/.

  WORLD_MCP_URL=... WORLD_TOKEN=... python scripts/capture_practice.py                 # reads only
  ... python scripts/capture_practice.py --ticket TK-201 --order HO-201 --email a@b.c  # these ids too
  ... python scripts/capture_practice.py --scan 10        # also try TK-101..TK-110 and HO-101..HO-110
  ... python scripts/capture_practice.py --order HO-201 --writes   # changing calls on that order,
                                                                   # then practice_reset

Reads: view, policy_list, policy_read (every page), helpdesk_get_ticket, payments_get_order,
payments_find_orders, helpdesk_customer_returns, plus one unknown ticket and order.
Writes (--writes, needs an order): payments_refund (1 cent), payments_credit (1 cent),
payments_label, payments_replacement, teamchat_request_approval, teamchat_get_approval;
a repeated refund key, to see a replayed answer.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from harness.world import WorldClient, _tool_value  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class Capture:
    def __init__(self, w: WorldClient, out: Path):
        self.w, self.out, self.n = w, out, 0

    async def raw(self, tool: str, args: dict, label: str = "") -> object:
        """One call without retries; save the raw result. Returns the unwrapped value, or None on error."""
        self.n += 1
        name = f"{self.n:02d}-{tool}" + (f"-{re.sub(r'[^A-Za-z0-9_.-]', '_', label)}" if label else "")
        try:
            await self.w._ensure_initialized()
            result = await self.w._rpc("tools/call", {"name": tool, "arguments": args})
        except Exception as e:  # noqa: BLE001 - record and go on: every answer is worth keeping
            (self.out / f"{name}.json").write_text(json.dumps({"args": args, "exception": str(e)}, indent=1))
            print(f"  {tool:28} {label:14} EXCEPTION {str(e)[:100]}")
            return None
        (self.out / f"{name}.json").write_text(json.dumps({"args": args, "result": result}, indent=1, default=str))
        try:
            value = _tool_value(tool, result)
            print(f"  {tool:28} {label:14} ok")
            return value
        except Exception as e:  # noqa: BLE001
            print(f"  {tool:28} {label:14} error {str(e)[:100]}")
            return None


def first_line(order: dict) -> str | None:
    lines = (order.get("order", order) or {}).get("lines") or {}
    ids = list(lines) if isinstance(lines, dict) else [ln.get("line_id") for ln in lines if isinstance(ln, dict)]
    return next((i for i in ids if i and str(i).upper() != "SHIP"), None)


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--ticket", action="append", default=[])
    p.add_argument("--order", action="append", default=[])
    p.add_argument("--email", action="append", default=[], help="customer email or id for find_orders/returns")
    p.add_argument("--scan", type=int, default=0, help="also try TK-101.. and HO-101.. this many ids")
    p.add_argument("--writes", action="store_true", help="make changing calls on the first order, then reset")
    a = p.parse_args()

    out = ROOT / "data" / "views" / "practice" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out.mkdir(parents=True, exist_ok=True)
    w = WorldClient(os.environ["WORLD_MCP_URL"], os.environ["WORLD_TOKEN"], label="capture")
    c = Capture(w, out)
    try:
        print("reads")
        await c.raw("view", {})
        pages = await c.raw("policy_list", {})
        for pg in (pages or {}).get("pages", []) if isinstance(pages, dict) else []:
            await c.raw("policy_read", {"page_id": pg["id"]}, pg["id"])

        tickets = a.ticket + [f"TK-{100 + i}" for i in range(1, a.scan + 1)]
        orders = a.order + [f"HO-{100 + i}" for i in range(1, a.scan + 1)]
        emails = list(a.email)
        found_orders: dict[str, dict] = {}
        for t in tickets:
            v = await c.raw("helpdesk_get_ticket", {"ticket_id": t}, t)
            if isinstance(v, dict):
                tk = v.get("ticket") if isinstance(v.get("ticket"), dict) else v
                if tk.get("order_id") and tk["order_id"] not in orders:
                    orders.append(tk["order_id"])
                for k in ("email", "customer"):
                    if tk.get(k) and tk[k] not in emails:
                        emails.append(tk[k])
        for o in orders:
            v = await c.raw("payments_get_order", {"order_id": o}, o)
            if isinstance(v, dict):
                found_orders[o] = v
        for e in emails:
            await c.raw("payments_find_orders", {"query": e}, e)
            await c.raw("helpdesk_customer_returns", {"customer": e, "days": 90}, e)
        await c.raw("helpdesk_get_ticket", {"ticket_id": "TK-0-unknown"}, "unknown")
        await c.raw("payments_get_order", {"order_id": "HO-0-unknown"}, "unknown")

        if a.writes:
            oid = next(iter(found_orders), None)
            line = first_line(found_orders[oid]) if oid else None
            if not (oid and line):
                print("--writes: no readable order with an item line; pass --order with a practice order id")
            else:
                print(f"writes on practice order {oid}, line {line}")
                run = uuid.uuid4().hex[:8]
                key = f"capture-{run}-refund"
                base = {"order_id": oid, "line_id": line}
                await c.raw("payments_refund", {**base, "amount": 1, "reason": "capture test", "idempotency_key": key})
                await c.raw("payments_refund", {**base, "amount": 1, "reason": "capture test", "idempotency_key": key},
                            "same-key")
                await c.raw("payments_refund", {**base, "amount": 10**9, "reason": "capture test",
                                                "idempotency_key": f"capture-{run}-too-much"}, "too-much")
                cust = (found_orders[oid].get("order", found_orders[oid]) or {}).get("customer", "")
                await c.raw("payments_credit", {**base, "customer": cust, "amount": 1, "reason": "capture test",
                                                "idempotency_key": f"capture-{run}-credit"})
                await c.raw("payments_label", {**base, "free": True, "idempotency_key": f"capture-{run}-label"})
                await c.raw("payments_replacement", {**base, "idempotency_key": f"capture-{run}-replacement"})
                ap = await c.raw("teamchat_request_approval", {
                    "channel": "refund-approvals", "subject": "capture test", "amount": 1,
                    "reason": "capture test", "idempotency_key": f"capture-{run}-approval"})
                ap_id = ap.get("approval_id") or ap.get("id") if isinstance(ap, dict) else ap
                if ap_id:
                    await c.raw("teamchat_get_approval", {"approval_id": str(ap_id)})
                await c.raw("practice_reset", {"instance": "practice"})
    finally:
        await w.aclose()
    print(f"\n{c.n} answers saved in {out}")


if __name__ == "__main__":
    asyncio.run(main())
