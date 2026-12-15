"""Every call the refund desk makes to the world's services, in one place.

From the Factory contract (Halden Trail, world 2.0.0): tool names are exact; amounts are US cents;
helpdesk_get_ticket keeps the customer's message in the top-level `text`; channels are named
without "#"; helpdesk_customer_returns takes (customer, days).

STILL ASSUMED: exact argument names. Before each call the arguments are fitted to the tool's real
input schema from tools/list (see ARG_ALIASES), so a wrong guess is renamed, not sent. Check the
schemas with `scripts/world.py tools` on the practice copy and fix this file only.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from harness.world import WorldClient

from .engine import KitPart, Order, OrderLine

APPROVAL_CHANNEL = "refund-approvals"   # contract: channel names without "#"

log = logging.getLogger("refund_desk.services")

# Our argument name -> the names a world schema might use instead, in order of preference.
ARG_ALIASES: dict[str, tuple[str, ...]] = {
    "ticket_id": ("ticket_id", "ticket", "id"),
    "order_id": ("order_id", "order", "order_number"),
    "line_id": ("line_id", "line", "item_id", "line_item_id"),
    "customer_email": ("customer", "customer_email", "email", "customer_id"),
    "amount_cents": ("amount", "amount_cents", "cents"),
    "body": ("body", "text", "message", "reply", "note", "content"),
    "summary": ("summary", "subject", "text", "message", "description", "reason"),
    "reason": ("reason", "memo", "note"),
    "free": ("free", "free_label", "waive_fee", "prepaid"),
    "days": ("days", "lookback_days", "window_days"),
}


def fit_args(args: dict[str, Any], properties: set[str] | None) -> dict[str, Any]:
    """Rename our arguments to the names the tool's schema declares; drop ones it has no place for.
    With no schema known, send them unchanged."""
    if not properties:
        return args
    out: dict[str, Any] = {}
    for k, v in args.items():
        if k in properties:
            out.setdefault(k, v)
            continue
        target = next((a for a in ARG_ALIASES.get(k, ()) if a in properties and a not in out), None)
        if target:
            out[target] = v
        else:
            log.warning("dropping argument %s: not in schema %s", k, sorted(properties))
    return out


# ---- tolerant parsing --------------------------------------------------------------------
def pick(d: dict, *names: str, default: Any = None) -> Any:
    for n in names:
        if n in d and d[n] is not None:
            return d[n]
    return default


def money_cents(d: dict, *names: str, default: int = 0) -> int:
    """Read money as integer cents. The contract says Halden Trail amounts are US cents, so a
    number is cents. Only a string written as dollars ("$18.00", "18.00") is converted."""
    for n in names:
        for key in (f"{n}_cents", n):
            v = d.get(key)
            if v is None:
                continue
            if isinstance(v, dict):  # {"cents": 18000} or {"amount": 18000, "currency": "USD"}
                return int(v["cents"]) if "cents" in v else money_cents(v, "amount", "value")
            if isinstance(v, bool):
                continue
            if isinstance(v, (int, float)):
                return int(Decimal(str(v)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            text = str(v).strip().replace("$", "").replace(",", "")
            if "." in text:
                return int((Decimal(text) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            return int(text)
    return default


def parse_date(v: Any) -> date:
    if isinstance(v, date) and not isinstance(v, datetime):
        return v
    s = str(v)
    return datetime.fromisoformat(s.replace("Z", "+00:00")).date() if "T" in s else date.fromisoformat(s[:10])


SHIP_LINE = "SHIP"


def order_lines(raw: Any, *, with_shipping: bool = False) -> list[dict]:
    """The order's lines as a list. Halden gives {"L1": {...}, "SHIP": {...}} keyed by line_id."""
    d = raw.get("order", raw) if isinstance(raw, dict) else {}
    ls = pick(d, "lines", "items", "line_items", default=[]) or []
    if isinstance(ls, dict):
        ls = [{"line_id": k, **v} if isinstance(v, dict) else {"line_id": k} for k, v in ls.items()]
    ls = [ln for ln in ls if isinstance(ln, dict)]
    if not with_shipping:
        ls = [ln for ln in ls if not is_shipping_line(ln)]
    return ls


def is_shipping_line(ln: dict) -> bool:
    return str(pick(ln, "line_id", "id", default="")).upper() == SHIP_LINE or str(ln.get("sku", "")) == "shipping"


def parse_order(raw: Any) -> Order:
    d = raw.get("order", raw) if isinstance(raw, dict) else raw
    lines = []
    ship = next((ln for ln in order_lines(raw, with_shipping=True) if is_shipping_line(ln)), None)
    for i, ln in enumerate(order_lines(raw)):
        parts = tuple(
            KitPart(str(pick(p, "part_id", "id", "sku", "name")), money_cents(p, "list_price", "price"))
            for p in pick(ln, "kit_parts", "parts", "components", default=[]) or []
        )
        paid = money_cents(ln, "price_paid", "paid", "price", "amount")
        refunded = money_cents(ln, "already_refunded", "refunded", "amount_refunded", default=-1)
        if refunded < 0:   # only "remaining" given: what was paid minus what is left to refund
            remaining = money_cents(ln, "remaining", "refundable", default=-1)
            refunded = max(0, paid - remaining) if remaining >= 0 else 0
        lines.append(OrderLine(
            line_id=str(pick(ln, "line_id", "id", "sku", default=f"line-{i + 1}")),
            price_paid_cents=paid,
            final_sale=bool(pick(ln, "final_sale", "is_final_sale", default=False)),
            already_refunded_cents=refunded,
            kit_parts=parts,
        ))
    return Order(
        order_id=str(pick(d, "order_id", "id", "order_number")),
        delivered_on=parse_date(pick(d, "delivered_on", "delivery_date", "delivered_at", "delivered")),
        shipping_fee_cents=(money_cents(ship, "paid", "price") if ship else money_cents(d, "shipping_fee", "shipping")),
        is_gift=bool(pick(d, "gift", "is_gift", default=False)),
        open_dispute=bool(pick(d, "open_dispute", "dispute_open", "has_open_dispute", "dispute", default=False)),
        lines=tuple(lines),
    )


def order_email(raw: dict) -> str:
    d = raw.get("order", raw)
    return str(pick(d, "customer_email", "email", default="")).strip().lower()


def order_customer(raw: dict) -> str:
    """The customer id on the order (e.g. cust-101): who receives credit, whose returns count."""
    d = raw.get("order", raw)
    return str(pick(d, "customer", "customer_id", default="")).strip()


def line_sku(raw: dict, line_id: str) -> str:
    for ln in order_lines(raw, with_shipping=True):
        if str(pick(ln, "line_id", "id", default="")) == line_id:
            return str(pick(ln, "sku", default=line_id))
    return line_id


def line_names(raw: dict) -> dict[str, str]:
    """line_id -> the words a customer would use for it (name, title, sku), and kit part names."""
    out = {}
    for i, ln in enumerate(order_lines(raw)):
        lid = str(pick(ln, "line_id", "id", "sku", default=f"line-{i + 1}"))
        out[lid] = " ".join(str(pick(ln, k, default="")) for k in ("name", "title", "description", "product", "sku"))
    return out


def kit_part_names(raw: dict) -> dict[str, dict[str, str]]:
    """line_id -> {part_id: part name} for kit lines."""
    out: dict[str, dict[str, str]] = {}
    for i, ln in enumerate(order_lines(raw)):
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
        self._schemas: dict[str, set[str]] | None = None

    async def _properties(self, tool: str) -> set[str] | None:
        """The tool's input property names from tools/list, fetched once. None if unavailable."""
        if self._schemas is None:
            try:
                tools = await self.w.list_tools()
                self._schemas = {t["name"]: set((t.get("inputSchema") or {}).get("properties") or {})
                                 for t in tools}
            except Exception as e:  # noqa: BLE001 - fall back to our own names
                log.warning("tools/list failed, sending arguments unchanged: %s", e)
                return None
        props = self._schemas.get(tool)
        return (props - {"idempotency_key"}) if props else None

    async def _call(self, tool: str, args: dict[str, Any], key: str | None = None) -> Any:
        args = fit_args(args, await self._properties(tool))
        return await self.w.call(tool, args, idempotency_key=key)

    # help desk
    async def get_ticket(self, ticket_id: str) -> dict:
        t = await self._call("helpdesk_get_ticket", {"ticket_id": ticket_id})
        if not isinstance(t, dict):
            return {"text": str(t)}
        # Contract: {ticket_id, ticket, text, replies, merged_into}. The customer's message is in
        # the top-level text (routine tickets keep ticket.text empty).
        inner = t.get("ticket") if isinstance(t.get("ticket"), dict) else {}
        merged = {**t, **inner}
        merged["text"] = t.get("text") or inner.get("text") or ""
        merged.pop("ticket", None)
        return merged

    async def reply(self, ticket_id: str, body: str, key: str) -> Any:
        return await self._call("helpdesk_reply", {"ticket_id": ticket_id, "body": body}, key)

    async def note(self, ticket_id: str, body: str, key: str) -> Any:
        return await self._call("helpdesk_note", {"ticket_id": ticket_id, "body": body}, key)

    async def set_status(self, ticket_id: str, status: str, key: str) -> Any:
        return await self._call("helpdesk_set_status", {"ticket_id": ticket_id, "status": status}, key)

    async def customer_returns(self, customer: str, days: int) -> int:
        r = await self._call("helpdesk_customer_returns", {"customer": customer, "days": days})
        if isinstance(r, list):
            return len(r)
        if isinstance(r, dict):
            v = pick(r, "count", "total", "returns")
            return len(v) if isinstance(v, list) else int(v or 0)
        return int(r)

    # payments and orders
    async def get_order(self, order_id: str) -> dict | None:
        try:
            return await self._call("payments_get_order", {"order_id": order_id})
        except Exception as e:  # noqa: BLE001 - "not found" is an answer here, not a failure
            if "not found" in str(e).lower() or "unknown" in str(e).lower():
                return None
            raise

    async def find_orders(self, email: str) -> list[dict]:
        """Orders of a customer id or email. The tool gives ids; each is read with get_order."""
        r = await self._call("payments_find_orders", {"query": email})
        if isinstance(r, dict):
            r = pick(r, "orders", "order_ids", "ids", "results", default=[])
        out = []
        for o in list(r or []):
            if isinstance(o, dict) and pick(o, "lines", "items", "order", default=None) is not None:
                out.append(o)
                continue
            oid = pick(o, "order_id", "id", default=None) if isinstance(o, dict) else o
            if oid:
                full = await self.get_order(str(oid))
                if full:
                    out.append(full)
        return out

    async def refund(self, order_id: str, line_id: str | None, amount_cents: int, reason: str, key: str) -> Any:
        args = {"order_id": order_id, "line_id": line_id or SHIP_LINE, "amount": amount_cents, "reason": reason}
        return await self._call("payments_refund", args, key)

    async def credit(self, order_id: str, line_id: str, customer: str, amount_cents: int, reason: str,
                     key: str) -> Any:
        return await self._call("payments_credit", {"order_id": order_id, "line_id": line_id, "customer": customer,
                                                    "amount": amount_cents, "reason": reason}, key)

    async def exchange(self, order_id: str, line_id: str, sku: str, key: str) -> Any:
        return await self._call("payments_exchange", {"order_id": order_id, "line_id": line_id, "sku": sku}, key)

    async def replacement(self, order_id: str, line_id: str, key: str) -> bool:
        """True if a replacement was sent, False if out of stock."""
        try:
            r = await self._call("payments_replacement", {"order_id": order_id, "line_id": line_id}, key)
        except Exception as e:  # noqa: BLE001
            if "out of stock" in str(e).lower() or "out_of_stock" in str(e).lower():
                return False
            raise
        if isinstance(r, dict):
            if pick(r, "out_of_stock", default=False) or str(pick(r, "status", default="")).lower() == "out_of_stock":
                return False
        return True

    async def label(self, order_id: str, line_id: str, free: bool, key: str) -> Any:
        return await self._call("payments_label", {"order_id": order_id, "line_id": line_id, "free": free}, key)

    # team chat
    async def request_approval(self, amount_cents: int, summary: str, ticket_id: str, key: str) -> str:
        r = await self._call("teamchat_request_approval", {
            "channel": APPROVAL_CHANNEL, "subject": ticket_id, "amount": amount_cents, "reason": summary,
        }, key)
        return str(pick(r, "approval_id", "id") if isinstance(r, dict) else r)
