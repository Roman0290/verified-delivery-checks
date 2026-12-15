"""The relay loop, driven by a fake relay: items in, replies out, exactly once."""

import asyncio

import pytest

from harness.config import Settings
from harness.frontdoor import FrontDoor
from harness.relay import RelayLoop, parse_call, parse_webhook, redact

from .conftest import APP_TOKEN, FACTORY_TOKEN


class FakeRelay:
    """Stands in for the Sim Hours relay MCP server."""

    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.acks: list[str] = []
        self.replies: list[dict] = []
        self.replied = asyncio.Event()

    def offer(self, item: dict) -> None:
        self.queue.put_nowait(item)

    async def call(self, tool, args=None, **_):
        if tool == "endpoint_inbox_next":
            try:
                return {"item": await asyncio.wait_for(self.queue.get(), timeout=0.2)}
            except asyncio.TimeoutError:
                return {"item": None}
        if tool == "endpoint_inbox_ack":
            self.acks.append(args["message_id"])
            return {"acked": True}
        if tool == "endpoint_reply":
            self.replies.append(args)
            self.replied.set()
            return {"status": "accepted"}
        raise AssertionError(tool)

    async def wait_replies(self, n: int, timeout: float = 30) -> list[dict]:
        async def until():
            while len(self.replies) < n:
                await asyncio.sleep(0.05)
        await asyncio.wait_for(until(), timeout)
        return self.replies


@pytest.fixture
async def relay_env(tmp_path, fake_world):
    settings = Settings(data_dir=tmp_path / "data", deliveries_dir=tmp_path / "deliveries",
                        ledger_dir=tmp_path / "ledger", conversations_dir=tmp_path / "conversations",
                        default_app_module="apps.stub.app", allow_http_world=True, relay_key="k")
    door = FrontDoor(settings, transport="relay")
    relay = FakeRelay()
    loop = RelayLoop(settings, door, [relay, relay], relay)
    task = asyncio.create_task(loop.run())
    yield door, relay, fake_world
    loop.stop()
    await task
    await door.close()


def _order(order_id, world_url):
    return {"order_id": order_id, "run_id": "run-r", "kind": "new_product", "client_name": "Halden Trail",
            "request_text": "returns desk", "virtual_now": "2026-12-13T23:00:00Z",
            "world": {"mcp_url": world_url, "factory_token": FACTORY_TOKEN, "app_token": APP_TOKEN,
                      "webhook_secret": "whsec_x", "inbound_secret": "whsec_y"}}


async def _until_live(door, order_id):
    for _ in range(300):
        st = await door.order_status(order_id)
        if st["state"] in ("live", "failed"):
            return st
        await asyncio.sleep(0.1)
    raise AssertionError("never live")


async def test_health_call_webhook_and_repeats(relay_env):
    door, relay, world = relay_env
    relay.offer({"message_id": "m-health", "kind": "health", "sent_wall_ms": 0})
    replies = await relay.wait_replies(1)
    assert replies[0]["output"]["contract_version"] == "1"

    order = _order("ord-r1", world["mcp_url"])
    relay.offer({"message_id": "m-1", "kind": "call", "tool": "submit_order", "arguments": order})
    await relay.wait_replies(2)
    first = relay.replies[1]["output"]
    assert first["accepted"] is True
    # re-offered (not acked in time): same message_id -> same output, nothing run twice
    relay.offer({"message_id": "m-1", "kind": "call", "tool": "submit_order", "arguments": order})
    await relay.wait_replies(3)
    assert relay.replies[2]["output"] == first
    st = await _until_live(door, "ord-r1")
    assert st["state"] == "live" and st["release"] == "1.0.0"
    builds = [b for b in world["state"]()["builds"] if b["order_id"] == "ord-r1"]
    assert len(builds) == 1 and "webhook_url" not in builds[0]["release"]

    # a JSON-RPC-shaped call item works too
    pid = first["product_id"]
    relay.offer({"message_id": "m-2", "kind": "call", "request": {"method": "tools/call", "params": {
        "name": "deliver", "arguments": {"product_id": pid, "request_id": "rq-1", "kind": "ticket.created",
                                         "virtual_now": "2026-12-14T13:00:00Z",
                                         "payload": {"ticket_id": "T1", "order_id": ""}}}}})
    await relay.wait_replies(4)
    assert relay.replies[3]["output"]["served_by_version"] == "1.0.0"

    # a world webhook is routed to the run's product
    relay.offer({"message_id": "m-3", "kind": "webhook", "run_id": "run-r", "webhook_id": "wh-1",
                 "body": {"type": "refund.settled", "timestamp": "2026-12-14T13:30:00Z",
                          "data": {"refund_id": "rf-1", "order_id": "O1", "amount": 1000, "status": "settled"}}})
    await relay.wait_replies(5)
    assert "status" in relay.replies[4]["output"]

    # errors are replied as {"code"}, and not stored
    relay.offer({"message_id": "m-4", "kind": "call", "tool": "order_status", "arguments": {"order_id": "nope"}})
    await relay.wait_replies(6)
    assert relay.replies[5]["error"]["code"] == "unknown_order"
    assert relay.acks == []   # quick work is replied to directly; only slow work is acked first
    assert "m-health" not in relay.acks   # health is replied at once, without an ack


def test_parsers_and_redaction():
    assert parse_call({"tool": "describe"}) == ("describe", {})
    assert parse_call({"call": {"name": "deliver", "args": {"a": 1}}}) == ("deliver", {"a": 1})
    run_id, wid, ev = parse_webhook({"message_id": "m", "run_id": "r", "event": {"type": "t", "data": {}}})
    assert (run_id, wid, ev["type"]) == ("r", "m", "t")
    red = redact({"world": {"factory_token": "F", "app_token": "A", "mcp_url": "u"}})
    assert red == {"world": {"factory_token": "***", "app_token": "***", "mcp_url": "u"}}
