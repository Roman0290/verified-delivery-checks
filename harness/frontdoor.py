"""The front door's behaviour, independent of transport (HTTPS MCP server or relay loop).

Factory contract v1 tools: describe, submit_order, order_status, deliver.
Plus world webhooks (approval.decided, refund.settled), which reach us over the relay as
kind "webhook" and are passed to the product's live app version.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from .config import Settings
from .deploy import Deployer
from .orders import OrderPipeline
from .store import Store
from .traffic import DeliveryError, TrafficChannel

log = logging.getLogger("harness.frontdoor")

ORDER_KINDS = ("new_product", "change")


class FrontDoorError(Exception):
    """A tool call that cannot be answered. `code` is sent as the error code over the relay."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def product_id_for(client_name: str, order_id: str, run_id: str = "") -> str:
    """Deterministic, so the same order of the same run always maps to the same product. The run
    is part of it: Sim Hours reuses order ids across runs, and each run builds its own product."""
    slug = re.sub(r"[^a-z0-9]+", "-", (client_name or "product").lower()).strip("-")[:32] or "product"
    return f"{slug}-{hashlib.sha256(f'{run_id}/{order_id}'.encode()).hexdigest()[:8]}"


def _accepted(kind: str, product_id: str) -> dict[str, Any]:
    """submit_order's answer. Built only from what is stored with the order, so a repeat of the
    same order_id (any message, any time) gets exactly the first answer."""
    return {"accepted": True, "product_id": product_id, "message": f"{kind} order accepted"}


class FrontDoor:
    def __init__(self, settings: Settings, transport: str):
        self.settings = settings
        self.transport = transport            # "https" or "relay"
        self.store = Store(settings.data_dir / "harness.db")
        self.deployer = Deployer()
        self.traffic = TrafficChannel(self.store, self.deployer, settings.deliveries_dir, settings.deliver_timeout_s)
        self.pipeline = OrderPipeline(settings, self.store, self.deployer, self.traffic, transport=transport)

    async def close(self) -> None:
        self.deployer.stop_all()
        await self.traffic.close()

    # ---- contract tools ---------------------------------------------------------------------
    async def describe(self) -> dict[str, Any]:
        s = self.settings
        out: dict[str, Any] = {"contract_version": "1", "name": s.name, "version": s.version,
                               "harnesses": s.harnesses, "models": s.models}
        if s.repo_url:
            out["repo_url"] = s.repo_url
        return out

    async def submit_order(self, order_id: str, run_id: str, kind: str, client_name: str, request_text: str,
                           world: dict[str, Any], virtual_now: str, product_id: str | None = None,
                           model_gateway: dict[str, Any] | None = None, **_extra: Any) -> dict[str, Any]:
        if self.store.retire_order_of_other_run(order_id, run_id):
            log.info("order %s was used by an earlier run; this run's order is new", order_id)
        existing = self.store.get_order(order_id)
        if existing:  # the same order_id twice is one order, with exactly the same answer
            return _accepted(existing["kind"], existing["product_id"])
        if kind not in ORDER_KINDS:
            raise FrontDoorError("invalid_kind", f"kind must be one of {ORDER_KINDS}")
        if kind == "change":
            if not product_id or not self.store.get_product(product_id):
                raise FrontDoorError("unknown_product", "a change order needs the product_id of an existing product")
        else:
            product_id = product_id_for(client_name, order_id, run_id)

        order = {"order_id": order_id, "run_id": run_id, "kind": kind, "product_id": product_id,
                 "client_name": client_name, "request_text": request_text, "world": world,
                 "virtual_now": virtual_now, "model_gateway": model_gateway}
        if self.store.insert_order_if_new(order):
            self.store.ensure_product(product_id, run_id, client_name)
            self.pipeline.start(order_id)
        else:   # lost a race with a concurrent repeat: answer from the stored order
            product_id = self.store.get_order(order_id)["product_id"]
        return _accepted(kind, product_id)

    async def order_status(self, order_id: str, **_extra: Any) -> dict[str, Any]:
        o = self.store.get_order(order_id)
        if not o:
            raise FrontDoorError("unknown_order", f"unknown order_id {order_id}")
        out: dict[str, Any] = {"order_id": order_id, "state": o["state"], "stage": o["stage"], "note": o["note"]}
        if o["release_json"]:
            out["release"] = json.loads(o["release_json"])["version"]   # a string, e.g. "1.0.0"
        return out

    async def deliver(self, product_id: str, request_id: str, kind: str, virtual_now: str,
                      payload: dict[str, Any], **_extra: Any) -> dict[str, Any]:
        try:
            return await self.traffic.deliver(product_id, request_id, kind, virtual_now, payload)
        except DeliveryError as e:
            # Not cached: Sim Hours retries once with the same request_id.
            raise FrontDoorError("delivery_failed", str(e)) from e

    # ---- world webhooks ---------------------------------------------------------------------
    async def webhook(self, run_id: str, webhook_id: str, event: dict[str, Any]) -> dict[str, Any]:
        """{"type", "timestamp", "data"} from the world -> the run's product, live version.

        Passed through the traffic channel under request_id "webhook:<webhook_id>", so a repeat
        of the same webhook-id gets the first answer. The app also dedupes on event ids, and its
        money calls are keyed, so a duplicate under a new webhook-id cannot act twice either.
        """
        product = self.store.product_for_run(run_id)
        if not product:
            raise FrontDoorError("unknown_run", f"no product for run {run_id}")
        etype = str(event.get("type", ""))
        data = dict(event.get("data") or {})
        data.setdefault("event_id", data.get("event_id") or webhook_id)
        when = event.get("timestamp") or datetime.now(timezone.utc).isoformat()
        try:
            return await self.traffic.deliver(product["product_id"], f"webhook:{webhook_id}", etype, when, data)
        except DeliveryError as e:
            raise FrontDoorError("delivery_failed", str(e)) from e

    def webhook_secret(self, run_id: str) -> str | None:
        """world.webhook_secret of a run (from its order), to check world webhooks over HTTPS."""
        product = self.store.product_for_run(run_id)
        orders = self.store.orders_for_product(product["product_id"]) if product else []
        if not orders:
            return None
        order = orders[0]
        return json.loads(order.get("world_json") or "{}").get("webhook_secret") or None

    # ---- dispatch (relay) -------------------------------------------------------------------
    async def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        tools = {"describe": self.describe, "submit_order": self.submit_order,
                 "order_status": self.order_status, "deliver": self.deliver}
        fn = tools.get(name)
        if fn is None:
            raise FrontDoorError("unknown_tool", f"no tool {name}")
        try:
            return await fn(**(args or {}))
        except TypeError as e:   # missing or wrong arguments
            raise FrontDoorError("invalid_arguments", str(e)) from e
