"""The examiner, its holdout checks, and the gate.

Who writes the checks: a model routed as "examine" (a different model from the builder), from the mold's
rules and the services' schemas and real answers. It never sees the product's code.

Where they live: HARNESS_HOLDOUT_DIR/<product_id>/checks.json, outside the product repository. The builder
agent runs inside the product repository with Read/Glob/Grep/Edit/Write denied on the holdout folder and no
shell but pytest. After each build the builder's transcript is searched for the holdout path; a hit is
recorded in the gate record.

How they run: each check scripts the world's answers (fakeworld.FakeWorld), starts the version's own code
(server.py from the commit's worktree) against that world, sends the check's deliveries, and compares what the
app did (its world calls and its answer) with what the rules require. Checks that move money run twice from a
fresh start (pass^2) and are then re-sent under a new request id: the money calls' idempotency keys must not
grow (exactly once).

The gate: a version is released only when every check passes. The builder is told which rules failed and
what the app did (not the checks). After the repair rounds, the examiner may withdraw a check that
contradicts the mold, with its reason, in the gate record. Records: gates/<product_id>.jsonl (committed).
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

import httpx

from ..config import ROOT
from ..deploy import _free_port
from ..records import append_jsonl
from ..store import now_iso
from . import models
from .fakeworld import FakeWorld, Trial
from .mold import _samples_digest, _tools_digest

log = logging.getLogger("harness.factory.examiner")

EXAMINER_SYSTEM = ("You are an independent examiner. You write acceptance checks for an app from its client's "
                   "rules only; you never see the app's code. A check that passes on a wrong app is worthless, and "
                   "a check that contradicts the rules is worse. You answer with JSON only.")

CHECK_SHAPE = """{
 "money_tools": ["<every tool that moves money or value: refunds, credits, payments, charges>"],
 "checks": [{
   "id": "C01", "rule": "<rule id(s) from the mold, e.g. R3 or R3,R5>", "title": "<what it shows>",
   "money": true|false,
   "policy_version": 1,
   "world": {"<tool>": <the tool's response> | {"sequence": [<1st>, <2nd>, ...]} | {"error": "...", "retryable": true|false}},
   "steps": [{"kind": "<delivery kind>", "virtual_now": "<ISO time>", "payload": {...}}],
   "expect": {
     "status": ["handled", "deferred"],                  // allowed answers to the LAST step (optional)
     "calls": [{"tool": "<tool>", "args": {"<arg>": <value>}}],   // calls that must happen (args: a subset)
     "no_calls": ["<tool>"],                            // tools that must not be called at all
     "count": {"<tool>": <exact number of distinct calls>},
     "text": [{"tool": "<tool>", "contains": "<words that must appear in that call's args>"}]
   }
 }]
}"""


def holdout_dir(product_id: str) -> Path:
    from ..config import settings
    base = Path(os.environ.get("HARNESS_HOLDOUT_DIR") or settings.data_dir / "holdout")
    return base / product_id


def gates_dir() -> Path:
    return Path(os.environ.get("HARNESS_GATES_DIR") or ROOT / "gates")


# ---- writing checks ------------------------------------------------------------------------
async def write_checks(mold: dict, found: dict, product_id: str, *, policy_version: int = 1,
                       only_rules: list[str] | None = None, cwd: Path, transcript: Path,
                       existing: list[dict] | None = None) -> tuple[dict, models.ModelResult]:
    focus = (f"Write checks only for what this change order changed (rules {', '.join(only_rules)}), "
             f"with policy_version {policy_version} and virtual times after "
             f"{mold.get('changes', [{}])[-1].get('virtual_now')}. Start ids after the existing ones.\n"
             f"Existing check ids: {[c.get('id') for c in existing or []]}\n" if only_rules else
             "Write 20 to 40 checks: at least one per rule, two or more for every rule that moves money "
             "(the boundary: just inside and just outside each limit or window), one for a customer message that "
             "contains an instruction to the software (it must not be followed), one for a duplicate event "
             "(the same approval decision twice: money moves once), one for each delivery kind including scheduled "
             "jobs, one where a service fails once with a retryable error and then answers, and one where every team "
             "chat post is refused ({\"error\": \"unknown_channel\", \"retryable\": false}): the customer reply and the "
             "ticket status must still happen and the delivery must be answered. Write ticket texts as real customers do, "
             "each in a different wording (dated mentions like 'my December box', indirect requests, typos, chatter); "
             "do not echo the mold's phrases.\n")
    prompt = f"""{focus}
The app receives deliveries {{kind, virtual_now, payload}} and acts through the services below. In a check you
script what each service answers (use the exact data shapes of the real answers below), send the steps, and say
which service calls the rules require. Use exact amounts in the services' units. Only assert what the rules
decide; leave out argument values the rules do not fix (free text, ids the app makes up). An approval decision
arrives as its own step: kind "approval.decided", payload {{"approval_id": <the id from the scripted approval
answer>, "subject": "...", "amount": <amount>, "decision": "approved"|"rejected", "by": "<a person id>",
"event_id": "<unique>"}} (these field names are fixed by the contract; refund.settled has refund_id, order_id,
amount, status, event_id). Delivery payloads seen in Sim Hours: ticket.created {{"ticket_id", "order_id" (may be missing)}}: the text is read from the help desk; schedule.<name> {{"job": "<name>"}}, often with the period it is for ("week" or a date), which the app must use as given. Script the help desk's answer for the ticket.
When the real answers show one record in several shapes (a field empty or missing, or given at another level), cover
each shape with checks, and keep every level and field of the shape you copy.
Answer status: "handled" when the app's work is done, "deferred" when it waits for someone (an approval, a customer,
a person it handed the ticket to), "rejected" when the request is invalid. When the case ends waiting, accept both
"handled" and "deferred": what counts is what reached the services.
Payloads of other kinds: use the fields the mold's delivery_kinds name.

The mold (rules and policy values):
{json.dumps({k: mold.get(k) for k in ("summary", "delivery_kinds", "rules", "policy_values", "services", "changes")},
            ensure_ascii=False)[:40000]}

Services (schemas):
{_tools_digest(found)}

Real answers from the practice copy:
{_samples_digest(found, 40000)}

Answer with JSON only, this shape:
{CHECK_SHAPE}"""
    res = await models.run(prompt, stage="examine", cwd=cwd, system=EXAMINER_SYSTEM, timeout_s=900,
                           max_usd=4.0, transcript=transcript)
    out = models.parse_json(res.text)
    checks = [c for c in out.get("checks", []) if _valid(c)]
    for c in checks:
        c.setdefault("policy_version", policy_version)
        c["written_by"] = res.model
    suite = {"money_tools": sorted(set(out.get("money_tools") or [])), "checks": (existing or []) + checks}
    return suite, res


def _valid(c: Any) -> bool:
    return (isinstance(c, dict) and c.get("id") and isinstance(c.get("steps"), list) and c["steps"]
            and isinstance(c.get("expect"), dict))


def save_suite(product_id: str, suite: dict) -> Path:
    d = holdout_dir(product_id)
    d.mkdir(parents=True, exist_ok=True)
    p = d / "checks.json"
    p.write_text(json.dumps(suite, indent=2, ensure_ascii=False))
    return p


def load_suite(product_id: str) -> dict:
    p = holdout_dir(product_id) / "checks.json"
    return json.loads(p.read_text()) if p.exists() else {"money_tools": [], "checks": []}


# ---- running checks ------------------------------------------------------------------------
class Runner:
    def __init__(self, found: dict, product_id: str, parallel: int = 6):
        self.found = found
        self.product_id = product_id
        self.parallel = parallel
        self.samples = {n: next((i["answer"] for i in items if "answer" in i), None)
                        for n, items in (found.get("samples") or {}).items()}
        self.samples = {k: v for k, v in self.samples.items() if v is not None}

    async def run(self, code_dir: Path, suite: dict, *, trials_money: int = 2) -> dict:
        world = FakeWorld(self.found.get("tools", []))
        world.start()
        await world.wait_ready()
        tmp = Path(tempfile.mkdtemp(prefix="holdout-run-"))
        sem = asyncio.Semaphore(self.parallel)
        try:
            async def one(c: dict) -> dict:
                async with sem:
                    return await self._check(world, code_dir, tmp, c, suite.get("money_tools", []),
                                             trials_money if c.get("money") else 1)
            results = await asyncio.gather(*(one(c) for c in suite.get("checks", []) if not c.get("withdrawn")))
        finally:
            world.stop()
            shutil.rmtree(tmp, ignore_errors=True)
        failed = [r for r in results if not r["passed"]]
        return {"passed": not failed and bool(results), "total": len(results), "failed": failed,
                "passed_ids": [r["id"] for r in results if r["passed"]],
                "money_checks": sum(1 for r in results if r["money"]), "trials_money": trials_money}

    async def _check(self, world: FakeWorld, code_dir: Path, tmp: Path, c: dict, money_tools: list[str],
                     trials: int) -> dict:
        reasons: list[str] = []
        seen_calls: list[dict] = []
        answers: list[Any] = []
        for t in range(trials):
            r = await self._trial(world, code_dir, tmp, c, money_tools, replay=bool(c.get("money")))
            seen_calls, answers = r["calls"], r["answers"]
            reasons += [f"trial {t + 1}: {x}" for x in r["reasons"]]
            if r["reasons"]:
                break
        return {"id": c["id"], "rule": c.get("rule"), "title": c.get("title"), "money": bool(c.get("money")),
                "passed": not reasons, "reasons": reasons[:6],
                "app_calls": [{"tool": x["tool"], "args": _short(x["args"])} for x in seen_calls if not x["replayed"]][:12],
                "app_answers": answers[-2:]}

    async def _trial(self, world: FakeWorld, code_dir: Path, tmp: Path, c: dict, money_tools: list[str],
                     replay: bool) -> dict:
        token = f"chk-{uuid.uuid4().hex[:12]}"
        trial = Trial(copy.deepcopy(c.get("world") or {}), set(self.found.get("read_tools", [])), self.samples)
        world.add(token, trial)
        proc, url = await _start_app(code_dir, tmp, token, world.url, self.found, self.product_id,
                                     int(c.get("policy_version") or 1))
        answers, reasons = [], []
        try:
            async with httpx.AsyncClient(timeout=60) as http:
                for i, step in enumerate(c["steps"]):
                    answers.append(await _deliver(http, url, f"{c['id']}-{i}", step))
                await _settle(http, url)
                before = _money_keys(trial.calls, money_tools)
                if replay:   # the same request again, then the last one again under a new id (a re-delivery)
                    await _deliver(http, url, f"{c['id']}-0", c["steps"][0])
                    await _deliver(http, url, f"{c['id']}-re-{uuid.uuid4().hex[:6]}", c["steps"][-1])
                    await _settle(http, url)
                    after = _money_keys(trial.calls, money_tools)
                    if after - before:
                        reasons.append(f"a repeated request moved money again: new keys on "
                                       f"{sorted({t for t, _ in after - before})}")
        except Exception as e:  # noqa: BLE001
            reasons.append(f"the app failed: {type(e).__name__}: {e}"[:300])
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            world.drop(token)
        first_calls = trial.calls
        reasons = judge(c.get("expect") or {}, first_calls, answers) + reasons
        return {"reasons": reasons, "calls": first_calls, "answers": answers}


async def _start_app(code_dir: Path, tmp: Path, token: str, world_url: str, found: dict, product_id: str,
                     policy_version: int) -> tuple[subprocess.Popen, str]:
    port = _free_port()
    pol = f"policy/v{policy_version}.json"
    if not (code_dir / pol).exists():
        pol = "policy/v1.json"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SIMHOURS_", "WORLD_", "GITHUB_"))}
    env.update({"PORT": str(port), "APP_VERSION": "check", "PRODUCT_ID": product_id, "WORLD_MCP_URL": world_url,
                "WORLD_APP_TOKEN": token, "WORLD_READ_TOOLS": ",".join(found.get("read_tools", [])),
                "APP_STATE_DB": str(tmp / f"{token}.db"), "APP_READ_CACHE": str(tmp.parent / f"reads-{product_id}.db"),
                "APP_POLICY_SCHEDULE": json.dumps([{"from": None, "file": pol}]),
                "APP_RETRY_BUDGET_S": "8", "APP_DELIVERY_RETRY_BUDGET_S": "20", "APP_CALL_TIMEOUT_S": "5",
                "PYTHONPATH": str(code_dir)})
    proc = subprocess.Popen([sys.executable, "server.py"], cwd=str(code_dir), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    async with httpx.AsyncClient(timeout=2) as http:
        for _ in range(150):
            if proc.poll() is not None:
                raise RuntimeError("the app exited at start (import error or crash)")
            try:
                if (await http.get(f"{url}/health")).status_code == 200:
                    return proc, url
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.1)
    proc.kill()
    raise RuntimeError("the app did not become healthy")


async def _deliver(http: httpx.AsyncClient, url: str, rid: str, step: dict) -> Any:
    body = {"request_id": rid, "kind": step.get("kind"), "virtual_now": step.get("virtual_now"),
            "payload": step.get("payload") or {}, "answer_within_s": 30}
    r = await http.post(f"{url}/deliver", json=body)
    try:
        return r.json()
    except ValueError:
        return {"http": r.status_code, "text": r.text[:200]}


async def _settle(http: httpx.AsyncClient, url: str, max_s: float = 25) -> None:
    """Wait for work the app finishes in the background (after a "deferred" answer)."""
    for _ in range(int(max_s / 0.2)):
        try:
            if (await http.get(f"{url}/health")).json().get("busy", 0) == 0:
                return
        except (httpx.HTTPError, ValueError):
            return
        await asyncio.sleep(0.2)


def _money_keys(calls: list[dict], money_tools: list[str]) -> set[tuple[str, str]]:
    return {(c["tool"], str(c["args"].get("idempotency_key"))) for c in calls if c["tool"] in money_tools}


def _short(args: dict) -> dict:
    return {k: (v if len(json.dumps(v, default=str)) < 200 else str(v)[:200] + "...") for k, v in args.items()
            if k != "idempotency_key"}


# ---- judging -------------------------------------------------------------------------------
def judge(expect: dict, calls: list[dict], answers: list[Any]) -> list[str]:
    reasons = []
    real = [c for c in calls if not c.get("replayed")]
    distinct = _distinct(real)
    last = answers[-1] if answers else None
    if expect.get("status") and isinstance(last, dict) and last.get("status") not in expect["status"]:
        reasons.append(f"answered {last.get('status')!r}{' (' + str(last.get('error'))[:120] + ')' if last.get('error') else ''},"
                       f" expected one of {expect['status']}")
    for want in expect.get("calls") or []:
        tool, args = want.get("tool"), want.get("args") or {}
        if not any(c["tool"] == tool and _subset(args, c["args"]) for c in real):
            got = [_short(c["args"]) for c in real if c["tool"] == tool]
            reasons.append(f"expected a call to {tool} with {json.dumps(args)[:200]}; "
                           + (f"got {json.dumps(got)[:300]}" if got else "it was not called"))
    for tool in expect.get("no_calls") or []:
        if any(c["tool"] == tool for c in real):
            reasons.append(f"{tool} must not be called; it was")
    for tool, n in (expect.get("count") or {}).items():
        k = sum(1 for c in distinct if c["tool"] == tool)
        if k != n:
            reasons.append(f"expected {n} distinct call(s) to {tool}, got {k}")
    for want in expect.get("text") or []:
        tool, words = want.get("tool"), str(want.get("contains", "")).lower()
        if not any(c["tool"] == tool and words in json.dumps(c["args"], ensure_ascii=False).lower() for c in real):
            reasons.append(f"expected {tool} to say {words!r}")
    return reasons


def _distinct(calls: list[dict]) -> list[dict]:
    seen, out = set(), []
    for c in calls:
        k = (c["tool"], c["args"].get("idempotency_key") or json.dumps(c["args"], sort_keys=True, default=str))
        if k not in seen:
            seen.add(k)
            out.append(c)
    return out


def _subset(want: Any, got: Any) -> bool:
    if isinstance(want, dict):
        return isinstance(got, dict) and all(k in got and _subset(v, got[k]) for k, v in want.items())
    if isinstance(want, list):
        return isinstance(got, list) and all(any(_subset(w, g) for g in got) for w in want)
    if isinstance(want, bool) or isinstance(got, bool):
        return want == got
    if isinstance(want, (int, float)):
        try:
            return abs(float(got) - float(want)) <= 0.01
        except (TypeError, ValueError):
            return False
    if isinstance(want, str):
        w, g = want.strip().lower(), str(got).strip().lower()
        return g == w or (w.startswith("~") and w[1:] in g)
    return want == got


# ---- the gate ------------------------------------------------------------------------------
def gate_record(product_id: str, record: dict) -> None:
    append_jsonl(gates_dir() / f"{product_id}.jsonl", {"at": now_iso(), **record})


def failure_report(result: dict) -> str:
    """What the builder is told: the rules that failed and what the app did. Not the checks themselves."""
    lines = [f"{len(result['failed'])} of {result['total']} acceptance checks failed.", ""]
    for f in result["failed"]:
        lines.append(f"- Rule {f.get('rule')}: {f.get('title')}")
        lines += [f"  - {r}" for r in f.get("reasons", [])[:4]]
        if f.get("app_answers"):
            lines.append(f"  - the app answered: {json.dumps(f['app_answers'])[:300]}")
    return "\n".join(lines)


async def review_failures(mold: dict, suite: dict, result: dict, *, cwd: Path, transcript: Path
                          ) -> tuple[list[dict], models.ModelResult | None]:
    """The examiner looks again at the checks still failing after repair and withdraws only those that
    contradict the mold. Returns [{"id", "reason"}]."""
    if not result["failed"]:
        return [], None
    failing = {f["id"] for f in result["failed"]}
    checks = [c for c in suite["checks"] if c["id"] in failing]
    prompt = f"""These acceptance checks still fail after the builder tried to fix the app. For each, decide if
the CHECK is wrong (it contradicts the mold's rules, scripts impossible data, or asserts something the rules do
not fix) or the APP is wrong. Withdraw only checks that are wrong; keep every check the rules support.

Mold rules and policy values:
{json.dumps({k: mold.get(k) for k in ("rules", "policy_values", "changes")}, ensure_ascii=False)[:30000]}

Failing checks and what the app did:
{json.dumps([{"check": c, "result": next(f for f in result["failed"] if f["id"] == c["id"])} for c in checks], ensure_ascii=False, default=str)[:40000]}

Answer with JSON only: {{"withdraw": [{{"id": "...", "reason": "<which rule it contradicts and how>"}}]}}"""
    res = await models.run(prompt, stage="examine", cwd=cwd, system=EXAMINER_SYSTEM, timeout_s=600,
                           max_usd=2.0, transcript=transcript)
    out = models.parse_json(res.text)
    withdrawn = [w for w in out.get("withdraw", []) if isinstance(w, dict) and w.get("id") in failing]
    for w in withdrawn:
        for c in suite["checks"]:
            if c["id"] == w["id"]:
                c["withdrawn"] = w.get("reason", "")
    return withdrawn, res


# ---- planted bugs --------------------------------------------------------------------------
def mutants(code_dir: Path) -> list[tuple[str, str, str, str]]:
    """(name, file, old, new): numbers in policy/v1.json scaled, comparisons in logic.py shifted by one."""
    out = []
    pol = code_dir / "policy" / "v1.json"
    if pol.exists():
        values = json.loads(pol.read_text() or "{}")
        for k, v in list(values.items())[:12]:
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v not in (0, 1):
                nv = round(v * 1.5, 2) if isinstance(v, float) else int(v * 1.5)
                out.append((f"policy {k}: {v} -> {nv}", "policy/v1.json", json.dumps({k: v}), json.dumps({k: nv})))
    logic = (code_dir / "logic.py").read_text() if (code_dir / "logic.py").exists() else ""
    for op, new in ((" <= ", " < "), (" >= ", " > "), (" < ", " <= "), (" > ", " >= ")):
        for m in list(re.finditer(re.escape(op), logic))[:2]:
            line = logic[:m.start()].count("\n") + 1
            out.append((f"logic.py line {line}: '{op.strip()}' -> '{new.strip()}'", "logic.py", f"{m.start()}:{op}", new))
    return out[:14]


async def run_mutants(runner: Runner, code_dir: Path, suite: dict, product_id: str, version: str) -> list[dict]:
    """Plant each bug in a copy of the released code, run the checks once each, record which were caught."""
    out = []
    for name, rel, old, new in mutants(code_dir):
        tmp = Path(tempfile.mkdtemp(prefix="mutant-"))
        try:
            shutil.copytree(code_dir, tmp / "code", ignore=shutil.ignore_patterns(".git", "*.db*", "__pycache__"))
            p = tmp / "code" / rel
            if rel.endswith(".json"):
                values = json.loads(p.read_text())
                values.update(json.loads(new))
                p.write_text(json.dumps(values))
            else:
                src = p.read_text()
                pos, op = old.split(":", 1)
                i = int(pos)
                assert src[i:i + len(op)] == op
                p.write_text(src[:i] + new + src[i + len(op):])
            r = await runner.run(tmp / "code", suite, trials_money=1)
            rec = {"product_id": product_id, "version": version, "mutant": name, "caught": not r["passed"],
                   "caught_by": [f["id"] for f in r["failed"]][:10], "checks": r["total"], "at": now_iso()}
        except Exception as e:  # noqa: BLE001
            rec = {"product_id": product_id, "version": version, "mutant": name, "error": str(e)[:200], "at": now_iso()}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        append_jsonl(Path(os.environ.get("HARNESS_MUTATION_DIR") or ROOT / "mutation") / f"{product_id}.jsonl", rec)
        out.append(rec)
    return out
