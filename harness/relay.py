"""The front door over the relay transport (behind NAT: no public URL, no tunnel).

The harness connects out to Sim Hours' relay (MCP Streamable HTTP, Bearer swrelay.v1... key) and loops:
  endpoint_inbox_next(wait_s=20) -> endpoint_inbox_ack(message_id) -> handle -> endpoint_reply
Item kinds: call (a contract tool), health, probe, webhook (approval.decided, refund.settled).
Nothing is signed over the relay; the key authenticates the connection.

Exactly once: an unacknowledged item is re-offered after 30 s with the same message_id, and a
Sim Hours retry re-sends the same webhook-id. The first successful output is stored under that id
and sent again for a repeat. Underneath, submit_order is idempotent on order_id and deliver on
request_id, so even a repeat under a new id cannot act twice.

Run:  python -m harness.relay      (needs SIMHOURS_RELAY_KEY, e.g. in .env)
"""

from __future__ import annotations

import asyncio
import json
import logging
import signal
from typing import Any

from .config import Settings, settings as default_settings
from .frontdoor import FrontDoor, FrontDoorError
from .records import append_jsonl
from .store import now_iso
from .world import WorldClient, WorldError

log = logging.getLogger("harness.relay")

POLLERS = 2           # the relay allows at most 4 concurrent polls
WAIT_S = 20
SECRET_FIELDS = ("factory_token", "app_token", "webhook_secret", "inbound_secret")


def _pick(d: dict, *names: str) -> Any:
    for n in names:
        if isinstance(d, dict) and d.get(n) is not None:
            return d[n]
    return None


def redact(value: Any) -> Any:
    """A copy with world tokens and secrets blanked, for logs."""
    if isinstance(value, dict):
        return {k: ("***" if k in SECRET_FIELDS else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def parse_call(item: dict) -> tuple[str, dict]:
    """(tool name, arguments) from a call item, accepting a few likely layouts:
    {"tool", "arguments"} | {"name", "args"} | {"call": {...}} | {"request": JSON-RPC tools/call}."""
    for holder in (item, item.get("call"), item.get("payload"), item.get("body"), item.get("request")):
        if not isinstance(holder, dict):
            continue
        params = holder.get("params") if isinstance(holder.get("params"), dict) else holder
        name = _pick(params, "tool", "name", "tool_name")
        if name:
            args = _pick(params, "arguments", "args", "input") or {}
            return str(name), dict(args)
    raise FrontDoorError("bad_item", "call item without a tool name")


def parse_webhook(item: dict) -> tuple[str, str, dict]:
    """(run_id, webhook_id, {"type", "timestamp", "data"}) from a webhook item."""
    event = None
    for holder in (item.get("event"), item.get("webhook"), item.get("payload"), item.get("body"), item):
        if isinstance(holder, str):
            try:
                holder = json.loads(holder)
            except json.JSONDecodeError:
                continue
        if isinstance(holder, dict) and holder.get("type") and "data" in holder:
            event = holder
            break
    if event is None:
        raise FrontDoorError("bad_item", "webhook item without type and data")
    run_id = _pick(item, "run_id") or _pick(event, "run_id") or _pick(event.get("data") or {}, "run_id")
    webhook_id = _pick(item, "webhook_id", "webhook-id", "event_id") or _pick(event, "id", "webhook_id") \
        or item["message_id"]
    if not run_id:
        raise FrontDoorError("bad_item", "webhook item without run_id")
    return str(run_id), str(webhook_id), event


class RelayLoop:
    def __init__(self, settings: Settings, door: FrontDoor, relay: WorldClient):
        self.settings = settings
        self.door = door
        self.relay = relay
        self.inbox_log = settings.data_dir / "relay" / "inbox.jsonl"   # git-ignored; tokens redacted anyway
        self._tasks: set[asyncio.Task] = set()
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        pollers = [asyncio.create_task(self._poll(i)) for i in range(POLLERS)]
        await self._stop.wait()
        for p in pollers:
            p.cancel()
        await asyncio.gather(*pollers, return_exceptions=True)
        if self._tasks:
            await asyncio.wait(self._tasks, timeout=30)

    async def _poll(self, n: int) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                got = await self.relay.call("endpoint_inbox_next", {"wait_s": WAIT_S})
                backoff = 1.0
            except WorldError as e:
                log.warning("poller %d: inbox_next failed: %s (retry in %.0fs)", n, e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 2)
                continue
            item = got.get("item") if isinstance(got, dict) else None
            if not item:
                continue
            task = asyncio.create_task(self._handle(item))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _handle(self, item: dict) -> None:
        message_id = str(item.get("message_id"))
        kind = str(item.get("kind", ""))
        append_jsonl(self.inbox_log, {"at": now_iso(), "item": redact(item)})
        try:
            await self.relay.call("endpoint_inbox_ack", {"message_id": message_id})
        except WorldError as e:
            log.warning("ack %s failed: %s", message_id, e)   # it will be re-offered; we dedupe

        dedupe_id = "relay:" + str(_pick(item, "webhook_id", "webhook-id") or message_id)
        stored = self.door.store.get_webhook_response(dedupe_id)
        if stored is not None:
            await self._reply(message_id, output=stored)
            return
        try:
            output = await self._dispatch(kind, item)
        except FrontDoorError as e:
            log.info("item %s (%s) -> error %s: %s", message_id, kind, e.code, e)
            await self._reply(message_id, error={"code": e.code, "message": str(e)[:500]})
            return
        except Exception as e:  # noqa: BLE001 - one bad item must not stop the loop
            log.exception("item %s (%s) crashed", message_id, kind)
            await self._reply(message_id, error={"code": "internal_error", "message": f"{type(e).__name__}: {e}"[:500]})
            return
        self.door.store.save_webhook_response(dedupe_id, output)
        await self._reply(message_id, output=output)

    async def _dispatch(self, kind: str, item: dict) -> dict:
        if kind in ("health", "probe"):
            return await self.door.describe()
        if kind == "call":
            name, args = parse_call(item)
            log.info("call %s %s", name, json.dumps(redact(args))[:300])
            return await self.door.call_tool(name, args)
        if kind == "webhook":
            run_id, webhook_id, event = parse_webhook(item)
            log.info("webhook %s %s run %s", event.get("type"), webhook_id, run_id)
            return await self.door.webhook(run_id, webhook_id, event)
        raise FrontDoorError("unknown_kind", f"unknown item kind {kind!r}")

    async def _reply(self, message_id: str, *, output: dict | None = None, error: dict | None = None) -> None:
        args: dict[str, Any] = {"message_id": message_id}
        if error is not None:
            args["error"] = error
        else:
            args["output"] = output
        try:
            r = await self.relay.call("endpoint_reply", args)
            status = r.get("status") if isinstance(r, dict) else r
            if status not in ("accepted", "duplicate"):
                log.warning("reply %s: %s", message_id, status)
        except WorldError as e:
            log.error("reply %s failed: %s", message_id, e)


async def run_relay(settings: Settings = default_settings) -> None:
    if not settings.relay_key:
        raise SystemExit("SIMHOURS_RELAY_KEY is not set (the swrelay.v1... key shown at registration)")
    door = FrontDoor(settings, transport="relay")
    relay = WorldClient(settings.relay_url, settings.relay_key, label="relay", require_keys=False,
                        timeout_s=WAIT_S + 15, retry_budget_s=30)
    loop = RelayLoop(settings, door, relay)
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, loop.stop)
    log.info("relay: connecting to %s", settings.relay_url)
    try:
        await loop.run()
    finally:
        await door.close()
        await relay.aclose()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run_relay())


if __name__ == "__main__":
    main()
