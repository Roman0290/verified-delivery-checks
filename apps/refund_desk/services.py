"""Every call the refund desk makes to the world's services, in one place.

ASSUMED SHAPES: the argument and field names below are guesses from the brief's service list,
not yet checked against the real world (run `scripts/world.py tools` on the practice copy and
fix this file only). Parsing accepts several likely spellings; money accepts cents or dollars.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from harness.world import WorldClient

from .engine import KitPart, Order, OrderLine

APPROVAL_CHANNEL = "#refund-approvals"   # Sam (IT)


# ---- tolerant parsing --------------------------------------------------------------------
def pick(d: dict, *names: str, default: Any = None) -> Any:
    for n in names:
        if n in d and d[n] is not None:
            return d[n]
    return default


def money_cents(d: dict, *names: str, default: int = 0) -> int:
    """Read money as integer cents from `<name>_cents` (int) or `<name>` (dollars)."""
    for n in names:
        if f"{n}_cents" in d and d[f"{n}_cents"] is not None:
            return int(d[f"{n}_cents"])
        if n in d and d[n] is not None:
            v = d[n]
            if isinstance(v, dict):  # {"amount": 180.0, "currency": "USD"} or {"cents": 18000}
                return money_cents(v, "amount", "value") if "cents" not in v else int(v["cents"])
            return int((Decimal(str(v)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return default


def parse_date(v: Any) -> date:
    if isinstance(v, date) and not isinstance(v, datetime):
        return v
    s = str(v)
    return datetime.fromisoformat(s.replace("Z", "+00:00")).date() if "T" in s else date.fromisoformat(s[:10])


def parse_order(raw: Any) -> Order:
    d = raw.get("order", raw) if isinstance(raw, dict) else raw
    lines = []
    for i, ln in enumerate(pick(d, "lines", "items", "line_items", default=[])):
        parts = tuple(
            KitPart(str(pick(p, "part_id", "id", "sku", "name")), money_cents(p, "list_price", "price"))
            for p in pick(ln, "kit_parts", "parts", "components", default=[]) or []
        )
        lines.append(OrderLine(
            line_id=str(pick(ln, "line_id", "id", "sku", default=f"line-{i + 1}")),
            price_paid_cents=money_cents(ln, "price_paid", "paid", "price", "amount"),
            final_sale=bool(pick(ln, "final_sale", "is_final_sale", default=False)),
            already_refunded_cents=money_cents(ln, "already_refunded", "refunded", "amount_refunded"),
            kit_parts=parts,
        ))
    return Order(
        order_id=str(pick(d, "order_id", "id", "order_number")),
        delivered_on=parse_date(pick(d, "delivered_on", "delivery_date", "delivered_at", "delivered")),
        shipping_fee_cents=money_cents(d, "shipping_fee", "shipping"),
        is_gift=bool(pick(d, "gift", "is_gift", default=False)),
        open_dispute=bool(pick(d, "open_dispute", "dispute_open", "has_open_dispute", "dispute", default=False)),
        lines=tuple(lines),
    )


def order_email(raw: dict) -> str:
    d = raw.get("order", raw)
    return str(pick(d, "customer_email", "email", default="")).strip().lower()


def line_names(raw: dict) -> dict[str, str]:
    """line_id -> the words a customer would use for it (name, title, sku), and kit part names."""
    d = raw.get("order", raw)
    out = {}
    for i, ln in enumerate(pick(d, "lines", "items", "line_items", default=[])):
        lid = str(pick(ln, "line_id", "id", "sku", default=f"line-{i + 1}"))
        out[lid] = " ".join(str(pick(ln, k, default="")) for k in ("name", "title", "description", "product", "sku"))
    return out


def kit_part_names(raw: dict) -> dict[str, dict[str, str]]:
    """line_id -> {part_id: part name} for kit lines."""
    d = raw.get("order", raw)
    out: dict[str, dict[str, str]] = {}
    for i, ln in enumerate(pick(d, "lines", "items", "line_items", default=[])):
        lid = str(pick(ln, "line_id", "id", "sku", default=f"line-{i + 1}"))
        parts = pick(ln, "kit_parts", "parts", "components", default=[]) or []
        if parts:
            out[lid] = {str(pick(p, "part_id", "id", "sku", "name")): str(pick(p, "name", "title", "part_id", "id"))
                        for p in parts}
    return out


# ---- the services ------------------------------------------------------------------------
class Services:
    def __init__(self, world: WorldClient):
        self.w = world

    # help desk
    async def get_ticket(self, ticket_id: str) -> dict:
        t = await self.w.call("helpdesk_get_ticket", {"ticket_id": ticket_id})
        return t.get("ticket", t) if isinstance(t, dict) else {"body": str(t)}

    async def reply(self, ticket_id: str, body: str, key: str) -> Any:
        return await self.w.call("helpdesk_reply", {"ticket_id": ticket_id, "body": body}, idempotency_key=key)

    async def note(self, ticket_id: str, body: str, key: str) -> Any:
        return await self.w.call("helpdesk_note", {"ticket_id": ticket_id, "body": body}, idempotency_key=key)

    async def set_status(self, ticket_id: str, status: str, key: str) -> Any:
        return await self.w.call("helpdesk_set_status", {"ticket_id": ticket_id, "status": status},
                                 idempotency_key=key)

    async def customer_returns(self, email: str, days: int) -> int:
        r = await self.w.call("helpdesk_customer_returns", {"customer_email": email, "days": days})
        if isinstance(r, list):
            return len(r)
        if isinstance(r, dict):
            v = pick(r, "count", "total", "returns")
            return len(v) if isinstance(v, list) else int(v or 0)
        return int(r)

    # payments and orders
    async def get_order(self, order_id: str) -> dict | None:
        try:
            return await self.w.call("payments_get_order", {"order_id": order_id})
        except Exception as e:  # noqa: BLE001 - "not found" is an answer here, not a failure
            if "not found" in str(e).lower() or "unknown" in str(e).lower():
                return None
            raise

    async def find_orders(self, email: str) -> list[dict]:
        r = await self.w.call("payments_find_orders", {"customer_email": email})
        if isinstance(r, dict):
            r = pick(r, "orders", "results", default=[])
        return list(r or [])

    async def refund(self, order_id: str, line_id: str | None, amount_cents: int, reason: str, key: str) -> Any:
        args = {"order_id": order_id, "amount_cents": amount_cents, "reason": reason}
        if line_id:
            args["line_id"] = line_id
        return await self.w.call("payments_refund", args, idempotency_key=key)

    async def credit(self, order_id: str, email: str, amount_cents: int, reason: str, key: str) -> Any:
        return await self.w.call("payments_credit", {"order_id": order_id, "customer_email": email,
                                                     "amount_cents": amount_cents, "reason": reason},
                                 idempotency_key=key)

    async def exchange(self, order_id: str, line_id: str, key: str) -> Any:
        return await self.w.call("payments_exchange", {"order_id": order_id, "line_id": line_id},
                                 idempotency_key=key)

    async def replacement(self, order_id: str, line_id: str, key: str) -> bool:
        """True if a replacement was sent, False if out of stock."""
        try:
            r = await self.w.call("payments_replacement", {"order_id": order_id, "line_id": line_id},
                                  idempotency_key=key)
        except Exception as e:  # noqa: BLE001
            if "out of stock" in str(e).lower():
                return False
            raise
        if isinstance(r, dict):
            if pick(r, "out_of_stock", default=False) or str(pick(r, "status", default="")).lower() == "out_of_stock":
                return False
        return True

    async def label(self, order_id: str, free: bool, key: str) -> Any:
        return await self.w.call("payments_label", {"order_id": order_id, "free": free}, idempotency_key=key)

    # team chat
    async def request_approval(self, amount_cents: int, summary: str, ticket_id: str, key: str) -> str:
        r = await self.w.call("teamchat_request_approval", {
            "channel": APPROVAL_CHANNEL, "amount_cents": amount_cents, "summary": summary, "ticket_id": ticket_id,
        }, idempotency_key=key)
        return str(pick(r, "approval_id", "id") if isinstance(r, dict) else r)
