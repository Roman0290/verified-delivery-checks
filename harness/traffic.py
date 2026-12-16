"""The traffic channel: deliver -> the product's live version, exactly once per request_id.

Guarantees:
- The same request_id twice returns the first stored answer and does not call the app again.
- A repeat that arrives while the first is still running waits for that same attempt.
- Each request is pinned to the version that was live when it arrived; a switch only affects
  later requests, and the old version is kept running until its in-flight requests finish.
- Every answer records served_by_version, in SQLite and in deliveries/<run_id>.jsonl.
"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from typing import Any

import httpx

from . import deadline
from .deploy import Deployer
from .records import log_delivery
from .store import Store, now_iso


class DeliveryError(Exception):
    pass


class TrafficChannel:
    def __init__(self, store: Store, deployer: Deployer, deliveries_dir, timeout_s: float):
        self.store = store
        self.deployer = deployer
        self.deliveries_dir = deliveries_dir
        self.timeout_s = timeout_s
        self._inflight: dict[str, asyncio.Task] = {}
        self._inflight_by_version: dict[tuple[str, str], int] = defaultdict(int)
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(timeout_s))

    async def close(self) -> None:
        await self._client.aclose()

    # ---- deliver ------------------------------------------------------------------------
    async def deliver(self, product_id: str, request_id: str, kind: str, virtual_now: str,
                      payload: dict[str, Any]) -> dict[str, Any]:
        self.store.retire_delivery_of_other_product(request_id, product_id)
        cached = self.store.get_delivery(request_id)
        if cached:
            return _loads(cached["result_json"])

        task = self._inflight.get(request_id)
        if task is None:
            task = asyncio.create_task(self._serve(product_id, request_id, kind, virtual_now, payload))
            self._inflight[request_id] = task
            # pop, and read any exception so a failure no caller waited for is not logged as lost
            task.add_done_callback(lambda t: (self._inflight.pop(request_id, None), t.cancelled() or t.exception()))
        try:
            # shield: if this caller times out, the attempt keeps running and a retry joins it.
            return await asyncio.wait_for(asyncio.shield(task), timeout=deadline.traffic_wait(self.timeout_s))
        except asyncio.TimeoutError:
            raise DeliveryError(f"request {request_id} still running after {self.timeout_s}s") from None

    async def _serve(self, product_id: str, request_id: str, kind: str, virtual_now: str,
                     payload: dict[str, Any]) -> dict[str, Any]:
        received_at = now_iso()
        product = self.store.get_product(product_id)
        if not product:
            # Not cached: an unknown product may become known (order still building).
            raise DeliveryError(f"unknown product_id {product_id}")
        version = product["live_version"]
        if not version:
            raise DeliveryError(f"product {product_id} has no live version yet")
        rv = self.deployer.running.get((product_id, version))
        if not rv:
            raise DeliveryError(f"live version {version} of {product_id} is not running")

        key = (product_id, version)
        self._inflight_by_version[key] += 1
        try:
            body = {"product_id": product_id, "request_id": request_id, "kind": kind,
                    "virtual_now": virtual_now, "payload": payload}
            within = deadline.app_answer_within()
            if within is not None:
                body["answer_within_s"] = round(within, 2)
            app_answer = await self._call_app(rv.url, body)
        finally:
            self._inflight_by_version[key] -= 1

        status = app_answer.get("status")
        if status not in ("handled", "deferred", "rejected"):
            raise DeliveryError(f"app {version} returned invalid status {status!r}")
        result = {
            "request_id": request_id,
            "status": status,
            "served_by_version": version,
            "summary": str(app_answer.get("summary", ""))[:2000],
        }
        answered_at = now_iso()
        stored = self.store.save_delivery({
            "request_id": request_id, "product_id": product_id, "kind": kind, "virtual_now": virtual_now,
            "payload": payload, "status": status, "summary": result["summary"], "served_by_version": version,
            "result": result, "received_at": received_at, "answered_at": answered_at,
        })
        if not stored:  # lost a race with another process; the first answer wins
            return _loads(self.store.get_delivery(request_id)["result_json"])
        log_delivery(self.deliveries_dir, product["run_id"], {
            "request_id": request_id, "product_id": product_id, "kind": kind, "virtual_now": virtual_now,
            "status": status, "served_by_version": version, "summary": result["summary"],
            "received_at": received_at, "answered_at": answered_at,
        })
        return result

    async def _call_app(self, url: str, body: dict) -> dict:
        last: Exception | None = None
        for attempt in range(2):  # one retry on a connection failure, same request_id
            try:
                r = await self._client.post(f"{url}/deliver", json=body)
                r.raise_for_status()
                return r.json()
            except (httpx.ConnectError, httpx.RemoteProtocolError) as e:
                last = e
                await asyncio.sleep(0.3 * (attempt + 1))
            except httpx.HTTPStatusError as e:
                # The app failed this request (e.g. a world service stayed down). Not cached:
                # Sim Hours' retry runs it again, and the app's keys keep that safe.
                raise DeliveryError(f"app error {e.response.status_code}: {e.response.text[:300]}") from None
            except httpx.TimeoutException as e:
                raise DeliveryError(f"app timed out: {e}") from None
        raise DeliveryError(f"app unreachable: {last}")

    # ---- blue-green switch --------------------------------------------------------------
    def switch_live(self, product_id: str, new_version: str) -> str | None:
        """Point new requests at new_version. Returns the previous live version."""
        old = (self.store.get_product(product_id) or {}).get("live_version")
        self.store.set_live_version(product_id, new_version)
        self.store.upsert_version(product_id, new_version, state="live")
        if old and old != new_version:
            self.store.upsert_version(product_id, old, state="draining")
        return old

    async def drain_and_stop(self, product_id: str, version: str, max_wait_s: float = 300.0) -> None:
        """Stop an old version once no request it started is still running: neither one waiting for
        its answer here, nor work the app goes on with after answering "deferred" (its /health busy)."""
        loop = asyncio.get_running_loop()
        until = loop.time() + max_wait_s
        while loop.time() < until:
            if self._inflight_by_version[(product_id, version)] == 0 and await self._busy(product_id, version) == 0:
                break
            await asyncio.sleep(0.5)
        self.deployer.stop(product_id, version)
        self.store.upsert_version(product_id, version, state="stopped")


    async def _busy(self, product_id: str, version: str) -> int:
        """The version's background work from its /health; 0 if it does not say or cannot answer."""
        rv = self.deployer.running.get((product_id, version))
        if not rv:
            return 0
        try:
            r = await self._client.get(f"{rv.url}/health", timeout=3)
            return int(r.json().get("busy") or 0)
        except Exception:  # noqa: BLE001 - an app that cannot answer has nothing to wait for
            return 0


def _loads(s: str) -> dict:
    return json.loads(s)
