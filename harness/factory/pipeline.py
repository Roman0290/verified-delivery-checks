"""The factory's stage loop: from an order to a released, checked product, and a change while it is live.

New product:  discover (questions written by a model; Halden keeps its own) -> explore (practice copy, read
only) -> analyse (the mold) -> plan (issues) -> examine || implement -> evaluate (the gate; repair rounds)
-> deploy (worktree of the release commit) -> release (mark_build_complete). Planted bugs run afterwards.

Change:       analyse_change (mold + next policy file) -> [implement if the code must change] -> evaluate
(every existing check, each under its own policy version) -> deploy (blue-green) -> report_change_live;
the change's own new checks are written alongside and run as soon as they are ready (CHANGE_GATE=fast,
the default, so the change goes live early), or before the switch (CHANGE_GATE=full).

Each stage writes one ledger entry with its harness, model, tokens, cost, time, outcome and commit.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..config import ROOT
from ..discovery import HALDEN_QUESTIONS, MAX_QUESTIONS, Question, _people, run_discovery
from ..world import WorldClient
from . import builder, examiner, models
from .explore import asked_before, blind_tools, earlier_records, explore, ids_in_text, probe_channels, save_found, scaffold
from .mold import change_mold, follow_up_questions, questions, write_mold
from .repo import ProductRepo, write_json

if TYPE_CHECKING:
    from ..orders import OrderPipeline

log = logging.getLogger("harness.factory")

REPAIR_ROUNDS = int(os.environ.get("HARNESS_REPAIR_ROUNDS", "2"))
GATE_ON_FAIL = os.environ.get("HARNESS_GATE_ON_FAIL", "release")   # release (recorded) | stop
BUILD_ATTEMPTS = int(os.environ.get("HARNESS_BUILD_ATTEMPTS", "3"))
BUILD_RETRY_WAIT_S = float(os.environ.get("HARNESS_BUILD_RETRY_WAIT_S", "20"))
SHIFT_ROOM_S = float(os.environ.get("HARNESS_SHIFT_ROOM_S", "3300"))          # kept free before the tokens expire
APP_TOKEN_TIMEOUT_S = float(os.environ.get("HARNESS_APP_TOKEN_TIMEOUT_S", "25"))
APP_TOKEN_PAUSE_S = float(os.environ.get("HARNESS_APP_TOKEN_PAUSE_S", "20"))
CHANGE_GATE = os.environ.get("HARNESS_CHANGE_GATE", "fast")          # fast | full


class GateRefused(RuntimeError):
    """The gate said no (HARNESS_GATE_ON_FAIL=stop): building again would only hide it."""


def enabled() -> bool:
    return os.environ.get("HARNESS_BUILD", "agent") == "agent" and models.available()


def factory_dir(p: "OrderPipeline", product_id: str) -> Path:
    return p.settings.data_dir / "factory" / product_id


def is_factory_product(p: "OrderPipeline", product_id: str) -> bool:
    return (factory_dir(p, product_id) / "found.json").exists()


def _transcript(product_id: str) -> Path:
    return Path(os.environ.get("HARNESS_TRANSCRIPTS_DIR") or ROOT / "transcripts") / product_id / "model-calls.jsonl"


def _charge(rec: dict, res: models.ModelResult | None) -> None:
    if res is None:
        return
    rec["tokens_in"] += res.tokens_in
    rec["tokens_out"] += res.tokens_out
    rec["cost_usd"] = round(rec["cost_usd"] + res.cost_usd, 6)


# ---- new product ---------------------------------------------------------------------------
async def new_product(p: "OrderPipeline", order: dict, world: "WorldClient") -> None:
    """Build, then release. A build that breaks (a model call dies, the world hangs) starts again from the
    saved discovery instead of failing the order: the client's clock stands still until the release."""
    attempt = 0
    while True:
        attempt += 1
        try:
            built = _already_built(p, order) or await _build(p, order, world)
            break
        except (models.BudgetExceeded, GateRefused):
            raise
        except Exception as e:  # noqa: BLE001
            if attempt >= BUILD_ATTEMPTS:
                raise
            log.exception("build attempt %d of %s failed; starting again", attempt, order["order_id"])
            p.store.update_order(order["order_id"], note=f"build attempt {attempt} failed ({type(e).__name__}); again")
            await asyncio.sleep(BUILD_RETRY_WAIT_S)
    await _release_first(p, order, world, *built)


def _already_built(p: "OrderPipeline", order: dict) -> tuple | None:
    """The build that passed the gate before the harness was restarted, if there is one."""
    fdir = factory_dir(p, order["product_id"])
    if not (fdir / "built.json").exists():
        return None
    return (ProductRepo(order["product_id"], order["run_id"]), json.loads((fdir / "found.json").read_text()),
            json.loads((fdir / "built.json").read_text()))


async def _wait_for_app_token(p: "OrderPipeline", order: dict) -> None:
    """Release only when the world answers the product's own token: the shift starts at the release, and a product
    that cannot read a ticket loses all of it. (Larkspur run 3: the factory token worked, the app token hung.)
    Gives up early enough for the shift to fit before the tokens expire, and releases anyway."""
    w = json.loads(order.get("world_json") or "{}")
    if not w.get("app_token"):
        return
    left = 3600.0
    if w.get("expires_at"):
        left = (datetime.fromisoformat(w["expires_at"].replace("Z", "+00:00")) - datetime.now(timezone.utc)).total_seconds()
        left -= SHIFT_ROOM_S
    t0, tries, good = asyncio.get_running_loop().time(), 0, 0
    async with p.stage(order, "app_token", "deploying") as rec:
        while good < 2:   # two answers in a row, each on a new connection
            tries += 1
            client = WorldClient(w["mcp_url"], w["app_token"], label="app-check", timeout_s=APP_TOKEN_TIMEOUT_S, retry_budget_s=1,
                                 max_attempts=1)
            try:
                await client.list_tools()
                good += 1
                continue
            except Exception as e:  # noqa: BLE001
                good = 0
                waited = asyncio.get_running_loop().time() - t0
                log.warning("the app token does not answer (try %d, %.0f s): %s; holding the release", tries, waited, e)
                p.store.update_order(order["order_id"], note=f"release held: the world does not answer the app token ({waited:.0f} s)")
            finally:
                await client.aclose()
            if asyncio.get_running_loop().time() - t0 > left:
                rec["note"] = f"no answer to the app token in {tries} tries; releasing anyway, the tokens expire soon"
                return
            await asyncio.sleep(APP_TOKEN_PAUSE_S)
        rec["note"] = f"the world answers the app token (after {tries} tries, {asyncio.get_running_loop().time() - t0:.0f} s)"


def _add_records(found: dict, live: dict) -> None:
    """Records of earlier runs go before the practice copy's: they are what the product will meet."""
    for tool, items in live.items():
        found["samples"][tool] = items + [x for x in found["samples"].get(tool, []) if "answer" in x]


async def _discover(p: "OrderPipeline", order: dict, world: "WorldClient", fdir: Path, tr: Path) -> tuple:
    """The brief, the services and the people's answers. Kept on disk: the questions are asked once per order."""
    pid = order["product_id"]
    files = [fdir / f for f in ("view.json", "found.json", "discovery.json")]
    if (fdir / "discovery-done").exists():
        return tuple(json.loads(f.read_text()) for f in files)
    async with p.stage(order, "explore", "discovering") as rec:
        view = await world.view()
        if not _people(view):   # never build on guesses: fail while the clock is still frozen
            raise RuntimeError(f"the world's view lists no people to ask (keys: {sorted(view) if isinstance(view, dict) else type(view).__name__})")
        seeds = p.store.payloads_for_client(pid)
        found = await explore(world, seeds)
        found["payloads"] = p.store.payload_examples(pid)
        live = earlier_records(p.settings.data_dir / "apps", pid)
        _add_records(found, live)
        save_found(fdir / "found.json", found)
        save_found(fdir / "view.json", view)
        rec["note"] = (f"{len(found['tools'])} product tools, {len(found['read_tools'])} read-only, "
                       f"{sum(len(v) for v in found['samples'].values())} practice answers saved")

    halden = "halden" in json.dumps((view or {}).get("scenario", {})).lower()
    if halden:
        async with p.stage(order, "discover", "discovering") as rec:
            disc = await run_discovery(world, view, order=order, conversations_dir=p.settings.conversations_dir,
                                       data_dir=p.settings.data_dir, questions=HALDEN_QUESTIONS)
            rec["note"] = f"Halden questions (hand-written): asked {disc['asked']}, answered {disc['answered']}"
    else:
        first = MAX_QUESTIONS - 16
        async with p.stage(order, "plan_questions", "discovering", harness=models.HARNESS,
                           model=models.route("questions")) as rec:
            qs, res = await questions(view, order, found, cwd=fdir, max_q=first, transcript=tr)
            _charge(rec, res)
            known = [Question((q["persona_id"],), q["question"], "a question that got an answer in an earlier run")
                     for q in asked_before(p.settings.conversations_dir, pid)][:first // 2]
            rec["note"] = f"{len(qs)} questions written, {len(known)} kept from earlier runs"
            qs = [*known, *qs]
        async with p.stage(order, "discover", "discovering") as rec:
            disc = await run_discovery(world, view, order=order, conversations_dir=p.settings.conversations_dir,
                                       data_dir=p.settings.data_dir, questions=tuple(qs), max_questions=first,
                                       follow_up_room=4)
            rec["note"] = f"round 1: asked {disc['asked']}, answered {disc['answered']}"
        left = MAX_QUESTIONS - disc["asked"]
        if left > 0:
            async with p.stage(order, "follow_up", "discovering", harness=models.HARNESS,
                               model=models.route("questions")) as rec:
                fq, res = await follow_up_questions(view, order, disc["answers"], cwd=fdir, max_q=left, transcript=tr)
                _charge(rec, res)
                if fq:
                    more = await run_discovery(world, view, order=order,
                                               conversations_dir=p.settings.conversations_dir,
                                               data_dir=p.settings.data_dir / "round2", questions=tuple(fq),
                                               max_questions=left, follow_up_room=0, their_own=False)
                    # their own suggested questions and the open question were asked in round 1
                    disc["answers"] += more["answers"]
                    disc["asked"] += more["asked"]
                rec["note"] = f"round 2: {len(fq)} follow-ups written; {disc['asked']} asked in all"
    save_found(fdir / "discovery.json", disc)
    if not disc["answers"] or not any(a.get("answer") for a in disc["answers"]):
        raise RuntimeError("discovery got no answers: not building on guesses")

    async with p.stage(order, "probe_channels", "discovering") as rec:
        texts = [str(a.get("answer") or "") for a in disc["answers"]]
        named = ids_in_text(texts)
        if named and blind_tools(found):
            found = {**await explore(world, named + seeds), "payloads": found["payloads"]}
            _add_records(found, earlier_records(p.settings.data_dir / "apps", pid))
        texts.append(str(((view or {}).get("scenario") or {}).get("instruction_md") or ""))
        found["channels"] = await probe_channels(world, found, texts)
        save_found(fdir / "found.json", found)
        rec["note"] = f"working {found['channels']['working']}; refused {list(found['channels']['refused'])}"
    (fdir / "discovery-done").write_text(order["order_id"])
    return view, found, disc


async def _build(p: "OrderPipeline", order: dict, world: "WorldClient") -> tuple:
    pid, run_id = order["product_id"], order["run_id"]
    fdir = factory_dir(p, pid)
    tr = _transcript(pid)
    repo = ProductRepo(pid, run_id)
    holdout = examiner.holdout_dir(pid)

    view, found, disc = await _discover(p, order, world, fdir, tr)

    async with p.stage(order, "analyse", "building", harness=models.HARNESS, model=models.route("analyse")) as rec:
        repo.init()
        scaffold(repo, found)
        mold_issue = repo.open_issue("Mold v1: what to build",
                                     f"Order {order['order_id']} from {order.get('client_name')}.\n\n"
                                     f"> {order.get('request_text')}\n\n{disc['asked']} questions asked; answers in "
                                     f"the harness's conversations/{pid}.jsonl.")
        if (repo.path / "mold.json").exists():   # written before a restart or a broken attempt
            mold = json.loads((repo.path / "mold.json").read_text())
        else:
            mold, res = await write_mold(view, order, disc, found, repo, transcript=tr)
            _charge(rec, res)
        repo.close_issue(mold_issue, "mold.md and policy/v1.json written")
        rec["commit_sha"] = repo.commit("Mold v1 from the order and discovery", mold_issue, "analyse",
                                        f"{len(mold['rules'])} rules, "
                                        f"{sum(1 for r in mold['rules'] if str(r.get('source')).startswith('default'))} defaults")
        rec["note"] = f"{len(mold['rules'])} rules; repo {repo.path.name}"

    async with p.stage(order, "plan", "building") as rec:
        rules = "\n".join(f"- [ ] {r.get('id')}: {r.get('text')}" for r in mold["rules"])
        kinds = "\n".join(f"- [ ] `{k.get('kind')}`" for k in mold.get("delivery_kinds", []))
        build_issue = repo.open_issue("Build v1 from the mold",
                                      f"Implement logic.py so every rule and delivery kind in mold.md holds.\n\n"
                                      f"Rules:\n{rules}\n\nDelivery kinds:\n{kinds}")
        rec["commit_sha"] = repo.commit("Plan v1", build_issue, "plan")
        rec["note"] = f"issue #{build_issue.number}: {len(mold['rules'])} rules, {len(mold.get('delivery_kinds', []))} kinds"

    async def examine() -> dict:
        async with p.stage(order, "examine", "building", harness=models.HARNESS, model=models.route("examine")) as rec:
            if (saved := examiner.load_suite(pid))["checks"]:
                rec["note"] = f"{len(saved['checks'])} holdout checks, written before the restart"
                return saved
            suite, res = await examiner.write_checks(mold, found, pid, cwd=fdir, transcript=tr)
            _charge(rec, res)
            examiner.save_suite(pid, suite)
            rec["note"] = (f"{len(suite['checks'])} holdout checks "
                           f"({sum(1 for c in suite['checks'] if c.get('money'))} move money), kept in {holdout}")
            return suite

    async def implement() -> tuple[str, dict]:
        async with p.stage(order, "implement", "building", harness=models.HARNESS,
                           model=models.route("implement")) as rec:
            res = await builder.build(repo, build_issue, "Build the first version of the product from mold.md.",
                                      stage="implement", holdout=holdout, transcript=tr)
            _charge(rec, res)
            audit = builder.audit_transcript(res, holdout)
            sha = repo.commit("Implement v1 from the mold", build_issue, "implement", res.text[:1500])
            rec["commit_sha"] = sha or repo.head()
            rec["note"] = f"builder: {res.text[:200]} | audit: {json.dumps(audit)}"
            return rec["commit_sha"], audit

    suite, (commit, audit) = await asyncio.gather(examine(), implement())
    commit, gate = await _gate_with_repair(p, order, repo, mold, found, suite, holdout, tr, audit,
                                           version_hint="1.0.0")
    repo.close_issue(build_issue, f"Released from {commit[:12]}; gate: {gate['decision']}")
    repo.commit("Close build issue", build_issue, "release")
    write_json(fdir / "built.json", {"decision": gate["decision"], "commit": repo.head()})
    return repo, found, gate


async def _release_first(p: "OrderPipeline", order: dict, world: "WorldClient", repo: ProductRepo, found: dict,
                         gate: dict) -> None:
    pid = order["product_id"]
    commit = repo.head()
    await _wait_for_app_token(p, order)

    async with p.stage(order, "deploy", "deploying") as rec:
        version = p.store.next_version(pid)
        wt = repo.worktree(version, commit)
        rv = await p.deployer.start(pid, version, "", env=_app_env(p, order, found, wt), cwd=wt)
        p.store.upsert_version(pid, version, url=rv.url, pid=rv.process.pid, state="healthy")
        p.traffic.switch_live(pid, version)
        rec["commit_sha"] = commit
        rec["note"] = f"{version} healthy at {rv.url} and live, from {commit[:12]}"

    async with p.stage(order, "release", "deploying") as rec:
        repo.tag(version)
        pushed = await asyncio.to_thread(repo.push)
        release = p.with_webhook_url(_release(repo, pid, version, commit, f"built by the harness; gate {gate['decision']}"), pid)
        await world.mark_build_complete(order["order_id"], release)
        rec["commit_sha"] = commit
        rec["note"] = f"mark_build_complete {version}; pushed to {pushed or 'no remote'}"
    p.store.update_order(order["order_id"], state="live", stage="released",
                         note=f"{version} live; build marked complete", release=release)
    _background(_mutation(p, order, repo, version, commit, found))


# ---- change --------------------------------------------------------------------------------
async def change(p: "OrderPipeline", order: dict, world: "WorldClient | None") -> None:
    pid, run_id = order["product_id"], order["run_id"]
    fdir = factory_dir(p, pid)
    tr = _transcript(pid)
    repo = ProductRepo(pid, run_id)
    holdout = examiner.holdout_dir(pid)
    found = json.loads((fdir / "found.json").read_text())
    n = len(p.store.orders_for_product(pid))   # this change's policy number: v2 for the first change

    async with p.stage(order, "analyse_change", "building", harness=models.HARNESS, model=models.route("change")) as rec:
        issue = repo.open_issue(f"Change order {order['order_id']}", f"> {order.get('request_text')}\n\n"
                                f"Virtual time: {order.get('virtual_now')}. Applies to cases opened from then on.")
        out, res = await change_mold(repo, order, n, transcript=tr)
        _charge(rec, res)
        mold = out["mold"]
        rec["commit_sha"] = repo.commit(f"Mold v{mold['version']} and policy v{n} for the change", issue,
                                        "analyse_change", "\n".join(out.get("changed", [])))
        rec["note"] = "; ".join(out.get("changed", []))[:400] + (
            f" | UNCLEAR: {out.get('unclear')}" if out.get("unclear") else "")

    changed_rules = sorted({str(r.get("id")) for r in mold["rules"]
                            if order["order_id"] in json.dumps(r) or "change" in str(r.get("source", ""))})
    suite = examiner.load_suite(pid)
    # Checks the live version already fails were reported at its release. They say nothing about this change, and
    # repairing them now would keep the client waiting (8 minutes in the shift rehearsal).
    known_file = fdir / "known-failures.json"
    known = set(json.loads(known_file.read_text())) if known_file.exists() else set()

    def for_gate(full: dict) -> dict:
        return {**full, "checks": [c for c in full["checks"] if c["id"] not in known], "set_aside": sorted(known)}

    async def examine_change() -> dict:
        async with p.stage(order, "examine_change", "building", harness=models.HARNESS,
                           model=models.route("examine")) as rec:
            s, r = await examiner.write_checks(mold, found, pid, policy_version=n, only_rules=changed_rules or ["all changed"],
                                               cwd=fdir, transcript=tr, existing=suite["checks"])
            s["money_tools"] = sorted(set(s["money_tools"]) | set(suite.get("money_tools", [])))
            _charge(rec, r)
            examiner.save_suite(pid, s)
            rec["note"] = f"{len(s['checks']) - len(suite['checks'])} checks for the change"
            return s

    audit: dict = {"audited": False, "note": "no builder run: policy change only"}
    exam_task = asyncio.create_task(examine_change())
    if out.get("code_change_needed"):
        async with p.stage(order, "implement_change", "building", harness=models.HARNESS,
                           model=models.route("implement")) as rec:
            res = await builder.build(repo, issue, f"A change order arrived. mold.md (section 'Change') and "
                                      f"policy/v{n}.json say what changed. Make logic.py follow it, reading every "
                                      f"number from the policy. Keep the change small; cases opened before the change "
                                      f"keep the old policy (ctx.policy_at).", stage="implement", holdout=holdout,
                                      transcript=tr, timeout_s=900, max_usd=4.0)
            _charge(rec, res)
            audit = builder.audit_transcript(res, holdout)
            rec["commit_sha"] = repo.commit("Implement the change", issue, "implement_change", res.text[:1500]) or repo.head()
            rec["note"] = f"builder: {res.text[:200]}"
    if CHANGE_GATE == "full":
        suite = await exam_task
    commit, gate = await _gate_with_repair(p, order, repo, mold, found, for_gate(suite), holdout, tr, audit,
                                           version_hint="change", repair_rounds=1 if CHANGE_GATE == "fast" else REPAIR_ROUNDS)
    repo.close_issue(issue, f"Released from {commit[:12]}; gate: {gate['decision']}")
    repo.commit("Close change issue", issue, "release")
    commit = repo.head()

    async with p.stage(order, "deploy", "deploying") as rec:
        version = p.store.next_version(pid)
        wt = repo.worktree(version, commit)
        rv = await p.deployer.start(pid, version, "", env=_app_env(p, order, found, wt), cwd=wt)
        p.store.upsert_version(pid, version, url=rv.url, pid=rv.process.pid, state="healthy")
        old = p.traffic.switch_live(pid, version)
        rec["commit_sha"] = commit
        rec["note"] = f"switched {old} -> {version} ({commit[:12]})"
    if old and old != version:
        asyncio.create_task(p.traffic.drain_and_stop(pid, old))
    release = _release(repo, pid, version, commit, f"change {order['order_id']}; gate {gate['decision']}")
    async with p.stage(order, "report_live", "deploying") as rec:
        repo.tag(version)
        # The release commit must be in the product repo (RELEASES.md names it): pushed before the order counts
        # as done, and also when the report fails (run 5: the world was down and the commit stayed here).
        try:
            if world is not None:
                await world.report_change_live(order["order_id"], version, commit)
        finally:
            pushed = await asyncio.to_thread(repo.push)
        rec["commit_sha"] = commit
        rec["note"] = f"report_change_live {version}; pushed to {pushed or 'no remote'}"
    p.store.update_order(order["order_id"], state="live", stage="released", note=f"{version} live; change reported",
                         release=release)
    if CHANGE_GATE == "fast":
        _background(_late_change_checks(p, order, repo, mold, found, exam_task, version, commit))


async def _late_change_checks(p, order, repo, mold, found, exam_task, version, commit) -> None:
    """CHANGE_GATE=fast: the change's own checks, run on the released version as soon as they exist."""
    pid = order["product_id"]
    try:
        suite = await exam_task
        new = {"money_tools": suite["money_tools"],
               "checks": [c for c in suite["checks"] if int(c.get("policy_version") or 1) == len(p.store.orders_for_product(pid))]}
        async with p.stage(order, "evaluate_change_checks", "live") as rec:
            r = await examiner.Runner(found, pid).run(repo.versions_dir / version, new)
            examiner.gate_record(pid, {"order_id": order["order_id"], "version": version, "commit": commit,
                                       "kind": "change checks after release (CHANGE_GATE=fast)",
                                       "passed": r["passed"], "total": r["total"],
                                       "failed": [{k: f[k] for k in ("id", "rule", "title", "reasons")} for f in r["failed"]]})
            rec["commit_sha"] = commit
            rec["note"] = f"{r['total'] - len(r['failed'])}/{r['total']} change checks pass on {version}"
            if not r["passed"]:
                issue = repo.open_issue(f"{len(r['failed'])} change checks fail on {version}", examiner.failure_report(r))
                repo.commit("Record failing change checks", issue, "evaluate")
    except Exception:  # noqa: BLE001 - never disturbs the live version
        log.exception("late change checks failed")


# ---- the gate ------------------------------------------------------------------------------
async def _gate_with_repair(p, order, repo: ProductRepo, mold, found, suite, holdout, tr, audit, *,
                            version_hint: str, repair_rounds: int = REPAIR_ROUNDS) -> tuple[str, dict]:
    pid = order["product_id"]
    runner = examiner.Runner(found, pid)
    rounds = 0
    repair_issues = []
    while True:
        commit = repo.head()
        async with p.stage(order, "evaluate", "testing") as rec:
            r = await runner.run(repo.path, suite)
            rec["commit_sha"] = commit
            rec["note"] = (f"gate: {r['total'] - len(r['failed'])}/{r['total']} checks pass "
                           f"({r['money_checks']} money checks x{r['trials_money']} + repeat)")
        examiner.gate_record(pid, {"order_id": order["order_id"], "for": version_hint, "commit": commit,
                                   "round": rounds, "passed": r["passed"], "total": r["total"],
                                   "failed": [{k: f[k] for k in ("id", "rule", "title", "reasons")} for f in r["failed"]],
                                   "builder_audit": audit})
        if r["passed"]:
            for i in repair_issues:
                repo.close_issue(i, f"The gate passed on {commit[:12]}: {r['total']}/{r['total']} checks.")
            break
        if rounds >= repair_rounds:
            break
        rounds += 1
        async with p.stage(order, "repair", "building", harness=models.HARNESS, model=models.route("repair")) as rec:
            issue = repo.open_issue(f"Gate refused: {len(r['failed'])} checks fail (round {rounds})",
                                    examiner.failure_report(r))
            repair_issues.append(issue)
            res = await builder.build(repo, issue, "The harness's acceptance checks failed on these rules. Fix the "
                                      "product so the rules in mold.md hold; do not special-case the examples.\n\n"
                                      + examiner.failure_report(r), stage="repair", holdout=holdout, transcript=tr,
                                      timeout_s=900, max_usd=4.0)
            _charge(rec, res)
            audit = builder.audit_transcript(res, holdout)
            rec["commit_sha"] = repo.commit(f"Fix failing rules (round {rounds})", issue, "repair", res.text[:1500]) or repo.head()
            rec["note"] = f"builder: {res.text[:200]}"
    decision = "passed"
    if not r["passed"]:
        async with p.stage(order, "examine_review", "testing", harness=models.HARNESS,
                           model=models.route("examine")) as rec:
            withdrawn, res = await examiner.review_failures(mold, suite, r, cwd=factory_dir(p, pid), transcript=tr)
            _charge(rec, res)
            full = examiner.load_suite(pid)   # the gate may have run a part of it: keep the rest
            marks = {c["id"]: c["withdrawn"] for c in suite["checks"] if c.get("withdrawn")}
            for c in full["checks"]:
                if c["id"] in marks:
                    c["withdrawn"] = marks[c["id"]]
            examiner.save_suite(pid, full)
            left = [f for f in r["failed"] if f["id"] not in {w["id"] for w in withdrawn}]
            rec["note"] = f"examiner withdrew {len(withdrawn)} check(s); {len(left)} still fail"
        if not left:
            decision = "passed after the examiner withdrew wrong checks"
        elif GATE_ON_FAIL == "stop":
            examiner.gate_record(pid, {"order_id": order["order_id"], "for": version_hint, "decision": "refused"})
            raise GateRefused(f"gate refused the release: {len(left)} checks fail")
        else:
            decision = f"released over {len(left)} failing check(s): {', '.join(f['id'] for f in left)}"
        examiner.gate_record(pid, {"order_id": order["order_id"], "for": version_hint, "commit": repo.head(),
                                   "withdrawn": withdrawn, "decision": decision})
    else:
        examiner.gate_record(pid, {"order_id": order["order_id"], "for": version_hint, "commit": repo.head(),
                                   "decision": decision})
    withdrawn_ids = {c["id"] for c in suite["checks"] if c.get("withdrawn")}
    write_json(factory_dir(p, pid) / "known-failures.json",
               sorted(({f["id"] for f in r["failed"]} - withdrawn_ids) | set(suite.get("set_aside") or [])))
    return repo.head(), {"decision": decision, "result": r}


# ---- helpers -------------------------------------------------------------------------------
def _app_env(p: "OrderPipeline", order: dict, found: dict, code_dir: Path) -> dict[str, str]:
    world = json.loads(order.get("world_json") or "{}")
    schedule = []
    for i, o in enumerate(p.store.orders_for_product(order["product_id"])):
        f = f"policy/v{i + 1}.json"
        if (code_dir / f).exists():
            schedule.append({"from": None if i == 0 else o["virtual_now"], "file": f})
    return {"WORLD_MCP_URL": world.get("mcp_url", ""), "WORLD_APP_TOKEN": world.get("app_token", ""),
            "WORLD_READ_TOOLS": ",".join(found.get("read_tools", [])), "RUN_ID": order["run_id"],
            "APP_STATE_DB": str(p.settings.data_dir / "apps" / f"{order['product_id']}.db"),
            "APP_CASE_LOG": str(p.settings.data_dir / "apps" / f"{order['product_id']}-cases.jsonl"),
            "APP_CALL_LOG": str(p.settings.data_dir / "apps" / f"{order['product_id']}-calls.jsonl"),
            "APP_POLICY_SCHEDULE": json.dumps(schedule or [{"from": None, "file": "policy/v1.json"}])}


def _release(repo: ProductRepo, pid: str, version: str, commit: str, notes: str) -> dict[str, Any]:
    out = {"product_id": pid, "version": version, "commit_sha": commit, "notes": notes[:500]}
    url = repo.public_url()
    if url:
        out["repo_url"] = url
    return out


async def _mutation(p, order, repo: ProductRepo, version: str, commit: str, found: dict) -> None:
    pid = order["product_id"]
    try:
        async with p.stage(order, "mutation", "live") as rec:
            recs = await examiner.run_mutants(examiner.Runner(found, pid, parallel=3), repo.versions_dir / version,
                                              examiner.load_suite(pid), pid, version)
            caught = sum(1 for r in recs if r.get("caught"))
            rec["commit_sha"] = commit
            rec["note"] = f"planted bugs: {caught} of {len(recs)} caught (mutation/{pid}.jsonl)"
    except Exception:  # noqa: BLE001
        log.exception("mutation run failed")


_bg: set[asyncio.Task] = set()


def _background(coro) -> None:
    t = asyncio.create_task(coro)
    _bg.add(t)
    t.add_done_callback(_bg.discard)
