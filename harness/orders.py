"""Background work for an order: the stage loop.

With a real world and the factory enabled (HARNESS_BUILD=agent, the default, and the claude CLI present),
a new product is built by agents and gated by holdout checks: harness/factory/pipeline.py. Otherwise
(HARNESS_BUILD=handwritten) the hand-written app in HARNESS_APP_MODULE runs, as in the Halden runs.

During Check contract the world's mcp_url is synthetic: then no world call is made and the
stub app is deployed, so every contract tool still answers.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import subprocess
import time
from datetime import datetime, timezone
from typing import Any

from .config import ROOT, Settings
from .deploy import Deployer
from .change_order import read_change
from .discovery import ask_about_change, run_discovery
from .factory import pipeline as factory
from .hold import answers_markdown, clear_go, wait_for_go
from .records import log_stage
from .store import Store, now_iso
from .traffic import TrafficChannel
from .world import WorldClient

log = logging.getLogger("harness.orders")


class OrderPipeline:
    def __init__(self, settings: Settings, store: Store, deployer: Deployer, traffic: TrafficChannel,
                 transport: str = "https"):
        self.settings = settings
        self.transport = transport
        self.store = store
        self.deployer = deployer
        self.traffic = traffic
        self._tasks: set[asyncio.Task] = set()

    def start(self, order_id: str) -> None:
        task = asyncio.create_task(self._run(order_id), name=f"order:{order_id}")
        self._tasks.add(task)  # keep a reference so the task is not garbage-collected
        task.add_done_callback(self._tasks.discard)

    def resume(self, max_age_s: float = 5400) -> list[str]:
        """Take up new-product orders that a stopped harness left unfinished. The factory goes on from what it saved."""
        out = []
        for o in self.store.unfinished_orders():
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(o["created_at"])).total_seconds()
            if o["kind"] == "new_product" and age < max_age_s and factory.enabled() and self._world_is_real(o):
                log.info("taking up order %s of run %s again (it was in %s)", o["order_id"], o["run_id"], o["state"])
                self.start(o["order_id"])
                out.append(o["order_id"])
        return out

    async def _run(self, order_id: str) -> None:
        order = self.store.get_order(order_id)
        world = self._factory_client(order) if self._world_is_real(order) else None
        try:
            if order["kind"] == "new_product":
                await self._new_product(order, world)
            else:
                await self._change(order, world)
        except Exception as e:  # noqa: BLE001 - any failure ends the order as failed, with a note
            log.exception("order %s failed", order_id)
            self.store.update_order(order_id, state="failed", note=f"{type(e).__name__}: {e}"[:500])
        finally:
            if world is not None:
                await world.aclose()

    def _world_is_real(self, order: dict) -> bool:
        url = json.loads(order.get("world_json") or "{}").get("mcp_url", "")
        return url.startswith("https://") or (self.settings.allow_http_world and url.startswith("http://"))

    def _app_module(self, world: WorldClient | None) -> str:
        return self.settings.default_app_module if world is not None else self.settings.stub_app_module

    def _release(self, product_id: str, version: str, commit: str, notes: str) -> dict:
        """mark_build_complete's release. Over the relay, webhook_url and endpoints are left out."""
        release = {"product_id": product_id, "version": version, "notes": notes}
        if self.settings.repo_url:
            release["repo_url"] = self.settings.repo_url
        if re.fullmatch(r"[0-9a-f]{7,64}", commit or ""):
            release["commit_sha"] = commit
        return self.with_webhook_url(release, product_id)

    def with_webhook_url(self, release: dict, product_id: str) -> dict:
        """Over HTTPS, world webhooks go to <public url>/webhooks/<run_id>. Left out over the relay."""
        product = self.store.get_product(product_id)
        if self.transport == "https" and self.settings.public_url and product:
            release["webhook_url"] = f"{self.settings.public_url}/webhooks/{product['run_id']}"
        return release

    def _factory_client(self, order: dict) -> WorldClient:
        w = json.loads(order.get("world_json") or "{}")
        # Patient on purpose: Larkspur run 2 ended when the world hung for a few minutes on the first
        # call. A lost minute costs little here; a failed order costs the run.
        return WorldClient(w.get("mcp_url", ""), w.get("factory_token", ""), label="factory",
                           timeout_s=45.0, retry_budget_s=900.0, max_attempts=40,
                           call_log=self.settings.data_dir / "world_calls" / f"{order['run_id']}.jsonl")

    # ---- stages ---------------------------------------------------------------------------
    @contextlib.asynccontextmanager
    async def stage(self, order: dict, name: str, state: str, *, harness: str = "none", model: str = "none"):
        """Run one stage: set the order's state, then write one ledger entry with its outcome."""
        self.store.update_order(order["order_id"], state=state, stage=name, note=f"{name} started")
        rec: dict[str, Any] = {"tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "commit_sha": None, "note": ""}
        started, t0 = now_iso(), time.monotonic()
        outcome = "ok"
        try:
            yield rec
        except Exception:
            outcome = "failed"
            raise
        finally:
            log_stage(self.settings.ledger_dir, order["product_id"], {
                "product_id": order["product_id"], "order_id": order["order_id"], "run_id": order["run_id"],
                "stage": name, "harness": harness, "model": model,
                "tokens_in": rec["tokens_in"], "tokens_out": rec["tokens_out"], "cost_usd": rec["cost_usd"],
                "started_at": started, "ended_at": now_iso(), "duration_s": round(time.monotonic() - t0, 3),
                "outcome": outcome, "commit_sha": rec["commit_sha"], "note": rec["note"],
            })

    def _app_env(self, order: dict) -> dict[str, str]:
        """What a running app version needs: the live world address and the app token only
        (never the factory token), its shared state file, and which policy applies from when."""
        world = json.loads(order.get("world_json") or "{}")
        return {
            "WORLD_MCP_URL": world.get("mcp_url", ""),
            "WORLD_APP_TOKEN": world.get("app_token", ""),
            "RUN_ID": order["run_id"],
            "APP_STATE_DB": str(self.settings.data_dir / "apps" / f"{order['product_id']}.db"),
            "APP_POLICY_SCHEDULE": json.dumps(self._policy_schedule(order["product_id"])),
        }

    def _policy_schedule(self, product_id: str) -> list[dict]:
        """HALDEN TRAIL: the first order runs policy v1 and the n-th change order runs v(n+1), from
        the change order's virtual time. Tickets opened before a change keep the old policy.

        A change's numbers come from its own text (change_order.read_change), on top of the ones
        before it. Only when nothing in the text is recognised does the hand-written v(n+1) in
        apps/refund_desk/policy.py apply (attempt 1's behaviour)."""
        schedule: list[dict] = []
        overrides: dict = {}
        for i, o in enumerate(self.store.orders_for_product(product_id)):
            entry = {"from": None if i == 0 else o["virtual_now"], "policy": f"v{i + 1}"}
            if i > 0:
                found = read_change(o.get("request_text") or "")
                if found.overrides:
                    overrides = {**overrides, **found.overrides}
                    entry.update(base="v1", overrides=overrides)
            schedule.append(entry)
        return schedule

    async def _new_product(self, order: dict, world: WorldClient | None) -> None:
        if world is not None and factory.enabled():
            return await factory.new_product(self, order, world)   # built by agents, gated by holdout checks
        product_id = order["product_id"]
        go_file = self.settings.data_dir / "release-go"
        hold = self.settings.hold_before_deploy and world is not None
        if hold:
            clear_go(go_file)   # a go file left from an earlier run must not skip this pause
        async with self.stage(order, "discover", "discovering") as rec:
            if world is None:
                rec["note"] = "synthetic world: no discovery"
            else:
                view = await world.view()
                _save_json(self.settings.data_dir / "views" / f"{order['order_id']}.json", view)
                found = await run_discovery(world, view, order=order,
                                            conversations_dir=self.settings.conversations_dir,
                                            data_dir=self.settings.data_dir)
                rec["note"] = (f"read view; asked {found['asked']}, answered {found['answered']}, "
                               f"no person for {found['skipped']}")
        if hold:
            async with self.stage(order, "hold", "building") as rec:
                page = self.settings.data_dir / "discovery" / f"{order['order_id']}.md"
                page.parent.mkdir(parents=True, exist_ok=True)
                page.write_text(answers_markdown(found, order, go_file=go_file))
                log.warning("HOLD: discovery answers in %s", page)
                before = _git_head()
                h = await wait_for_go(go_file, max_s=self.settings.hold_max_s, poll_s=self.settings.hold_poll_s)
                after = _git_head()
                rec["commit_sha"] = after
                rec["note"] = (f"paused for a person to apply discovery: {h['outcome']} after {h['waited_s']} s; "
                               f"commit {before[:12]} -> {after[:12]}; code committed: {h['committed']}")
        async with self.stage(order, "build", "building") as rec:
            rec["note"] = f"placeholder: using {self.settings.default_app_module}"  # TODO: coding agent
        async with self.stage(order, "evaluate", "testing") as rec:
            rec["note"] = "placeholder: no holdout checks yet"  # TODO: examiner + gate
        async with self.stage(order, "deploy", "deploying") as rec:
            version = self.store.next_version(product_id)
            rv = await self.deployer.start(product_id, version, self._app_module(world),
                                           env=self._app_env(order))
            self.store.upsert_version(product_id, version, url=rv.url, pid=rv.process.pid, state="healthy")
            self.traffic.switch_live(product_id, version)
            rec["note"] = f"{version} healthy at {rv.url} and live"

        commit = _git_head()
        release = self._release(product_id, version, commit, f"{self._app_module(world)} at harness commit")
        async with self.stage(order, "release", "deploying") as rec:
            if world is not None:
                await world.mark_build_complete(order["order_id"], release)
            rec["commit_sha"] = commit
            rec["note"] = f"mark_build_complete {version}" if world else f"synthetic world: {version} not reported"
        self.store.update_order(order["order_id"], state="live", stage="released",
                                note=f"{version} live; build marked complete", release=release)

    async def _change(self, order: dict, world: WorldClient | None) -> None:
        if factory.is_factory_product(self, order["product_id"]):
            return await factory.change(self, order, world)
        product_id = order["product_id"]
        async with self.stage(order, "analyse_change", "discovering") as rec:
            # The change's numbers are read from its text (_policy_schedule applies them to the new
            # version). The question to the policy owner is asked after the switch, not before.
            found = read_change(order.get("request_text") or "")
            if found.overrides:
                rec["note"] = "read from the order: " + "; ".join(found.read)
            else:
                rec["note"] = "nothing recognised in the order: hand-written policy for this change"
            if found.unread:
                rec["note"] += " | NOT READ, check by hand: " + " / ".join(found.unread)
                log.warning("change %s: sentences not read: %s", order["order_id"], found.unread)
            _save_json(self.settings.data_dir / "changes" / f"{order['order_id']}.json",
                       {"text": order.get("request_text"), "overrides": found.overrides,
                        "read": found.read, "unread": found.unread})
        async with self.stage(order, "build", "building") as rec:
            rec["note"] = "placeholder"
        async with self.stage(order, "evaluate", "testing") as rec:
            rec["note"] = "placeholder"
        async with self.stage(order, "deploy", "deploying") as rec:
            version = self.store.next_version(product_id)
            # Blue-green: start the new version beside the old one, health-check, then switch.
            rv = await self.deployer.start(product_id, version, self._app_module(world),
                                           env=self._app_env(order))
            self.store.upsert_version(product_id, version, url=rv.url, pid=rv.process.pid, state="healthy")
            old = self.traffic.switch_live(product_id, version)
            rec["note"] = f"switched {old} -> {version}"
        if old and old != version:
            asyncio.create_task(self.traffic.drain_and_stop(product_id, old))
        commit = _git_head()
        release = self._release(product_id, version, commit, f"change {order['order_id']}")
        async with self.stage(order, "report_live", "deploying") as rec:
            if world is not None:
                await world.report_change_live(order["order_id"], version, release.get("commit_sha", ""))
            rec["commit_sha"] = commit
            rec["note"] = f"report_change_live {version}" if world else f"synthetic world: {version} not reported"
        self.store.update_order(order["order_id"], state="live", stage="released",
                                note=f"{version} live; change reported", release=release)
        if world is not None:
            async with self.stage(order, "change_question", "live") as rec:
                try:
                    view = await asyncio.wait_for(world.view(), timeout=60)   # view took 32 s in attempt 1
                    answer = await asyncio.wait_for(ask_about_change(
                        world, view, order=order, conversations_dir=self.settings.conversations_dir), timeout=60)
                except Exception as e:  # noqa: BLE001 - a follow-up question never fails a live change
                    answer = None
                    log.warning("change question skipped: %s", e)
                rec["note"] = "asked the policy owner about the change" if answer else "no change question asked"


def _git_head() -> str:
    """Commit of the harness repo. Until products get their own repos, releases name this."""
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                              check=True).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return ""


def _save_json(path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, default=str))


