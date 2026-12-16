"""Discovery: ask the client's people what the order does not say.

HALDEN TRAIL, HAND-WRITTEN: the questions below target the refund desk's DEFAULTs and the parts of
the brief that need a person's answer (time zone, approvals, hand-offs). Each goes to the person
who owns that topic, found in view's people list by name or role. Every exchange is logged to
conversations/<product_id>.jsonl by WorldClient.ask_person; answers are also kept in
data/discovery/<order_id>.json. Friday's harness must write these questions from the brief instead.

Budget: 60 questions per order. ask_person is never retried after it may have reached the world,
so a failure costs at most one question. A failed question is logged and skipped, never fatal.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .world import WorldClient, WorldError

log = logging.getLogger("harness.discovery")

MAX_QUESTIONS = 50   # of the 60 allowed per order; the rest is kept for the change order


@dataclass(frozen=True)
class Question:
    who: tuple[str, ...]    # words that identify the person: name or role
    text: str
    purpose: str            # which rule or DEFAULT the answer settles


R = ("rosa", "customer operations")
T = ("tomás", "tomas", "finance")
I = ("ivy", "support")      # noqa: E741
S = ("sam", "it")

HALDEN_QUESTIONS: tuple[Question, ...] = (
    # One topic per question, in the words a person would use: a scripted person discloses the facts a
    # question is about, so a question about three things may surface only one of them.
    # Rosa: what goes to her team, the policy, what must never happen
    Question(R, "Which return tickets must go to your team instead of being closed automatically?", "R11 hand-off"),
    Question(R, "How many returns in how many days should send a customer to your team?", "R11 many returns"),
    Question(R, "What should we do when a customer reports an injury or a safety problem?", "R11 safety"),
    Question(R, "What should we do when a customer threatens legal action?", "R11 legal"),
    Question(R, "A customer has several orders and gives no order number. Should we pick the latest order, or "
             "ask them which one?", "DEFAULT order choice"),
    Question(R, "We find the order but the customer does not say which item. Should we ask, or treat it as the "
             "whole order?", "DEFAULT which item"),
    Question(R, "When the returns policy changes during the shift, do tickets opened before the change keep the "
             "old rules?", "change cut-over"),
    Question(R, "What must never happen on the returns desk?", "never"),
    Question(R, "Are there customers or orders that need special handling, for example staff, wholesale or VIP "
             "orders?", "special customers"),
    Question(R, "What should we do when the same customer opens a second ticket about the same return?",
             "duplicate tickets"),
    # Tomás: approvals and money
    Question(T, "Is the refund approval limit checked on each refund, or on the whole return including "
             "shipping?", "R10 approval amount"),
    Question(T, "Does store credit above the approval limit also need your approval?", "R10 credit"),
    Question(T, "When you reject a refund approval, what should happen to the ticket?", "DEFAULT rejected approval"),
    Question(T, "When is the $8 return label fee charged, and when is it waived?", "R5 label fee"),
    Question(T, "When do we refund the original shipping charge?", "shipping refund"),
    Question(T, "Should refunds go back to the original payment method?", "refund method"),
    Question(T, "What should we do with an order that has an open payment dispute or chargeback?", "R11 dispute"),
    Question(T, "How do we refund items bought on sale, with a discount code or with a gift card?", "discounts"),
    Question(T, "What should we do when a refund fails or does not settle?", "failed refund"),
    # Ivy: each return rule and the replies
    Question(I, "For the 30-day refund window, is the delivery day day 0, and is day 30 still inside?",
             "R1 day count"),
    Question(I, "What can someone who received a gift get back?", "R8 gifts"),
    Question(I, "How do we refund a kit returned with a part missing?", "R7 missing parts"),
    Question(I, "Can a customer return only some parts of a kit, and what do they get back?", "R12 kit parts"),
    Question(I, "For a defective or damaged item, do we offer a replacement first?", "R3 defects"),
    Question(I, "What do we do when the replacement is out of stock?", "R3 out of stock"),
    Question(I, "Are final-sale items ever returnable, for example when they arrive damaged?", "R4 final sale"),
    Question(I, "What must every reply to a customer contain?", "replies"),
    Question(I, "What do we do when we sent the wrong item?", "wrong item"),
    Question(I, "Can a customer return an item that was used, worn or washed?", "used items"),
    Question(I, "How do we handle an exchange for a different size or colour?", "exchanges"),
    Question(I, "What do we do when an order arrived late or was lost in delivery?", "late or lost delivery"),
    # Sam: systems, statuses, quirks
    Question(S, "Which help desk status should a ticket get when we wait on the customer, hand it to a person, "
             "or resolve it?", "ticket statuses"),
    Question(S, "Which outages or slow responses should we expect from the help desk, payments and team chat?",
             "service outages"),
    Question(S, "Can the same ticket, approval or refund event reach us twice?", "duplicate events"),
    Question(S, "Which time zone do the help desk and payments use for ticket and delivery dates?", "R1 time zone"),
    Question(S, "Which fields in tickets and orders are often empty or wrong?", "data quirks"),
    Question(S, "Are there rate limits on the help desk, payments or team chat?", "rate limits"),
)


def _people(view: Any) -> list[dict]:
    if not isinstance(view, dict):
        return []
    people = view.get("people") or view.get("personas") or []
    return [p for p in people if isinstance(p, dict)]


def _person_id(p: dict) -> str | None:
    v = p.get("id") or p.get("persona_id")
    return str(v) if v else None


def find_person(people: list[dict], words: tuple[str, ...]) -> str | None:
    """The id of the first person whose id, name or role contains one of the words (whole words)."""
    for w in words:
        pattern = re.compile(rf"(?<![a-z]){re.escape(w)}(?![a-z])")
        for p in people:
            hay = " ".join(str(p.get(k, "")) for k in ("id", "persona_id", "display_name", "name", "role")).lower()
            if pattern.search(hay):
                pid = _person_id(p)
                if pid:
                    return pid
    return None


async def run_discovery(world: WorldClient, view: Any, *, order: dict, conversations_dir: Path,
                        data_dir: Path, questions: tuple[Question, ...] = HALDEN_QUESTIONS,
                        max_questions: int = MAX_QUESTIONS) -> dict:
    """Ask each question of its person. Returns {"asked", "answered", "skipped", "answers": [...]}."""
    people = _people(view)
    answers: list[dict] = []
    asked = skipped = 0
    # Their own suggested questions first: the scenario wrote them, so they lead to its facts.
    for q in (*_suggested(people), *questions, *_open_questions(people)):
        if asked >= max_questions:
            break
        pid = find_person(people, q.who)
        if not pid:
            skipped += 1
            log.info("no person for %s (%s)", q.who, q.purpose)
            continue
        asked += 1
        try:
            text = await world.ask_person(pid, q.text, conversations_dir=conversations_dir,
                                          product_id=order["product_id"], order_id=order["order_id"],
                                          run_id=order["run_id"], purpose=q.purpose)
            answers.append({"persona_id": pid, "purpose": q.purpose, "question": q.text, "answer": text})
        except WorldError as e:
            log.warning("ask_person %s failed: %s", pid, e)
            answers.append({"persona_id": pid, "purpose": q.purpose, "question": q.text, "error": str(e)})
    out = {"asked": asked, "answered": sum(1 for a in answers if "answer" in a), "skipped": skipped,
           "answers": answers}
    path = data_dir / "discovery" / f"{order['order_id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=2))
    return out


CATCH_ALL = ("Is there anything about how returns and refunds should be handled that we have not asked "
             "about, and that the software must get right?")


def _suggested(people: list[dict]) -> list[Question]:
    """Each person's own suggested questions from view."""
    out: list[Question] = []
    for p in people:
        pid = _person_id(p)
        if pid:
            out += [Question((pid,), str(t)[:500], "their suggested question") for t in p.get("suggested_questions") or []]
    return out


def _open_questions(people: list[dict]) -> list[Question]:
    """One open question to each person: the requirements nobody thought to write down."""
    return [Question((pid,), CATCH_ALL, "anything else") for pid in (_person_id(p) for p in people) if pid]


async def ask_about_change(world: WorldClient, view: Any, *, order: dict, conversations_dir: Path) -> str | None:
    """One question to the policy owner about a change order: what exactly changes, and from when."""
    pid = find_person(_people(view), ("rosa", "customer operations")) or next(
        (x for x in (_person_id(p) for p in _people(view)) if x), None)
    if not pid:
        return None
    q = ("We received this change order: " + (order.get("request_text") or "")[:300]
         + " Does it apply to tickets opened before it arrived, and does anything else change?")[:500]
    try:
        return await world.ask_person(pid, q, conversations_dir=conversations_dir, product_id=order["product_id"],
                                      order_id=order["order_id"], run_id=order["run_id"], purpose="change order")
    except WorldError as e:
        log.warning("change question failed: %s", e)
        return None
