import json

import pytest

from harness.world import WorldClient, WorldError, WorldToolError, idem_key
from tests.conftest import FACTORY_TOKEN


def client(fake_world, tmp_path, token=FACTORY_TOKEN, **kw):
    return WorldClient(fake_world["mcp_url"], token, label="factory", call_log=tmp_path / "calls.jsonl",
                       retry_budget_s=20, **kw)


async def test_view_over_sse_session(fake_world, tmp_path):
    w = client(fake_world, tmp_path)
    try:
        v = await w.view()
        assert v["people"][0]["id"] == "rosa"
        assert w._session_id  # the fake world is stateful: a session was opened and reused
        assert (await w.view())["virtual_now"]
    finally:
        await w.aclose()


async def test_changing_call_without_key_is_refused_locally(fake_world, tmp_path):
    w = client(fake_world, tmp_path)
    try:
        with pytest.raises(ValueError, match="idempotency_key"):
            await w.call("payments_refund", {"order_id": "o1", "line_id": "l1", "amount_cents": 100})
        assert fake_world["state"]()["refund_calls"] == 0
    finally:
        await w.aclose()


async def test_503_is_retried_then_succeeds(fake_world, tmp_path):
    w = client(fake_world, tmp_path)
    try:
        t = await w.call("helpdesk_get_ticket", {"ticket_id": "T1"})
        assert t["ticket_id"] == "T1"
        log = [json.loads(x) for x in (tmp_path / "calls.jsonl").read_text().splitlines()]
        outcomes = [r["outcome"] for r in log if r["tool"] == "helpdesk_get_ticket"]
        assert outcomes == ["retry", "retry", "ok"]
    finally:
        await w.aclose()


async def test_same_key_refunds_once(fake_world, tmp_path):
    w = client(fake_world, tmp_path)
    try:
        key = idem_key("refund", "ticket-9", "line-1")
        args = {"order_id": "o9", "line_id": "line-1", "amount_cents": 17200}
        a = await w.call("payments_refund", args, idempotency_key=key)
        b = await w.call("payments_refund", args, idempotency_key=key)
        assert a == b
        assert sum(1 for r in fake_world["state"]()["refunds"].values() if r["order_id"] == "o9") == 1
    finally:
        await w.aclose()


def test_idem_key_is_stable_and_distinct():
    assert idem_key("refund", "T1", "L1") == idem_key("refund", "T1", "L1")
    assert idem_key("refund", "T1", "L1") != idem_key("refund", "T1", "L2")
    assert idem_key("refund", "T1", "L1") != idem_key("credit", "T1", "L1")


async def test_ask_person_is_logged_to_conversations(fake_world, tmp_path):
    w = client(fake_world, tmp_path)
    try:
        ans = await w.ask_person("rosa", "What does success look like?", conversations_dir=tmp_path / "conv",
                                 product_id="p1", order_id="o1", run_id="r1", purpose="success metric")
        assert "rosa says" in ans
        rec = json.loads((tmp_path / "conv" / "p1.jsonl").read_text())
        assert rec["persona_id"] == "rosa" and rec["answer"] == ans and rec["purpose"] == "success metric"
    finally:
        await w.aclose()


async def test_bad_token_fails_fast_without_retry(fake_world, tmp_path):
    w = client(fake_world, tmp_path, token="wrong")
    try:
        with pytest.raises(WorldError, match="401"):
            await w.view()
    finally:
        await w.aclose()


async def test_unknown_tool_is_not_retried(fake_world, tmp_path):
    w = client(fake_world, tmp_path)
    try:
        with pytest.raises(WorldToolError):
            await w.call("no_such_tool", {"x": 1}, idempotency_key="k")
        log = [json.loads(x) for x in (tmp_path / "calls.jsonl").read_text().splitlines()]
        assert [r["outcome"] for r in log if r["tool"] == "no_such_tool"] == ["error"]
    finally:
        await w.aclose()


async def test_list_tools(fake_world, tmp_path):
    w = client(fake_world, tmp_path)
    try:
        names = {t["name"] for t in await w.list_tools()}
        assert {"view", "ask_person", "mark_build_complete", "payments_refund"} <= names
    finally:
        await w.aclose()


# ---- the Sim Hours result envelope (seen in the first Halden run) ----------------------------
def test_envelope_is_unwrapped_to_the_response():
    import json as _json
    from harness.world import WorldToolError, _tool_value
    ok = {"ok": True, "data": {"status": "ok", "replayed": False, "response": {"ticket_id": "TK-1"},
                               "tool": "helpdesk_get_ticket"}, "error": None, "grade": None}
    assert _tool_value("helpdesk_get_ticket", {"content": [{"type": "text", "text": _json.dumps(ok)}]}) == {"ticket_id": "TK-1"}
    view = {"ok": True, "data": {"run": {}, "personas": [{"id": "rosa"}]}}
    assert _tool_value("view", {"structuredContent": view})["personas"] == [{"id": "rosa"}]
    err = {"ok": True, "data": {"status": "error", "replayed": False, "response": {"error": "order_unknown"},
                                "tool": "payments_get_order"}, "error": None, "grade": None}
    with pytest.raises(WorldToolError, match="order_unknown"):
        _tool_value("payments_get_order", {"structuredContent": err})
    # relay answers are not enveloped and pass through unchanged
    assert _tool_value("endpoint_inbox_next", {"structuredContent": {"item": None}}) == {"item": None}
