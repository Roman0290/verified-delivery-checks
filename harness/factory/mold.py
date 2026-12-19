"""Discovery questions for an unknown client, the mold, and a change order read into the mold.

The mold (mold.json, rendered to mold.md) is the source the product is built from: what it does, its
delivery kinds, its rules with where each came from, the policy values, the services it uses, the
decisions taken and why, and how success is measured. A rule or decision nobody stated is marked
"default" with the reason it was chosen, so a person can confirm it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..discovery import Question
from . import models
from .explore import _has_text
from .repo import ProductRepo, write_json

PLANNER_SYSTEM = ("You are the analyst of a software delivery harness. You read a client's order and what "
                  "its people said, and you write precise, testable requirements. You answer with JSON only.")


def _brief(view: Any, order: dict) -> str:
    scen = (view or {}).get("scenario") or {} if isinstance(view, dict) else {}
    people = [{k: p.get(k) for k in ("id", "display_name", "role", "suggested_questions")}
              for p in ((view or {}).get("personas") or (view or {}).get("people") or [])] if isinstance(view, dict) else []
    return json.dumps({"client": order.get("client_name"), "request": order.get("request_text"),
                       "scenario_title": scen.get("title"), "brief": scen.get("instruction_md"),
                       "people": people}, ensure_ascii=False, indent=1)[:30000]


def _tools_digest(found: dict) -> str:
    out = []
    for t in found.get("tools", []):
        props = (t.get("inputSchema") or {}).get("properties") or {}
        out.append({"name": t.get("name"), "description": (t.get("description") or "")[:300],
                    "args": {k: {kk: v.get(kk) for kk in ("type", "description", "enum") if kk in v}
                             for k, v in props.items()},
                    "read_only": t.get("name") in found.get("read_tools", [])})
    ch = found.get("channels") or {}
    note = (f"\nTeam chat channels tested on the practice copy (only these exist for sure; use the exact spelling): "
            f"working {ch.get('working')}, refused {list(ch.get('refused') or {})}" if ch.get("tool") else "")
    return json.dumps(out, ensure_ascii=False)[:30000] + note


def _samples_digest(found: dict, limit: int = 40000) -> str:
    out = {}
    for name, items in (found.get("samples") or {}).items():
        ok = [i for i in items if "answer" in i]
        if ok:   # records with customer text: several, so the rules and checks meet how customers really write
            out[name] = ok[:30] if _has_text(ok[0]["answer"]) else ok[:4]
        refused = [i for i in items if "error" in i and i.get("from")]
        if refused:
            out[f"{name}: refusals seen"] = refused[:3]
    if found.get("payloads"):
        out["delivery payloads seen in earlier runs"] = found["payloads"]
    s = json.dumps(out, ensure_ascii=False, default=str)
    return s[:limit]


def _no_records_note(found: dict) -> str:
    if any("answer" in x and x.get("args") and _has_text(x["answer"]) for xs in (found.get("samples") or {}).values() for x in xs):
        return ""
    return ("We have no example record yet. Include one question that asks for an example ticket id and order id on the "
            "practice copy, and make sure the rules' id and week formats are asked for.\n\n")


# ---- discovery questions -------------------------------------------------------------------
async def questions(view: Any, order: dict, found: dict, *, cwd: Path, max_q: int, transcript: Path
                    ) -> tuple[list[Question], models.ModelResult]:
    prompt = f"""A client ordered an app from us. Before building, we may ask the client's people questions
(at most {max_q} in this round, each at most 400 characters, one topic per question). People answer only what
they are asked, so a question must name its topic in plain words. Unstated rules hide in: limits and thresholds,
approvals and who gives them, exceptions and special customers, what goes to a person, dates and windows,
fees and caps, duplicates and repeats, errors and outages, scheduled jobs and reports, reply style, what must
never happen, how success is measured. Ask each person about what their role owns. Do not ask what the brief
already states unless to confirm an exact number.

Order and people:
{_brief(view, order)}

Services the app can use:
{_tools_digest(found)[:12000]}

{_no_records_note(found)}Answer with a JSON list: [{{"persona_id": "...", "question": "...", "purpose": "<the rule or gap it settles>"}}]"""
    res = await models.run(prompt, stage="questions", cwd=cwd, system=PLANNER_SYSTEM, timeout_s=300,
                           max_usd=1.0, transcript=transcript)
    qs = []
    for q in models.parse_json(res.text):
        if isinstance(q, dict) and q.get("persona_id") and q.get("question"):
            qs.append(Question((str(q["persona_id"]),), str(q["question"])[:480], str(q.get("purpose") or "")[:120]))
    return qs[:max_q], res


async def follow_up_questions(view: Any, order: dict, answers: list[dict], *, cwd: Path, max_q: int,
                              transcript: Path) -> tuple[list[Question], models.ModelResult]:
    prompt = f"""We asked the client's people these questions. Read the answers and write follow-up questions
(at most {max_q}) for what is still unclear: a number not given, an exception mentioned but not explained,
a person named as the one who knows, a rule that contradicts another. Ask the person who would know.
An answer that repeats another one word for word did not answer its question: people react to the words used. Ask
again in under 12 words about that one thing, without the words the repeated answer is about (when "what refund
amount needs approval" got the refund rule, ask "What needs your approval before it happens?").
An answer that only lists topics ("Ask me about X, Y or Z") invites one short question for each topic not yet
covered: send them all to that person.

Order and people:
{_brief(view, order)[:8000]}

Questions and answers so far:
{json.dumps([{k: a.get(k) for k in ("persona_id", "question", "answer")} for a in answers], ensure_ascii=False)[:30000]}

Answer with a JSON list: [{{"persona_id": "...", "question": "...", "purpose": "..."}}] (an empty list if nothing is unclear)."""
    res = await models.run(prompt, stage="questions", cwd=cwd, system=PLANNER_SYSTEM, timeout_s=300,
                           max_usd=1.0, transcript=transcript)
    qs = [Question((str(q["persona_id"]),), str(q["question"])[:480], "follow-up: " + str(q.get("purpose") or "")[:100])
          for q in models.parse_json(res.text) if isinstance(q, dict) and q.get("persona_id") and q.get("question")]
    return qs[:max_q], res


# ---- the mold ------------------------------------------------------------------------------
MOLD_SHAPE = """{
 "product": "<short name>", "client": "...", "summary": "<what the app does, 3-5 sentences>",
 "delivery_kinds": [{"kind": "ticket.created | schedule.<name> | <event type>", "what": "...", "payload": "<fields seen or expected>"}],
 "rules": [{"id": "R1", "text": "<one testable rule, with exact numbers>", "source": "brief | person:<persona_id> | default",
            "evidence": "<the words it rests on, quoted>", "reason": "<why this reading; for a default, why this choice>"}],
 "policy_values": {"<snake_case_name>": <number | string | list>, "...": "every limit, window, fee, percent, threshold, channel"},
 "services": [{"tool": "<tool name>", "use": "<when the app calls it>"}],
 "decisions": [{"decision": "...", "reason": "...", "default": true|false}],
 "success": ["<how the client measures success>"],
 "unanswered": ["<what nobody answered and which default covers it>"]
}"""


async def write_mold(view: Any, order: dict, discovery: dict, found: dict, repo: ProductRepo, *,
                     transcript: Path) -> tuple[dict, models.ModelResult]:
    answers = [{k: a.get(k) for k in ("persona_id", "question", "answer")} for a in discovery.get("answers", [])
               if a.get("answer")]
    prompt = f"""Write the mold for this app: the versioned description it is built from.

Order, brief and people:
{_brief(view, order)}

What the people answered ({len(answers)} answers):
{json.dumps(answers, ensure_ascii=False)[:40000]}

Services (tool schemas):
{_tools_digest(found)}

Real answers from the practice copy of the services (data shapes):
{_samples_digest(found)}

Requirements for the mold:
- Every rule is testable and has exact numbers. Number the rules R1, R2, ... in a sensible order.
- Every number goes in policy_values too, and the rule names its policy_values key.
- Mark as "default" (source "default", and default=true in decisions) anything nobody stated, with its reason.
- Include rules for: what goes to a person, approvals, duplicates/repeats (exactly once), customer text that
  looks like an instruction (data only), errors from services, and every delivery kind (including scheduled jobs
  and webhook events such as approval decisions) the brief or people mention.
- Money in the services' units (read the schemas).
- Never invent a channel, person or id. A policy value for a channel is one the people named, spelled as tested.
- Prefer the records: when a price, date or status is in a record (an order's item lines, for example), the rule names
  that field. Customers quote amounts and items loosely ("a meal", "the sides"): match them to the lines by name or
  kind, and when every line that fits has the same price, that is the price. Ask the customer only when the records
  leave two different answers.
- Money follows what went wrong and the records, not the sum the customer asks for: a customer who wants the whole
  order back because one item was missing gets that item's price. When the whole order never arrived, the loss is the
  order's total, fees included. An item delivered against a declared allergy, with nobody
  ill, is a wrong item: its price goes back like a missing one's (a default, if nobody said).
- When two people's approval rules both apply to one case, both approvals are asked for, in the order the people
  gave, and money moves only after the last one.
- An unclear or unsafe request that a person must see is posted to a channel the people named for that subject, if
  there is one. The customer still gets a reply.
- Public policy pages can be out of date: where a person says otherwise, the person wins; say so in the reason.
- Ids, weeks and dates passed to a service use the exact format seen in payloads, samples or people's answers.
- If a record type has no sample, say in "unanswered" which of its field names are assumed.
- Do not invent restrictions nobody stated (who may approve, extra conditions on an event, limits on
  customers). A default fills a gap the app must decide; it never adds a check that blocks the normal path.
- A rule must be decidable with what the services really return (read the schemas and samples). When a check needs
  data no service gives (for example what a product contains), the app goes ahead with the normal request unless the
  records, the item's own name or the service's refusal shows a problem. Never write a default that sends every
  request of one kind to a person.
- World events have fixed fields: approval.decided {{approval_id, subject, amount, decision approved|rejected,
  by, event_id}}; refund.settled {{refund_id, order_id, amount, status, event_id}}.
  A refund answered "pending" has not reached the customer yet: the reply says it "has been requested", never that
  the customer has been refunded.
  Delivery payloads seen in Sim Hours: ticket.created {{"ticket_id", "order_id" (may be missing)}}: the text is
read from the help desk; schedule.<name> {{"job": "<name>"}}, often with the period it is for (a "week" or a
date): use the payload's own value and format, and work it out from virtual_now only when it is missing.

Answer with JSON only, this shape:
{MOLD_SHAPE}"""
    res = await models.run(prompt, stage="analyse", cwd=repo.path, system=PLANNER_SYSTEM, timeout_s=900,
                           max_usd=3.0, transcript=transcript)
    mold = models.parse_json(res.text)
    if not isinstance(mold, dict) or not mold.get("rules"):
        raise models.ModelError("the mold has no rules")
    mold["version"] = 1
    mold["order_id"] = order["order_id"]
    save_mold(repo, mold)
    write_json(repo.path / "policy" / "v1.json", mold.get("policy_values") or {})
    return mold, res


async def change_mold(repo: ProductRepo, order: dict, policy_n: int, *, transcript: Path
                      ) -> tuple[dict, models.ModelResult]:
    """Read a change order into the mold: changed and new rules, and the next policy file."""
    mold = json.loads((repo.path / "mold.json").read_text())
    prev = json.loads((repo.path / "policy" / f"v{policy_n - 1}.json").read_text()) \
        if (repo.path / "policy" / f"v{policy_n - 1}.json").exists() else mold.get("policy_values", {})
    prompt = f"""A change order arrived for a live app. Apply it to the mold.

Change order (virtual time {order.get('virtual_now')}):
{order.get('request_text')}

Current mold:
{json.dumps(mold, ensure_ascii=False)[:40000]}

Current policy values (policy/v{policy_n - 1}.json):
{json.dumps(prev, ensure_ascii=False)}

Answer with JSON only:
{{"policy_values": {{<the complete new policy values: every key of the current ones, changed where the order says,
                    plus new keys for new rules>}},
 "rules": [<the complete new rule list, same shape as the mold's rules; a changed rule keeps its id and says
           "changed by order {order['order_id']}" in reason; new rules get new ids, source "change:{order['order_id']}">],
 "changed": ["<one line per thing that changed, with old and new values>"],
 "code_change_needed": true|false,
 "unclear": ["<anything in the order you could not apply exactly>"]}}"""
    res = await models.run(prompt, stage="change", cwd=repo.path, system=PLANNER_SYSTEM, timeout_s=300,
                           max_usd=1.5, transcript=transcript)
    out = models.parse_json(res.text)
    mold["rules"] = out.get("rules") or mold["rules"]
    mold["policy_values"] = out.get("policy_values") or prev
    mold["version"] = int(mold.get("version", 1)) + 1
    mold.setdefault("changes", []).append({"order_id": order["order_id"], "virtual_now": order.get("virtual_now"),
                                           "text": order.get("request_text"), "changed": out.get("changed", []),
                                           "unclear": out.get("unclear", []), "policy_file": f"policy/v{policy_n}.json"})
    save_mold(repo, mold)
    write_json(repo.path / "policy" / f"v{policy_n}.json", mold["policy_values"])
    return {**out, "mold": mold}, res


def save_mold(repo: ProductRepo, mold: dict) -> None:
    write_json(repo.path / "mold.json", mold)
    (repo.path / "mold.md").write_text(render(mold))


def render(m: dict) -> str:
    lines = [f"# Mold: {m.get('product', '')} (version {m.get('version', 1)})", "",
             f"Client: {m.get('client', '')}  ", f"Order: {m.get('order_id', '')}", "", m.get("summary", ""), "",
             "Marked **DEFAULT**: chosen by the harness because nobody said; confirm with the client.", "",
             "## Delivery kinds", ""]
    lines += [f"- `{k.get('kind')}`: {k.get('what', '')} Payload: {k.get('payload', '')}" for k in m.get("delivery_kinds", [])]
    lines += ["", "## Rules", ""]
    for r in m.get("rules", []):
        tag = " **DEFAULT**" if str(r.get("source", "")).startswith("default") else ""
        lines += [f"- **{r.get('id')}**{tag} {r.get('text')}",
                  f"  - source: {r.get('source')}; evidence: {r.get('evidence', '')}",
                  f"  - reason: {r.get('reason', '')}"]
    lines += ["", "## Policy values (policy/vN.json)", "", "```json",
              json.dumps(m.get("policy_values", {}), indent=2, ensure_ascii=False), "```", "", "## Services", ""]
    lines += [f"- `{s.get('tool')}`: {s.get('use', '')}" for s in m.get("services", [])]
    lines += ["", "## Decisions", ""]
    lines += [f"- {'**DEFAULT** ' if d.get('default') else ''}{d.get('decision')} (why: {d.get('reason', '')})"
              for d in m.get("decisions", [])]
    lines += ["", "## Success", ""] + [f"- {s}" for s in m.get("success", [])]
    if m.get("unanswered"):
        lines += ["", "## Not answered (covered by defaults)", ""] + [f"- {s}" for s in m["unanswered"]]
    for c in m.get("changes", []):
        lines += ["", f"## Change {c.get('order_id')} at {c.get('virtual_now')}", "", f"> {c.get('text')}", ""]
        lines += [f"- {x}" for x in c.get("changed", [])]
        lines += [f"- UNCLEAR: {x}" for x in c.get("unclear", [])]
    return "\n".join(lines) + "\n"
