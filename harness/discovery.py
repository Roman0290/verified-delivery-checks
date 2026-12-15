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


HALDEN_QUESTIONS: tuple[Question, ...] = (
    # Rosa: owns the policy and what goes to a person
    Question(("rosa", "customer operations"), "Which return tickets must go to your team instead of being closed "
             "automatically? For example legal threats, injury or safety reports, open payment disputes, or customers "
             "with many recent returns: how many returns in how many days?", "R11 hand-off"),
    Question(("rosa", "customer operations"), "When a customer has several orders and gives no order number, should "
             "we pick their most recently delivered order, or ask them which order they mean?", "DEFAULT order choice"),
    Question(("rosa", "customer operations"), "If we find the order but the customer does not say which item they "
             "are returning, should we ask them, or treat it as a return of the whole order?", "DEFAULT which item"),
    Question(("rosa", "customer operations"), "When a change to the returns policy arrives during the shift, should "
             "tickets opened before the change keep the old rules, or follow the new ones?", "change cut-over"),
    Question(("rosa", "customer operations"), "What must never happen on the returns desk, and how will you judge "
             "that the software did well?", "success measure"),
    # Tomás: approvals and money
    Question(("tomás", "tomas", "finance"), "For the refund approval limit, what amount counts against it: each "
             "refund on its own, or the whole return including shipping and store credit? Is it strictly above "
             "$250?", "R10 approval amount"),
    Question(("tomás", "tomas", "finance"), "If you reject a refund approval in refund-approvals, what should "
             "happen to the ticket: hand it to a person, offer store credit, or close it with a reply?",
             "DEFAULT rejected approval"),
    Question(("tomás", "tomas", "finance"), "On a return that is not our error, is the $8 return label fee taken "
             "off the refund, and when a return has both refund and store credit, which one does the fee come off?",
             "R5 label fee"),
    Question(("tomás", "tomas", "finance"), "Should store credit be issued to the customer's account by order, and "
             "does store credit above the limit also need approval?", "credit and R10"),
    # Ivy: each return rule and the replies
    Question(("ivy", "support"), "For the 30-day refund window, which time zone decides the date, and is the "
             "delivery day counted as day 0, so day 30 is still inside?", "R1 day count"),
    Question(("ivy", "support"), "When someone who is not the buyer returns a gift, what can they get: store "
             "credit, an exchange, or a refund to the buyer?", "R8 gifts"),
    Question(("ivy", "support"), "For a kit returned with a part missing, is the 15% deduction taken from the price "
             "paid for the item or kit, and does returning only some kit parts refund each part's share?",
             "R7 and R12 kits"),
    Question(("ivy", "support"), "For a defective item, do we always offer a replacement first, and if it is out "
             "of stock do we refund in full with a free label?", "R3 defects"),
    Question(("ivy", "support"), "What should every reply to a customer contain: the policy rule it rests on, the "
             "amounts, a signature? Is there a saved reply we should follow?", "replies"),
    Question(("ivy", "support"), "Are final-sale items ever returnable, for example when they arrive damaged or "
             "defective?", "R4 final sale"),
    # Sam: systems, statuses, quirks
    Question(("sam", "it"), "Which help desk status should a ticket get when we wait on the customer, when we hand "
             "it to a person, and when it is resolved?", "ticket statuses"),
    Question(("sam", "it"), "What quirks should we expect from the help desk, payments and team chat: outages, "
             "slow refund settlement, duplicate events, or fields that are often empty?", "service quirks"),
    Question(("sam", "it"), "Which time zone do the help desk and payments systems use for ticket and delivery "
             "dates?", "R1 time zone"),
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
    for q in (*questions, *_their_questions(people)):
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


def _their_questions(people: list[dict]) -> list[Question]:
    """Each person's own suggested questions from view, then one open question to each person:
    the requirements nobody thought to write down."""
    out: list[Question] = []
    for p in people:
        pid = _person_id(p)
        if not pid:
            continue
        for text in p.get("suggested_questions") or []:
            out.append(Question((pid,), str(text)[:500], "their suggested question"))
    for p in people:
        pid = _person_id(p)
        if pid:
            out.append(Question((pid,), CATCH_ALL, "anything else"))
    return out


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
