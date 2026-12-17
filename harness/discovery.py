"""Discovery: ask the client's people what the order does not say.

HALDEN TRAIL, HAND-WRITTEN: the questions below target the refund desk's DEFAULTs and the parts of
the brief that need a person's answer (time zone, approvals, hand-offs). Each goes to the person
who owns that topic, found in view's people list by name or role. Every exchange is logged to
conversations/<product_id>.jsonl by WorldClient.ask_person; answers are also kept in
data/discovery/<order_id>.json. Friday's harness must write these questions from the brief instead.

Budget: 60 questions per order (the brief: "60 per order"; a change order is its own order with its
own 60). ask_person is never retried after it may have reached the world, so a failure costs at most
one question. A failed question is logged and skipped, never fatal.

Follow-ups: a scripted person discloses the facts a question is about, and nothing else. An answer
that names another person ("Tomás decides that") or hedges ("it depends", "except", "unless") points
at a fact not yet disclosed, so it gets one follow-up: the same question to the person named, or a
question about the exceptions. FOLLOW_UP_ROOM questions are kept for them; any room left after the
follow-ups goes back to planned questions that did not fit.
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

MAX_QUESTIONS = 58   # of the 60 allowed per order: 2 spare, a failed call may still have counted
FOLLOW_UP_ROOM = 4   # of MAX_QUESTIONS, kept for follow-ups until the planned questions are asked
# Run 3: all 4 "exceptions" follow-ups got the same answer again (a scripted person repeats its fact),
# so only referrals to another person are followed up.
ASK_EXCEPTIONS = False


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
    # Run 3: the people answered rule by rule (R1-R3, R5, R7, R8, R10-R12) but no question reached
    # R4, R6 or R9, and 5 of 17 requirements stayed hidden. Asked first, by number and in words.
    # Dropped after run 3: 9 questions answered only from a person's card ("At 09:00: ..."), which never
    # holds a requirement (several orders, which item, change cut-over, special customers, second
    # ticket, wrong item, used items, time zone, data quirks).
    Question(I, "What does policy rule R4 say?", "R4 by number"),
    Question(I, "What does policy rule R6 say?", "R6 by number"),
    Question(I, "What does policy rule R9 say?", "R9 by number"),
    Question(T, "What does policy rule R6 say?", "R6 by number (finance)"),
    Question(R, "What does policy rule R9 say?", "R9 by number (operations)"),
    Question(I, "Can a final-sale item be returned when the customer just changed their mind?", "R4 final sale"),
    Question(T, "If part of an order was already refunded, how much can we still refund on it?", "R6 refund cap"),
    Question(I, "What should we do when a ticket has no order number and no email we can match?", "R9 identification"),
    Question(T, "How do we make sure the same refund never goes out twice?", "refunds twice"),
    Question(S, "What should we do when the same approval decision reaches us twice?", "duplicate decisions"),
    # One topic per question, in the words a person would use: a scripted person discloses the facts a
    # question is about, so a question about three things may surface only one of them.
    # Rosa: what goes to her team, the policy, what must never happen
    Question(R, "Which return tickets must go to your team instead of being closed automatically?", "R11 hand-off"),
    Question(R, "How many returns in how many days should send a customer to your team?", "R11 many returns"),
    Question(R, "What should we do when a customer reports an injury or a safety problem?", "R11 safety"),
    Question(R, "What should we do when a customer threatens legal action?", "R11 legal"),
    Question(R, "What must never happen on the returns desk?", "never"),
    Question(R, "Which tickets count as routine, the ones that should close without your team?", "routine tickets"),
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
    Question(T, "Who is allowed to approve a refund in team chat?", "R10 approvers"),
    Question(T, "What must an approval request in team chat say?", "R10 approval request"),
    Question(T, "What should happen when an approval request gets no answer?", "R10 no answer"),
    Question(T, "What should we do if the same approval is decided twice, or approved and then rejected?",
             "R10 duplicate decisions"),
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
    Question(I, "What must a reply to a customer never say?", "replies never"),
    Question(I, "How do we handle an exchange for a different size or colour?", "exchanges"),
    Question(I, "What do we do when an order arrived late or was lost in delivery?", "late or lost delivery"),
    # Sam: systems, statuses, quirks
    Question(S, "Which help desk status should a ticket get when we wait on the customer, hand it to a person, "
             "or resolve it?", "ticket statuses"),
    Question(S, "Which outages or slow responses should we expect from the help desk, payments and team chat?",
             "service outages"),
    Question(S, "Can the same ticket, approval or refund event reach us twice?", "duplicate events"),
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
                        max_questions: int = MAX_QUESTIONS, follow_up_room: int = FOLLOW_UP_ROOM,
                        their_own: bool = True) -> dict:
    """Ask each question of its person, then follow up on answers that point further.
    Returns {"asked", "answered", "skipped", "followed_up", "answers": [...]}."""
    people = _people(view)
    answers: list[dict] = []
    seen: set[tuple[str, str]] = set()
    asked = skipped = 0

    async def ask(pid: str, text: str, purpose: str) -> str | None:
        nonlocal asked
        asked += 1
        seen.add((pid, text))
        try:
            answer = await world.ask_person(pid, text, conversations_dir=conversations_dir,
                                            product_id=order["product_id"], order_id=order["order_id"],
                                            run_id=order["run_id"], purpose=purpose)
            answers.append({"persona_id": pid, "purpose": purpose, "question": text, "answer": answer})
            return answer if isinstance(answer, str) else str(answer)
        except WorldError as e:
            log.warning("ask_person %s failed: %s", pid, e)
            answers.append({"persona_id": pid, "purpose": purpose, "question": text, "error": str(e)})
            return None

    # Their own suggested questions first: the scenario wrote them, so they lead to its facts.
    planned: list[tuple[str, Question]] = []
    extra_first, extra_last = (_suggested(people), _open_questions(people)) if their_own else ([], [])
    for q in (*extra_first, *questions, *extra_last):
        pid = find_person(people, q.who)
        if not pid:
            skipped += 1
            log.info("no person for %s (%s)", q.who, q.purpose)
        elif (pid, q.text) not in {(p, x.text) for p, x in planned}:
            planned.append((pid, q))

    leads: list[tuple[str, str, str]] = []   # (pid, question, purpose), in the order found
    first_room = max(0, max_questions - follow_up_room)
    left = list(planned)
    while left and asked < first_room:
        pid, q = left.pop(0)
        answer = await ask(pid, q.text, q.purpose)
        if answer:
            leads += follow_ups(people, pid, q, answer)
    followed = 0
    for pid, text, purpose in leads:   # referrals before exceptions: follow_ups lists them that way
        if asked >= max_questions:
            break
        if (pid, text) in seen:
            continue
        await ask(pid, text, purpose)
        followed += 1
    while left and asked < max_questions:   # room the follow-ups did not use
        pid, q = left.pop(0)
        await ask(pid, q.text, q.purpose)
    if left:
        log.warning("discovery budget spent: %d planned questions not asked", len(left))
    out = {"asked": asked, "answered": sum(1 for a in answers if "answer" in a), "skipped": skipped,
           "followed_up": followed, "not_asked": len(left), "answers": answers}
    path = data_dir / "discovery" / f"{order['order_id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=2))
    return out


_HEDGE = re.compile(r"\b(it depends|depends on|except|exception|unless|usually|normally|sometimes|in most cases|"
                    r"not always|case by case|apart from|other than)\b", re.I)


def _first_names(people: list[dict]) -> dict[str, str]:
    """person id -> the words an answer would use for them: first name (with and without accents) and id."""
    import unicodedata
    out: dict[str, str] = {}
    for p in people:
        pid = _person_id(p)
        name = str(p.get("display_name") or p.get("name") or "").split("·")[0].strip().split(" ")[0]
        if pid:
            plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
            out[pid] = "|".join(re.escape(w.lower()) for w in {name, plain, pid} if w)
    return out


def follow_ups(people: list[dict], pid: str, q: Question, answer: str) -> list[tuple[str, str, str]]:
    """What an answer points at: the same question to each other person it names, then (if it hedges)
    a question to the same person about the exceptions."""
    out: list[tuple[str, str, str]] = []
    low = answer.lower()
    for other, words in _first_names(people).items():
        if other != pid and re.search(rf"(?<![a-z])({words})(?![a-z])", low):
            out.append((other, q.text, f"follow-up (named by {pid}): {q.purpose}"))
    if ASK_EXCEPTIONS and _HEDGE.search(answer):
        topic = q.text if len(q.text) <= 300 else q.text[:297] + "..."
        out.append((pid, f'You mentioned exceptions. For "{topic}", which exceptions or special cases must the '
                         f"software handle?", f"follow-up (exceptions): {q.purpose}"))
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
