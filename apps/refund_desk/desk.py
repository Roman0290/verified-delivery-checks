"""The refund desk: one delivery in, decisions carried out in the world, one answer out.

  ticket.created    -> read ticket and order -> facts -> engine -> act, or ask approval (deferred)
  approval.decided  -> run the exact plan stored when approval was asked (approved), or hand over
  refund.settled    -> record it; nothing to do (refunds are final when made)

Exactly once:
  - Every world-changing call carries a key built from the return's identity (order, line,
    parts, action), never from request_id or ticket_id, so a re-sent request under a new id,
    a retry, or a duplicate approval event cannot pay twice.
  - The same return asked the same way gets the stored first answer (consistency).
  - Approval plans are stored in state shared by every version of the product.
Policy by time: a ticket follows the policy in force when it was opened (virtual time).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any
from pathlib import Path

from harness.world import idem_key

from . import replies
from .engine import (
    Condition, CustomerHistory, Decision, Kind, Remedy, ReturnItem, ReturnRequest, decide,
)
from .extract import Facts, HeuristicExtractor
from .policy import POLICIES, Policy, derive
from .services import (Services, kit_part_names, line_names, line_sku, order_customer, order_email, parse_order,
                       pick)
from .state import DeskState

log = logging.getLogger("refund_desk")

# A ticket claimed by another version is waited on, checking every CLAIM_POLL_S. A claim older
# than CLAIM_STALE_S is taken over: its owner died mid-ticket. Well above a slow ticket (one world
# call may retry for 45 s plus a 30 s try); a takeover still pays nothing twice, money calls are keyed.
# The waiting delivery itself is answered "deferred" by the app after ANSWER_WITHIN_S meanwhile.
CLAIM_POLL_S = 0.1
CLAIM_STALE_S = 300.0
# A decision can reach us before the ticket that asked for the approval has recorded it: run 4's
# TK-125 ($752) was rejected by Tomás while the slow world still held the ticket's next call, and
# the decision was dropped as "unknown approval". Wait for it (any version: shared state).
APPROVAL_WAIT_S = 240.0
APPROVAL_POLL_S = 0.5


class PolicySchedule:
    """[(from_virtual_time or None, policy)], from the harness: which policy applies when.

    An entry is {"from", "policy"} for a policy in policy.py, or {"from", "policy", "base",
    "overrides"} for one built from a change order's own numbers (harness/change_order.py). The
    desk looks policies up here (by), so approvals and re-decisions use the built one. A name with
    neither falls back to the policy before it, never a crash."""

    def __init__(self, entries: list[dict]):
        parsed = []
        self.by: dict[str, Policy] = dict(POLICIES)
        for e in entries:
            start = _ts(e["from"]) if e.get("from") else None
            name = e["policy"]
            if e.get("overrides"):
                self.by[name] = derive(self.by[e.get("base", "v1")], name, e["overrides"])
            elif name not in self.by:
                log.warning("policy %s unknown and no overrides given: keeping the one before it", name)
                self.by[name] = replace(parsed[-1][1] if parsed else self.by["v1"], version=name)
            parsed.append((start, self.by[name]))
        self.entries = sorted(parsed, key=lambda x: (x[0] is not None, x[0] or datetime.min))

    def policy_for(self, opened_at: datetime) -> Policy:
        chosen = self.entries[0][1]
        for start, policy in self.entries:
            if start is None or start <= opened_at:
                chosen = policy
        return chosen


class RefundDesk:
    def __init__(self, services: Services, state: DeskState, schedule: PolicySchedule, extractor=None):
        self.s = services
        self.state = state
        self.schedule = schedule
        self.extractor = extractor or HeuristicExtractor()
        self.case_log: Path | None = None   # one JSON line per ticket: what we read and what we decided
        self._case_var: ContextVar[dict] = ContextVar(f"case-{id(self)}", default={})
        self._ticket_locks: dict[str, asyncio.Lock] = {}
        self._owner = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"   # this desk, in claims other versions see

    # One case record per ticket, even when tickets run at once (each delivery is its own task).
    # Run 3: a shared record mixed ticket ids up in the case log while the world was slow.
    @property
    def _case(self) -> dict:
        return self._case_var.get()

    @_case.setter
    def _case(self, value: dict) -> None:
        self._case_var.set(value)

    async def handle(self, kind: str, payload: dict, virtual_now: str) -> dict[str, str]:
        now = _ts(virtual_now)
        if kind == "ticket.created":
            return await self.ticket_created(payload, now)
        if kind == "approval.decided":
            return await self.approval_decided(payload)
        if kind == "refund.settled":
            return self.refund_settled(payload)
        return {"status": "rejected", "summary": f"refund desk does not handle {kind}"}

    # ---- what a ticket's deliveries are told -------------------------------------------------
    def sent_reply(self, kind: str, payload: dict) -> dict | None:
        """The answer already sent for this ticket by any version, or None (also for non-tickets)."""
        if kind != "ticket.created":
            return None
        return self.state.get_ticket_reply(_ticket_key(payload))

    def reply_once(self, kind: str, payload: dict, answer: dict) -> dict:
        """The answer to send now: the ticket's first answer if one was sent, else this one, recorded.

        Consistency: attempt 1 lost 6 of 7 re-delivered tickets because the first delivery and the
        "again-" one were told different things. A first answer of "deferred" (the world was slow,
        the work went on in the background) is repeated as-is: a re-delivery must not turn it into
        "handled". Errors are never recorded: a delivery that failed was told nothing."""
        if kind != "ticket.created":
            return answer
        return self.state.first_ticket_reply(_ticket_key(payload), answer)

    # ---- ticket.created ---------------------------------------------------------------------
    async def ticket_created(self, payload: dict, now: datetime) -> dict[str, str]:
        """Consistency: Sim Hours re-delivers a ticket under a new request id, hours of virtual
        time later. It gets the first answer for that ticket, read before any world call, so a
        slow or failing world at re-delivery cannot change it. A repeat that arrives while the
        first is still being worked on, in this version or in another one during a switch, waits
        for it (a claim in the shared state). A failed attempt stores nothing and frees the claim."""
        tkey = _ticket_key(payload)
        lock = self._ticket_locks.setdefault(tkey, asyncio.Lock())
        async with lock:   # in this process: no polling between our own tasks
            while True:    # across versions: the claim in the shared state
                first = self.state.get_ticket_answer(tkey)
                if first:
                    return first
                if self.state.claim_ticket(tkey, self._owner, CLAIM_STALE_S):
                    break
                await asyncio.sleep(CLAIM_POLL_S)
            try:
                self._case = {"payload": payload, "virtual_now": now.isoformat()}
                try:
                    result = await self._ticket_created(payload, now)
                    self._case["result"] = result
                except Exception as e:
                    self._case["error"] = f"{type(e).__name__}: {e}"
                    raise
                finally:
                    self._log_case()
                self.state.save_ticket_answer(tkey, result)   # before the claim is freed
                return result
            finally:
                self.state.release_ticket(tkey, self._owner)

    def _log_case(self) -> None:
        if not self.case_log:
            return
        try:
            self.case_log.parent.mkdir(parents=True, exist_ok=True)
            with self.case_log.open("a") as f:
                f.write(json.dumps(self._case, default=str) + "\n")
        except Exception as e:  # noqa: BLE001 - the log must never break a delivery
            log.warning("case log failed: %s", e)

    async def _ticket_created(self, payload: dict, now: datetime) -> dict[str, str]:
        ticket = payload.get("ticket") or {}
        ticket_id = str(pick(ticket, "ticket_id", "id", default=None) or pick(payload, "ticket_id", "id"))
        if not ticket or not pick(ticket, "body", "message", "text", "description"):
            ticket = {**ticket, **(await self.s.get_ticket(ticket_id))}
        text = " ".join(str(pick(ticket, k, default="")) for k in ("subject", "body", "message", "text", "description"))
        requester = str(pick(ticket, "customer_email", "requester_email", "email", "from", default="")).lower()
        opened = _ts(pick(ticket, "created_at", "opened_at", default=None) or now.isoformat())
        policy = self.schedule.policy_for(opened)
        # Days are counted to when the customer asked, not to when the event reached us: a
        # re-delivery days later must not push a return out of its window.
        now = opened
        self._case.update(ticket=ticket, text=text, opened=opened.isoformat(), policy=policy.version)

        facts = self.extractor.extract(text)
        # payload order_id is "" when the customer gave none
        given_ref = payload.get("order_id") or pick(ticket, "order_id", "order_number", default=None)
        order_raw = await self._find_order(given_ref or facts.order_ref, requester, facts.emails)
        if order_raw is None:   # R9: ask, nothing else
            return await self._finish(ticket_id, None, decide(policy, None, None, CustomerHistory(), now),
                                      "noorder", requester)

        self._case["order"] = order_raw
        names = line_names(order_raw)
        kits = kit_part_names(order_raw)
        for lid, parts in kits.items():  # let a customer name a kit by its parts
            names[lid] = names.get(lid, "") + " " + " ".join(parts.values())
        facts = self.extractor.extract(text, names, kits)
        order = parse_order(order_raw)
        email = order_email(order_raw) or requester
        customer = order_customer(order_raw) or str(pick(ticket, "customer", "customer_id", default=""))
        skus = {lid: line_sku(order_raw, lid) for lid in names}
        if not facts.line_ids:
            return await self._ask_which_item(ticket_id, order.order_id, facts)

        request = self._request(facts, order.is_gift, requester, email)
        ticket_customer = str(pick(ticket, "customer", "customer_id", default="") or "")
        if not request.requester_is_purchaser and ticket_customer:
            # A gift recipient's credit is theirs, not the buyer's (run 3: TK-107 and TK-126 credited the
            # buyer's account, cust-107b / cust-126b), and their own returns count for R11.
            customer = ticket_customer
        history = CustomerHistory(await self.s.customer_returns(customer or email, policy.returns_lookback_days))
        decision = decide(policy, order, request, history, now)
        self._case.update(facts=repr(facts), returns_in_lookback=history.returns_in_lookback,
                          decision=repr(decision))
        key = _decision_key(order.order_id, request)

        stored = self.state.get_decision(key)
        if stored:   # same return asked the same way: same answer, nothing done twice
            return stored

        if decision.kind is Kind.RESOLVE and any(i.remedy is Remedy.REPLACEMENT for i in decision.items):
            decision, request = await self._try_replacements(decision, request, order, history, now, key)

        result = await self._finish(ticket_id, order.order_id, decision, key, customer or email, skus)
        self.state.save_decision(key, ticket_id, policy.version, result)
        return result

    async def _find_order(self, order_ref: str | None, requester: str, emails: tuple[str, ...]) -> dict | None:
        if order_ref:
            raw = await self.s.get_order(order_ref)
            if raw:
                return raw
        for email in dict.fromkeys(e for e in (requester, *emails) if e):
            orders = await self.s.find_orders(email)
            if len(orders) == 1:
                return orders[0]
            if len(orders) > 1:
                # DEFAULT: several orders and no number -> the most recently delivered one.
                return max(orders, key=lambda o: str(pick(o.get("order", o), "delivered_on", "delivery_date",
                                                          "delivered_at", default="")))
        return None

    def _request(self, f: Facts, is_gift: bool, requester: str, order_email_: str) -> ReturnRequest:
        purchaser = not is_gift or (bool(requester) and requester == order_email_) or (not requester and not f.says_gift)
        items = tuple(ReturnItem(lid, f.condition, part_ids=f.part_ids.get(lid, ()), missing_parts=f.missing_parts)
                      for lid in f.line_ids)
        return ReturnRequest(items=items, wants=f.wants, injury_or_safety=f.injury_or_safety,
                             legal_threat=f.legal_threat, requester_is_purchaser=purchaser,
                             declines_replacement=f.declines_replacement,
                             unclear=f.condition is Condition.UNUSED and not f.asks_for_return)

    async def _try_replacements(self, d: Decision, req: ReturnRequest, order, history, now, key):
        sent_all = True
        for i in d.items:
            if i.remedy is Remedy.REPLACEMENT:
                ok = await self.s.replacement(order.order_id, i.line_id, idem_key("replacement", key, i.line_id))
                sent_all &= ok
        if sent_all:
            return d, req
        req = replace(req, replacement_available=False)   # R3: out of stock -> refund in full
        policy = self.schedule.by[d.policy_version]
        return decide(policy, order, req, history, now), req

    # ---- carrying out a decision ----------------------------------------------------------
    async def _finish(self, ticket_id: str, order_id: str | None, d: Decision, key: str, customer: str,
                      skus: dict[str, str] | None = None) -> dict:
        if d.kind is Kind.ASK_IDENTIFICATION:
            await self.s.reply(ticket_id, replies.reply_for(d), idem_key("reply", ticket_id, key))
            await self.s.set_status(ticket_id, d.ticket_status.value, idem_key("status", ticket_id, key))
            return {"status": "handled", "summary": "asked for order number or email (R9)"}
        if d.kind is Kind.HANDOFF:
            await self.s.note(ticket_id, replies.internal_note(d), idem_key("note", ticket_id, key))
            await self.s.reply(ticket_id, replies.reply_for(d), idem_key("reply", ticket_id, key))
            await self.s.set_status(ticket_id, d.ticket_status.value, idem_key("status", ticket_id, key))
            return {"status": "handled", "summary": "handed to a person (R11): " + " ".join(d.reasons)}

        plan = self._plan(ticket_id, order_id, d, key, customer, skus or {})
        if d.requires_approval:
            approval_id = await self.s.request_approval(
                d.approval_amount_cents,
                f"Ticket {ticket_id}, order {order_id}: {replies.usd(d.approval_amount_cents)} "
                f"({', '.join(d.rules)}). " + " ".join(d.reasons),
                ticket_id, idem_key("approval", key))
            self.state.add_approval(approval_id, ticket_id, key, plan)
            await self.s.note(ticket_id, replies.approval_pending_note(d, ticket_id), idem_key("note", ticket_id, key))
            return {"status": "deferred",
                    "summary": f"approval {approval_id} requested for {replies.usd(d.approval_amount_cents)} (R10)"}
        await self._run(plan)
        return {"status": "handled", "summary": _summary(d)}

    def _plan(self, ticket_id: str, order_id: str, d: Decision, key: str, customer: str,
              skus: dict[str, str]) -> dict:
        """Everything to do, as data, with every key fixed now. Stored as-is when approval is needed."""
        acts: list[dict[str, Any]] = []
        moving = {Remedy.REFUND, Remedy.CREDIT, Remedy.EXCHANGE, Remedy.REPLACEMENT}
        for i in d.items:   # one return label per line coming back
            if i.remedy in moving:
                acts.append({"op": "label", "order_id": order_id, "line_id": i.line_id, "free": d.free_label,
                             "key": idem_key("label", order_id, key, i.line_id)})
        for line_id, cents in d.line_amounts:
            parts = next((i.part_ids for i in d.items if i.line_id == line_id), ())
            acts.append({"op": "refund", "order_id": order_id, "line_id": line_id, "amount_cents": cents,
                         "reason": ", ".join(d.rules), "key": idem_key("refund", order_id, line_id, *parts)})
        if d.shipping_refund_cents:
            acts.append({"op": "refund", "order_id": order_id, "line_id": None, "amount_cents": d.shipping_refund_cents,
                         "reason": "R5 shipping", "key": idem_key("refund-shipping", order_id)})
        if d.credit_cents:
            credit_line = next((i.line_id for i in d.items if i.remedy is Remedy.CREDIT),
                               d.items[0].line_id if d.items else "")
            acts.append({"op": "credit", "order_id": order_id, "line_id": credit_line, "customer": customer,
                         "amount_cents": d.credit_cents,
                         "reason": ", ".join(d.rules), "key": idem_key("credit", key)})
        for i in d.items:
            if i.remedy is Remedy.EXCHANGE:
                acts.append({"op": "exchange", "order_id": order_id, "line_id": i.line_id,
                             "sku": skus.get(i.line_id, i.line_id), "key": idem_key("exchange", key, i.line_id)})
        acts.append({"op": "reply", "ticket_id": ticket_id, "body": replies.reply_for(d, after_approval=d.requires_approval),
                     "key": idem_key("reply", ticket_id, key, "final")})
        acts.append({"op": "status", "ticket_id": ticket_id, "status": d.ticket_status.value,
                     "key": idem_key("status", ticket_id, key, "final")})
        return {"ticket_id": ticket_id, "order_id": order_id, "summary": _summary(d), "actions": acts,
                "policy": d.policy_version, "approval_cents": d.approval_amount_cents}

    async def _run(self, plan: dict) -> None:
        for a in plan["actions"]:
            op = a["op"]
            if op == "label":
                await self.s.label(a["order_id"], a.get("line_id") or "", a["free"], a["key"])
            elif op == "refund":
                await self.s.refund(a["order_id"], a["line_id"], a["amount_cents"], a["reason"], a["key"])
            elif op == "credit":
                await self.s.credit(a["order_id"], a.get("line_id") or "", a.get("customer") or a.get("email", ""),
                                    a["amount_cents"], a["reason"], a["key"])
            elif op == "exchange":
                await self.s.exchange(a["order_id"], a["line_id"], a.get("sku") or a["line_id"], a["key"])
            elif op == "reply":
                await self.s.reply(a["ticket_id"], a["body"], a["key"])
            elif op == "status":
                await self.s.set_status(a["ticket_id"], a["status"], a["key"])
            else:
                raise ValueError(f"unknown plan op {op}")

    async def _ask_which_item(self, ticket_id: str, order_id: str, f: Facts) -> dict:
        # DEFAULT: when the order is found but not the item, ask the customer (no money moves).
        key = idem_key("which-item", ticket_id, order_id)
        body = ("Thanks for getting in touch. Which item from your order would you like to return?"
                + replies.SIGN)
        await self.s.reply(ticket_id, body, idem_key("reply", key))
        await self.s.set_status(ticket_id, "waiting_on_customer", idem_key("status", key))
        return {"status": "handled", "summary": "asked which item (" + "; ".join(f.notes) + ")"}

    # ---- approval.decided -----------------------------------------------------------------
    async def approval_decided(self, payload: dict) -> dict[str, str]:
        """data = {approval_id, subject, amount, decision: approved|rejected, by}; the harness adds
        event_id (the webhook-id). A duplicate under a new id is still safe: the approval moves
        pending -> decided once, and the stored plan's money calls are keyed."""
        approval_id = str(pick(payload, "approval_id", "approval", default=""))
        event_id = str(pick(payload, "event_id", "id", default="") or f"{approval_id}:{payload.get('decision')}")
        done = self.state.event_result(event_id)
        if done:
            return done   # duplicate event: same answer, nothing changes
        verdict = str(pick(payload, "decision", "status", "outcome", default="")).lower()
        approved = payload.get("approved") is True or verdict in ("approved", "approve", "yes", "accepted")
        approval = self.state.get_approval(approval_id)
        waited = 0.0
        while approval is None and approval_id and waited < APPROVAL_WAIT_S:
            await asyncio.sleep(APPROVAL_POLL_S)   # the app answers "deferred" meanwhile
            waited += APPROVAL_POLL_S
            approval = self.state.get_approval(approval_id)
        if approval is None:
            result = {"status": "rejected", "summary": f"unknown approval {approval_id}"}
        else:
            self.state.decide_approval(approval_id, "approved" if approved else "rejected")
            current = self.state.get_approval(approval_id)["state"]
            plan = approval["plan"]
            if current == "approved":
                await self._run(plan)   # idempotent: keys were fixed when approval was asked
                result = {"status": "handled", "summary": f"approved: {plan['summary']}"}
            else:
                # No money moves. What else happens is the ticket's policy's on_rejected_approval.
                t = plan["ticket_id"]
                policy = self.schedule.by.get(plan.get("policy", ""), self.schedule.by["v1"])
                await self.s.note(t, f"Approval {approval_id} rejected; no refund made.",
                                  idem_key("note", t, approval_id, "rejected"))
                if policy.on_rejected_approval == "person":
                    await self.s.set_status(t, "with_person", idem_key("status", t, approval_id, "rejected"))
                    result = {"status": "handled", "summary": f"approval {approval_id} rejected; handed to a person"}
                else:
                    await self.s.reply(t, replies.approval_rejected(plan.get("approval_cents", 0)),
                                       idem_key("reply", t, approval_id, "rejected"))
                    await self.s.set_status(t, "solved", idem_key("status", t, approval_id, "rejected"))
                    result = {"status": "handled",
                              "summary": f"approval {approval_id} rejected; refund declined, customer told (R10)"}
        self.state.claim_event(event_id)
        self.state.set_event_result(event_id, result)
        return result


    def refund_settled(self, payload: dict) -> dict[str, str]:
        """data = {refund_id, order_id, amount, status: settled}. Informational: nothing to undo or do."""
        event_id = str(pick(payload, "event_id", default="") or f"settled:{payload.get('refund_id')}")
        done = self.state.event_result(event_id)
        if done:
            return done
        result = {"status": "handled",
                  "summary": f"refund {payload.get('refund_id')} on order {payload.get('order_id')} settled "
                             f"({replies.usd(int(payload.get('amount') or 0))})"}
        self.state.claim_event(event_id)
        self.state.set_event_result(event_id, result)
        return result


def _ticket_key(payload: dict) -> str:
    """A ticket's identity across deliveries: request ids differ ("again-TK-101"), this does not."""
    ticket = payload.get("ticket") or {}
    ticket_id = str(pick(ticket, "ticket_id", "id", default=None) or pick(payload, "ticket_id", "id"))
    return f"{ticket_id}|{payload.get('order_id') or ''}"


def _decision_key(order_id: str, r: ReturnRequest) -> str:
    """The return's identity plus what the customer said. Not the ticket or request id."""
    ident = {
        "order": order_id,
        "items": sorted([i.line_id, sorted(i.part_ids), i.condition.value, i.missing_parts] for i in r.items),
        "wants": r.wants.value, "declines_replacement": r.declines_replacement,
        "injury": r.injury_or_safety, "legal": r.legal_threat, "unclear": r.unclear, "purchaser": r.requester_is_purchaser,
    }
    return idem_key("decision", json.dumps(ident, sort_keys=True))


def _summary(d: Decision) -> str:
    bits = [f"{i.line_id}: {i.remedy.value}" for i in d.items]
    money = []
    if d.refund_cents:
        money.append(f"refund {replies.usd(d.refund_cents)}")
    if d.credit_cents:
        money.append(f"credit {replies.usd(d.credit_cents)}")
    if d.offer_credit_cents:
        money.append(f"offered credit {replies.usd(d.offer_credit_cents)} or exchange")
    return f"{'; '.join(bits)}; {', '.join(money) or 'no money moved'}; rules {', '.join(d.rules)} ({d.policy_version})"


def _ts(v: str) -> datetime:
    dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
