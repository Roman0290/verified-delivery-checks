"""Customer replies: plain, short, name the clause, signed "Halden Trail Support" (Ivy)."""

from __future__ import annotations

from .engine import Decision, Kind, Remedy

SIGN = "\n\nHalden Trail Support"


def usd(cents: int) -> str:
    return f"${cents // 100:,}.{cents % 100:02d}"


def _clauses(rules) -> str:
    rs = list(rules)
    return rs[0] if len(rs) == 1 else ", ".join(rs[:-1]) + " and " + rs[-1]


def reply_for(d: Decision, *, after_approval: bool = False) -> str:
    c = f"(policy {_clauses(d.rules)})"
    if d.kind is Kind.ASK_IDENTIFICATION:
        return ("Thanks for getting in touch. To look into this return we need your order number, or the "
                f"email address used to place the order. {c}{SIGN}")
    if d.kind is Kind.HANDOFF:
        return ("Thanks for letting us know. A member of our team will look at this personally and get back "
                f"to you. {c}{SIGN}")
    remedies = {i.remedy for i in d.items}
    parts = []
    if d.refund_cents:
        parts.append(f"We have refunded {usd(d.refund_cents)} to your original payment method.")
    if d.credit_cents:
        parts.append(f"We have issued {usd(d.credit_cents)} in store credit.")
    if Remedy.REPLACEMENT in remedies:
        parts.append("We are sending you a replacement, with a free return label for the original.")
    if Remedy.EXCHANGE in remedies:
        parts.append("We have set up your exchange.")
    if Remedy.OFFER_CREDIT_OR_EXCHANGE in remedies:
        parts.append(f"This return is past the refund window, so we can offer {usd(d.offer_credit_cents)} in "
                     "store credit or an exchange instead. Reply to let us know which you prefer.")
    if d.label_fee_cents:
        parts.append(f"A {usd(d.label_fee_cents)} return label fee was deducted.")
    elif d.free_label and Remedy.REPLACEMENT not in remedies:
        parts.append("Your return label is free.")
    if d.shipping_refund_cents:
        parts.append(f"This includes your original shipping fee of {usd(d.shipping_refund_cents)}.")
    if Remedy.DECLINE in remedies:
        declined = [i.reason for i in d.items if i.remedy is Remedy.DECLINE]
        parts.append("We are sorry, but we cannot accept this return: " + " ".join(declined))
    if after_approval:
        parts.insert(0, "Your refund has been approved.")
    return " ".join(parts) + f" {c}{SIGN}"


def approval_rejected(cents: int) -> str:
    amount = f" of {usd(cents)}" if cents else ""
    return (f"We are sorry, but your refund{amount} was not approved, so no refund has been made. "
            f"If you have any questions, reply to this message and our team will help. (policy R10){SIGN}")


def approval_pending_note(d: Decision, ticket_id: str) -> str:
    return (f"Awaiting approval in #refund-approvals for {usd(d.approval_amount_cents)} "
            f"(R10, limit policy {d.policy_version}). Rules: {', '.join(d.rules)}. Ticket {ticket_id}.")


def internal_note(d: Decision) -> str:
    return f"Decision ({d.policy_version}): {d.kind.value}; rules {', '.join(d.rules)}. " + " ".join(d.reasons)
