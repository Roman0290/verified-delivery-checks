"""The front door over the relay transport (behind NAT: no public URL, no tunnel).

The harness connects out to Sim Hours' relay (MCP Streamable HTTP, Bearer swrelay.v1... key) and loops:
  endpoint_inbox_next(wait_s=20) -> endpoint_inbox_ack(message_id) -> handle -> endpoint_reply
Item kinds: call (a contract tool), health, probe, webhook (approval.decided, refund.settled).
Nothing is signed over the relay; the key authenticates the connection.

Timing: an item's deadline runs from when Sim Hours sent it (health: 5 s). The relay appears
to serve one request per key at a time, so the poll wait is kept short (RELAY_WAIT_S, default 2 s)
and there is one poller (RELAY_POLLERS); acks and replies use their own HTTP client.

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
import os
import signal
import time
from datetime import datetime
from typing import Any

from . import deadline
from .config import Settings, settings as default_settings
from .frontdoor import FrontDoor, FrontDoorError
from .records import append_jsonl
from .store import now_iso
from .world import WorldClient, WorldError

log = logging.getLogger("harness.relay")

# The relay appears to serve one request per relay key at a time: while a long-poll waits, an ack
# or reply for the same key queues behind it. So: one poller and short waits, so a reply never
# waits more than ~WAIT_S. (Measured 2026-12-15: replies 12-19 s late with two 20 s polls.)
POLLERS = int(os.environ.get("RELAY_POLLERS", "1"))     # the relay allows at most 4 concurrent polls
WAIT_S = int(os.environ.get("RELAY_WAIT_S", "2"))       # 0-25; 600 polls/min allowed
KEEP_WARM_S = 4.0
ACK_AFTER_S = float(os.environ.get("RELAY_ACK_AFTER_S") or 15)     # ping the ack/reply connection this often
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


def _age_ms(item: dict) -> int | None:
    """Milliseconds since Sim Hours sent the item, from sent_at / sent_wall_ms."""
    sent = item.get("sent_wall_ms")
    if sent is None and item.get("sent_at"):
        try:
            sent = datetime.fromisoformat(str(item["sent_at"]).replace("Z", "+00:00")).timestamp() * 1000
        except ValueError:
            return None
    return int(time.time() * 1000 - sent) if isinstance(sent, (int, float)) else None


class RelayLoop:
    def __init__(self, settings: Settings, door: FrontDoor, pollers: list, control):
        """pollers: one relay client per concurrent long-poll; control: a separate client for ack/reply."""
        self.settings = settings
        self.door = door
        self.pollers = pollers
        self.relay = control
        self.inbox_log = settings.data_dir / "relay" / "inbox.jsonl"   # git-ignored; tokens redacted anyway
        self._tasks: set[asyncio.Task] = set()
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        # Warm every connection before the first item: a cold one costs seconds, and health
        # must be answered within 5 s of being sent.
        for c in {id(c): c for c in (*self.pollers, self.relay)}.values():
            try:
                if hasattr(c, "warm"):
                    await c.warm()
            except Exception as e:  # noqa: BLE001 - the poll loop retries; warming is best effort
                log.warning("warming a relay connection failed: %s", e)
        log.info("relay: connected, polling (pollers=%d, wait_s=%d)", len(self.pollers), WAIT_S)
        tasks = [asyncio.create_task(self._poll(i, c)) for i, c in enumerate(self.pollers)]
        tasks.append(asyncio.create_task(self._keep_warm()))
        await self._stop.wait()
        for p in tasks:
            p.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._tasks:
            await asyncio.wait(self._tasks, timeout=30)

    async def _keep_warm(self) -> None:
        """Ping on the ack/reply connection every few seconds so it stays open and fast."""
        while not self._stop.is_set():
            await asyncio.sleep(KEEP_WARM_S)
            if hasattr(self.relay, "ping"):
                try:
                    await self.relay.ping()
                except Exception as e:  # noqa: BLE001
                    log.debug("keep-warm ping failed: %s", e)

    async def _poll(self, n: int, client) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                got = await client.call("endpoint_inbox_next", {"wait_s": WAIT_S})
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
        age = _age_ms(item)
        t0 = time.monotonic()
        append_jsonl(self.inbox_log, {"at": now_iso(), "age_ms": age, "item": redact(item)})
        # Reply as soon as the work is done: the reply is all Sim Hours waits for. Only work that
        # runs past ACK_AFTER_S is acked first, so it is not re-offered after 30 s.
        dedupe_id = "relay:" + str(_pick(item, "webhook_id", "webhook-id") or message_id)
        deadline.set_from_item(item)   # copied into the work task: the app answers before it
        work = asyncio.create_task(self._work(kind, item, message_id, dedupe_id))
        done, _ = await asyncio.wait({work}, timeout=None if kind in ("health", "probe") else ACK_AFTER_S)
        if not done:
            await self._ack(message_id)
        result = await work
        status = await self._reply(message_id, **result)
        log.info("%s %s %s: received %s ms after sent, answered in %d ms -> %s", kind, item.get("tool") or "",
                 message_id, age, (time.monotonic() - t0) * 1000, status)

    async def _work(self, kind: str, item: dict, message_id: str, dedupe_id: str) -> dict[str, Any]:
        stored = self.door.store.get_webhook_response(dedupe_id)
        if stored is not None:
            return {"output": stored}
        try:
            output = await self._dispatch(kind, item)
            self.door.store.save_webhook_response(dedupe_id, output)
            return {"output": output}
        except FrontDoorError as e:
            log.info("item %s (%s) -> error %s: %s", message_id, kind, e.code, e)
            return {"error": {"code": e.code, "message": str(e)[:500]}}
        except Exception as e:  # noqa: BLE001 - one bad item must not stop the loop
            log.exception("item %s (%s) crashed", message_id, kind)
            return {"error": {"code": "internal_error", "message": f"{type(e).__name__}: {e}"[:500]}}

    async def _ack(self, message_id: str) -> None:
        try:
            await self.relay.call("endpoint_inbox_ack", {"message_id": message_id})
        except WorldError as e:
            log.warning("ack %s failed: %s", message_id, e)   # it will be re-offered; we dedupe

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

    async def _reply(self, message_id: str, *, output: dict | None = None, error: dict | None = None) -> str | None:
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
            return status
        except WorldError as e:
            log.error("reply %s failed: %s", message_id, e)
            return None


async def run_relay(settings: Settings = default_settings) -> None:
    if not settings.relay_key:
        raise SystemExit("SIMHOURS_RELAY_KEY is not set (the swrelay.v1... key shown at registration)")
    door = FrontDoor(settings, transport="relay")

    def client(label: str, timeout_s: float) -> WorldClient:   # each with its own HTTP client and session
        return WorldClient(settings.relay_url, settings.relay_key, label=label, require_keys=False,
                           timeout_s=timeout_s, retry_budget_s=30)

    pollers = [client(f"relay-poll-{i}", WAIT_S + 15) for i in range(POLLERS)]
    control = client("relay-control", 15)
    loop = RelayLoop(settings, door, pollers, control)
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, loop.stop)
    log.info("relay: connecting to %s", settings.relay_url)
    door.pipeline.resume()
    try:
        await loop.run()
    finally:
        await door.close()
        for c in (*pollers, control):
            await c.aclose()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run_relay())


if __name__ == "__main__":
    main()
