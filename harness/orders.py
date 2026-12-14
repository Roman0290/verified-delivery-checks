"""Background work for an order: the stage loop.

SCAFFOLD: build and test are placeholders that only move the state and write ledger
entries. Discovery reads the world's view but asks no questions yet. Deploy, the blue-green
switch, mark_build_complete and report_change_live are real.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import subprocess
import time
from typing import Any

from .config import ROOT, Settings
from .deploy import Deployer
from .records import log_stage
from .store import Store, now_iso
from .traffic import TrafficChannel
from .world import WorldClient

log = logging.getLogger("harness.orders")


class OrderPipeline:
    def __init__(self, settings: Settings, store: Store, deployer: Deployer, traffic: TrafficChannel):
        self.settings = settings
        self.store = store
        self.deployer = deployer
        self.traffic = traffic
        self._tasks: set[asyncio.Task] = set()

    def start(self, order_id: str) -> None:
        task = asyncio.create_task(self._run(order_id), name=f"order:{order_id}")
        self._tasks.add(task)  # keep a reference so the task is not garbage-collected
        task.add_done_callback(self._tasks.discard)

    async def _run(self, order_id: str) -> None:
        order = self.store.get_order(order_id)
        world = self._factory_client(order)
        try:
            if order["kind"] == "new_product":
                await self._new_product(order, world)
            else:
                await self._change(order, world)
        except Exception as e:  # noqa: BLE001 - any failure ends the order as failed, with a note
            log.exception("order %s failed", order_id)
            self.store.update_order(order_id, state="failed", note=f"{type(e).__name__}: {e}"[:500])
        finally:
            await world.aclose()

    def _factory_client(self, order: dict) -> WorldClient:
        w = json.loads(order.get("world_json") or "{}")
        return WorldClient(w.get("mcp_url", ""), w.get("factory_token", ""), label="factory",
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
        """HALDEN TRAIL, HAND-WRITTEN: the first order runs policy v1 and the n-th change order
        runs v(n+1), from the change order's virtual time. Tickets opened before a change keep the
        old policy. Friday's harness must derive this from the mold instead."""
        schedule = []
        for i, o in enumerate(self.store.orders_for_product(product_id)):
            schedule.append({"from": None if i == 0 else o["virtual_now"], "policy": f"v{i + 1}"})
        return schedule

    async def _new_product(self, order: dict, world: WorldClient) -> None:
        product_id = order["product_id"]
        async with self.stage(order, "discover", "discovering") as rec:
            view = await world.view()
            _save_json(self.settings.data_dir / "views" / f"{order['order_id']}.json", view)
            rec["note"] = "read view; no questions asked yet"  # TODO: ask_person -> mold
        async with self.stage(order, "build", "building") as rec:
            rec["note"] = f"placeholder: using {self.settings.default_app_module}"  # TODO: coding agent
        async with self.stage(order, "evaluate", "testing") as rec:
            rec["note"] = "placeholder: no holdout checks yet"  # TODO: examiner + gate
        async with self.stage(order, "deploy", "deploying") as rec:
            version = self.store.next_version(product_id)
            rv = await self.deployer.start(product_id, version, self.settings.default_app_module,
                                           env=self._app_env(order))
            self.store.upsert_version(product_id, version, url=rv.url, pid=rv.process.pid, state="healthy")
            self.traffic.switch_live(product_id, version)
            rec["note"] = f"{version} healthy at {rv.url} and live"

        commit = _git_head()
        release = {"product_id": product_id, "version": version, "repo_url": self.settings.repo_url,
                   "commit_sha": commit, "notes": "scaffold release: stub app, harness commit"}
        async with self.stage(order, "release", "deploying") as rec:
            await world.mark_build_complete(order["order_id"], release)
            rec["commit_sha"] = commit
            rec["note"] = f"mark_build_complete {version}"
        self.store.update_order(order["order_id"], state="live", stage="released",
                                note=f"{version} live; build marked complete", release=release)

    async def _change(self, order: dict, world: WorldClient) -> None:
        product_id = order["product_id"]
        async with self.stage(order, "analyse_change", "discovering") as rec:
            rec["note"] = "placeholder: change not analysed yet"  # TODO: change -> new mold version
        async with self.stage(order, "build", "building") as rec:
            rec["note"] = "placeholder"
        async with self.stage(order, "evaluate", "testing") as rec:
            rec["note"] = "placeholder"
        async with self.stage(order, "deploy", "deploying") as rec:
            version = self.store.next_version(product_id)
            # Blue-green: start the new version beside the old one, health-check, then switch.
            rv = await self.deployer.start(product_id, version, self.settings.default_app_module,
                                           env=self._app_env(order))
            self.store.upsert_version(product_id, version, url=rv.url, pid=rv.process.pid, state="healthy")
            old = self.traffic.switch_live(product_id, version)
            rec["note"] = f"switched {old} -> {version}"
        if old and old != version:
            asyncio.create_task(self.traffic.drain_and_stop(product_id, old))
        commit = _git_head()
        release = {"product_id": product_id, "version": version, "repo_url": self.settings.repo_url,
                   "commit_sha": commit}
        async with self.stage(order, "report_live", "deploying") as rec:
            await world.report_change_live(order["order_id"], version, commit)
            rec["commit_sha"] = commit
            rec["note"] = f"report_change_live {version}"
        self.store.update_order(order["order_id"], state="live", stage="released",
                                note=f"{version} live; change reported", release=release)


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


