"""End-to-end test of the front door, run as a real server process, called the way Sim Hours calls it."""

import json
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from harness.signing import sign  # noqa: E402
from scripts.call import FrontDoorClient  # noqa: E402

SECRET = "whsec_dGVzdC1zZWNyZXQtMTIzNDU2"
WORLD = {"mcp_url": "https://world.invalid/mcp", "factory_token": "FACTORY-TOKEN-7f3a", "app_token": "APP-TOKEN-91c2", "expires_at": "x"}


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory, fake_world):
    WORLD["mcp_url"] = fake_world["mcp_url"]
    tmp = tmp_path_factory.mktemp("harness")
    port = _port()
    env = {**os.environ, "SIMHOURS_SIGNING_SECRET": SECRET, "PORT": str(port), "HARNESS_ALLOW_HTTP_WORLD": "1",
           "HARNESS_DATA_DIR": str(tmp / "data"), "HARNESS_DELIVERIES_DIR": str(tmp / "deliveries"),
           "HARNESS_LEDGER_DIR": str(tmp / "ledger"), "HARNESS_CONVERSATIONS_DIR": str(tmp / "conversations"),
           "HARNESS_APP_MODULE": "apps.stub.app"}
    proc = subprocess.Popen([sys.executable, "-m", "harness.server"], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{base}/health").status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.fail("server did not start")
    yield {"base": base, "tmp": tmp}
    proc.terminate()
    proc.wait(timeout=10)


@pytest.fixture
def client(server):
    return FrontDoorClient(f"{server['base']}/mcp", SECRET)


def _wait_state(client, order_id, want="live", timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = client.call("order_status", {"order_id": order_id})
        if st["state"] in (want, "failed"):
            return st
        time.sleep(0.2)
    pytest.fail(f"order {order_id} never reached {want}")


def _order(order_id, kind="new_product", product_id=None):
    o = {"order_id": order_id, "run_id": "run-1", "kind": kind, "client_name": "Halden Trail",
         "request_text": "refund desk", "world": WORLD, "virtual_now": "2026-12-14T09:00:00Z"}
    if product_id:
        o["product_id"] = product_id
    return o


def test_unsigned_badly_signed_and_stale_calls_are_refused(server):
    body = b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
    url = f"{server['base']}/mcp"
    r = httpx.post(url, content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == 401
    bad = {**sign(SECRET, "m1", body), "webhook-signature": "v1,AAAA"}
    assert httpx.post(url, content=body, headers={"Content-Type": "application/json", **bad}).status_code == 401
    stale = sign(SECRET, "m2", body, t=int(time.time()) - 301)
    assert httpx.post(url, content=body, headers={"Content-Type": "application/json", **stale}).status_code == 401


def test_describe(client):
    assert set(client.list_tools()) >= {"describe", "submit_order", "order_status", "deliver"}
    d = client.call("describe")
    assert d["contract_version"] == "1"
    assert {"name", "version", "harnesses", "models"} <= d.keys()


def test_same_webhook_id_retry_gets_the_first_result(client):
    # A Sim Hours retry: same webhook-id and body, new timestamp and signature. Not refused,
    # not run twice: the first answer comes back (here even though the order has moved on).
    order = _order("ord-retry")
    first = client.call("submit_order", order, webhook_id="msg_retry_1", rpc_id=9001)
    time.sleep(1.1)   # a new timestamp, so a new signature
    again = client.call("submit_order", order, webhook_id="msg_retry_1", rpc_id=9001)
    assert again == first and first["message"] == "new_product order accepted"
    # The same order under a new webhook-id: one order, and exactly the same answer.
    assert client.call("submit_order", order) == first
    _wait_state(client, "ord-retry")


def test_full_path_with_idempotency_and_blue_green(client, server, fake_world):
    # submit_order twice -> one order, one product
    a = client.call("submit_order", _order("ord-1"))
    b = client.call("submit_order", _order("ord-1"))
    assert a["accepted"] and a == b
    pid = a["product_id"]
    st = _wait_state(client, "ord-1")
    assert st["state"] == "live" and st["release"] == "1.0.0"
    builds = fake_world["state"]()["builds"]
    builds = [b for b in builds if b["order_id"] == "ord-1"]
    assert len(builds) == 1  # marked complete once, despite two submits
    assert builds[0]["release"]["version"] == "1.0.0"
    assert builds[0]["release"]["product_id"] == pid
    assert "webhook_url" not in builds[0]["release"] and "endpoints" not in builds[0]["release"]

    # discovery asked every person, each question logged with its answer
    convo = [json.loads(x) for x in (server["tmp"] / "conversations" / f"{pid}.jsonl").read_text().splitlines()]
    mine = [c for c in convo if c["order_id"] == "ord-1"]
    assert {c["persona_id"] for c in mine} == {"rosa", "tomas", "ivy", "sam"}
    assert all(c["answer"] and not c["error"] and len(c["question"]) <= 500 for c in mine)

    # deliver, then the same request_id again -> identical answer
    req = {"product_id": pid, "request_id": "req-1", "kind": "ticket.created",
           "virtual_now": "2026-12-14T09:01:00Z", "payload": {"ticket_id": "T1"}}
    first = client.call("deliver", req)
    assert first["served_by_version"] == "1.0.0" and first["status"] in ("handled", "deferred", "rejected")
    assert client.call("deliver", req) == first

    # concurrent duplicates of a new request_id -> one stored answer
    req2 = {**req, "request_id": "req-2"}
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda _: FrontDoorClient(f"{server['base']}/mcp", SECRET).call("deliver", req2),
                                range(4)))
    assert all(x == answers[0] for x in answers)

    # change order -> v2 beside v1, switch; new requests go to v2, old answers unchanged
    client.call("submit_order", _order("ord-2", kind="change", product_id=pid))
    st = _wait_state(client, "ord-2")
    assert st["release"] == "1.1.0"
    assert [(c["order_id"], c["version"]) for c in fake_world["state"]()["changes"]] == [("ord-2", "1.1.0")]
    assert client.call("deliver", {**req, "request_id": "req-3"})["served_by_version"] == "1.1.0"
    assert client.call("deliver", req) == first

    # committed records exist and carry no secrets
    lines = (server["tmp"] / "deliveries" / "run-1.jsonl").read_text().splitlines()
    recs = [json.loads(x) for x in lines]
    assert [r["request_id"] for r in recs] == ["req-1", "req-2", "req-3"]
    assert [r["served_by_version"] for r in recs] == ["1.0.0", "1.0.0", "1.1.0"]
    ledger = (server["tmp"] / "ledger" / f"{pid}.jsonl").read_text()
    assert '"stage": "deploy"' in ledger
    convo_text = (server["tmp"] / "conversations" / f"{pid}.jsonl").read_text()
    for text in ("\n".join(lines), ledger, convo_text):
        assert WORLD["factory_token"] not in text and WORLD["app_token"] not in text


def test_change_for_unknown_product_is_refused(client):
    with pytest.raises(RuntimeError, match="existing product"):
        client.call("submit_order", _order("ord-x", kind="change", product_id="nope"))


def test_deliver_to_unknown_product_errors_and_is_not_cached(client):
    req = {"product_id": "nope", "request_id": "req-unknown", "kind": "ticket.created",
           "virtual_now": "2026-12-14T09:01:00Z", "payload": {}}
    for _ in range(2):
        with pytest.raises(RuntimeError, match="unknown product_id"):
            client.call("deliver", req)


def test_a_new_run_reusing_an_order_id_gets_a_new_product(client, fake_world):
    # Seen on Halden attempt 2: every run sends order_id "halden-order-1". Within one run a repeat is
    # the same order; a new run with the same order_id is a new order with its own product and build.
    first = client.call("submit_order", {**_order("same-id"), "run_id": "run-A"})
    _wait_state(client, "same-id")
    second = client.call("submit_order", {**_order("same-id"), "run_id": "run-B"})
    assert second["accepted"] and second["product_id"] != first["product_id"]
    assert client.call("submit_order", {**_order("same-id"), "run_id": "run-B"}) == second   # repeat in run B
    st = _wait_state(client, "same-id")
    assert st["state"] == "live" and st["release"] == "1.0.0"
    builds = [b for b in fake_world["state"]()["builds"] if b["order_id"] == "same-id"]
    assert [b["release"]["product_id"] for b in builds] == [first["product_id"], second["product_id"]]

    # the same ticket id in the new run is a new request, not run A's stored answer
    req = {"request_id": "TK-1", "kind": "ticket.created", "virtual_now": "2026-12-14T09:01:00Z",
           "payload": {"ticket_id": "T1"}}
    a = client.call("deliver", {**req, "product_id": first["product_id"]})
    b = client.call("deliver", {**req, "product_id": second["product_id"]})
    assert a["request_id"] == b["request_id"] == "TK-1" and b["served_by_version"] == "1.0.0"


def test_world_webhook_over_https_is_checked_with_the_runs_secret(client, server):
    """POST /webhooks/<run_id>: signed with world.webhook_secret (not the front door's), passed to the live
    version; a wrong signature is refused, an unknown run is 404, a repeat webhook-id gets the first answer."""
    hook_secret = "whsec_d29ybGQtd2ViaG9vay1zZWNyZXQ="
    order = {**_order("ord-hook"), "run_id": "run-hook", "world": {**WORLD, "webhook_secret": hook_secret}}
    client.call("submit_order", order)
    _wait_state(client, "ord-hook")
    body = json.dumps({"type": "approval.decided", "timestamp": "2026-12-14T10:00:00Z",
                       "data": {"approval_id": "ap_1", "decision": "approved"}}).encode()
    url = f"{server['base']}/webhooks/run-hook"
    h = {"Content-Type": "application/json", **sign(hook_secret, "evt_1", body)}
    first = httpx.post(url, content=body, headers=h)
    assert first.status_code == 200, first.text
    assert httpx.post(url, content=body, headers=h).json() == first.json()
    bad = {"Content-Type": "application/json", **sign(SECRET, "evt_2", body)}
    assert httpx.post(url, content=body, headers=bad).status_code == 401
    assert httpx.post(f"{server['base']}/webhooks/no-such-run", content=body, headers=h).status_code == 404
