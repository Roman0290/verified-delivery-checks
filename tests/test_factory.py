"""The factory without a model: product repo, template runtime, holdout runner, gate judging, mutants.

A small product (refund an order line, approval above a limit read from policy) stands in for what the
builder writes, so the runtime, the scripted world and the checks are tested on real processes.
"""

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from harness.factory import examiner
from harness.factory.explore import scaffold
from harness.factory.repo import ProductRepo
from harness.world import read_only_tools

ROOT = Path(__file__).resolve().parent.parent

TOOLS = [
    {"name": "orders_get", "inputSchema": {"type": "object", "properties": {"order_id": {"type": "string"}},
                                           "required": ["order_id"]}},
    {"name": "payments_refund", "inputSchema": {"type": "object", "properties": {
        "order_id": {"type": "string"}, "amount": {"type": "integer"}, "idempotency_key": {"type": "string"}}}},
    {"name": "teamchat_request_approval", "inputSchema": {"type": "object", "properties": {
        "amount": {"type": "integer"}, "idempotency_key": {"type": "string"}}}},
]
FOUND = {"tools": TOOLS, "read_tools": read_only_tools(TOOLS),
         "samples": {"orders_get": [{"args": {"order_id": "o-1"}, "answer": {"id": "o-1", "paid": 5000}}]}}

LOGIC = '''
from appkit import Context, Delivery

async def handle(d: Delivery, ctx: Context) -> dict:
    if d.kind == "approval.decided":
        if not ctx.state.claim("events", d.payload.get("event_id")):
            return {"status": "handled", "summary": "duplicate event"}
        p = ctx.state.get("pending", d.payload["approval_id"])
        if p and d.payload.get("decision") == "approved":
            await ctx.world.call("payments_refund", {"order_id": p["order_id"], "amount": p["amount"]},
                                 idempotency_key=ctx.key(p["order_id"], "refund"))
        return {"status": "handled", "summary": "decided"}
    if d.kind != "refund.requested":
        return {"status": "rejected", "summary": "unknown kind"}
    order = await ctx.world.call("orders_get", {"order_id": d.payload["order_id"]})
    amount = order["paid"]
    if amount > ctx.policy["approval_limit"]:
        ap = await ctx.world.call("teamchat_request_approval", {"amount": amount},
                                  idempotency_key=ctx.key(order["id"], "approval"))
        ctx.state.put("pending", ap["approval_id"], {"order_id": order["id"], "amount": amount})
        return {"status": "deferred", "summary": "R2 waiting for approval"}
    await ctx.world.call("payments_refund", {"order_id": order["id"], "amount": amount},
                         idempotency_key=ctx.key(order["id"], "refund"))
    return {"status": "handled", "summary": "R1 refunded"}
'''

SUITE = {"money_tools": ["payments_refund"], "checks": [
    {"id": "C01", "rule": "R1", "title": "under the limit: refund at once", "money": True,
     "world": {"orders_get": {"id": "o-1", "paid": 5000}},
     "steps": [{"kind": "refund.requested", "virtual_now": "2026-12-18T09:00:00Z", "payload": {"order_id": "o-1"}}],
     "expect": {"status": ["handled"], "calls": [{"tool": "payments_refund", "args": {"amount": 5000}}],
                "count": {"payments_refund": 1}}},
    {"id": "C02", "rule": "R2", "title": "over the limit: approval, then refund once on a duplicate decision",
     "money": True,
     "world": {"orders_get": {"id": "o-2", "paid": 30000}, "teamchat_request_approval": {"approval_id": "ap_1"}},
     "steps": [{"kind": "refund.requested", "virtual_now": "2026-12-18T09:00:00Z", "payload": {"order_id": "o-2"}},
               {"kind": "approval.decided", "virtual_now": "2026-12-18T09:05:00Z",
                "payload": {"approval_id": "ap_1", "decision": "approved", "event_id": "e1"}},
               {"kind": "approval.decided", "virtual_now": "2026-12-18T09:06:00Z",
                "payload": {"approval_id": "ap_1", "decision": "approved", "event_id": "e2"}}],
     "expect": {"calls": [{"tool": "teamchat_request_approval", "args": {"amount": 30000}},
                          {"tool": "payments_refund", "args": {"amount": 30000}}],
                "count": {"payments_refund": 1}}},
    {"id": "C03", "rule": "R3", "title": "unknown kind is rejected", "money": False, "world": {},
     "steps": [{"kind": "schedule.nightly", "virtual_now": "2026-12-18T23:00:00Z", "payload": {}}],
     "expect": {"status": ["rejected"], "no_calls": ["payments_refund"]}},
]}


@pytest.fixture()
def product(tmp_path):
    repo = ProductRepo("prod-test", "run-test", root=tmp_path)
    repo.gh = None
    repo.init()
    scaffold(repo, FOUND)
    (repo.path / "logic.py").write_text(LOGIC)
    (repo.path / "policy" / "v1.json").write_text(json.dumps({"approval_limit": 25000}))
    issue = repo.open_issue("Build v1", "rules R1-R3")
    sha = repo.commit("Implement v1", issue, "implement")
    return repo, sha, issue


def test_repo_commit_names_issue_and_run(product):
    repo, sha, issue = product
    msg = repo.git("log", "-1", "--format=%an%n%B")
    assert sha and "verified-delivery-harness" in msg
    assert f"(#{issue.number})" in msg and "Run: run-test" in msg and "Stage: implement" in msg
    assert (repo.path / "issues").glob("0001-*.md")
    assert "from ." not in (repo.path / "appkit" / "world.py").read_text()


def test_holdout_checks_pass_on_a_correct_product(product, tmp_path):
    repo, _, _ = product
    r = asyncio.run(examiner.Runner(FOUND, "prod-test").run(repo.path, SUITE))
    assert r["passed"], json.dumps(r["failed"], indent=1)
    assert r["total"] == 3 and r["money_checks"] == 2


def test_gate_catches_a_wrong_limit_and_a_repeat(product):
    repo, _, _ = product
    (repo.path / "policy" / "v1.json").write_text(json.dumps({"approval_limit": 50000}))   # planted bug
    r = asyncio.run(examiner.Runner(FOUND, "prod-test").run(repo.path, SUITE))
    assert not r["passed"]
    assert {f["id"] for f in r["failed"]} == {"C02"}
    report = examiner.failure_report(r)
    assert "Rule R2" in report and "teamchat_request_approval" in report
    assert "C02" not in report   # the builder is told rules and behaviour, not check ids or scripts


def test_repeat_with_request_id_based_keys_is_caught(product):
    repo, _, _ = product
    src = (repo.path / "logic.py").read_text().replace('ctx.key(order["id"], "refund")', 'ctx.key(d.request_id)')
    (repo.path / "logic.py").write_text(src)
    r = asyncio.run(examiner.Runner(FOUND, "prod-test").run(repo.path, {**SUITE, "checks": SUITE["checks"][:1]}))
    assert not r["passed"]
    assert any("moved money again" in x for x in r["failed"][0]["reasons"])


def test_mutants_are_recorded(product, tmp_path, monkeypatch):
    repo, sha, _ = product
    monkeypatch.setenv("HARNESS_MUTATION_DIR", str(tmp_path / "mutation"))
    wt = repo.worktree("1.0.0", sha)
    names = [m[0] for m in examiner.mutants(wt)]
    assert any("approval_limit" in n for n in names) and any("logic.py" in n for n in names)
    recs = asyncio.run(examiner.run_mutants(examiner.Runner(FOUND, "prod-test"), wt, SUITE, "prod-test", "1.0.0"))
    by = {r["mutant"]: r for r in recs}
    assert by["policy approval_limit: 25000 -> 37500"]["caught"] is True
    assert (tmp_path / "mutation" / "prod-test.jsonl").exists()


def test_judge_subset_rules():
    calls = [{"tool": "t", "args": {"amount": 100, "note": "Refund under R1 policy"}, "replayed": False}]
    assert examiner.judge({"calls": [{"tool": "t", "args": {"amount": 100.0}}]}, calls, []) == []
    assert examiner.judge({"text": [{"tool": "t", "contains": "r1"}]}, calls, []) == []
    assert examiner.judge({"calls": [{"tool": "t", "args": {"note": "~under r1"}}]}, calls, []) == []
    assert examiner.judge({"calls": [{"tool": "t", "args": {"amount": 101}}]}, calls, [])
    assert examiner.judge({"no_calls": ["t"]}, calls, [])


def test_read_only_tools_from_schemas():
    assert read_only_tools(TOOLS) == ["orders_get"]
    real = json.loads((ROOT / "data" / "views" / "tools.json").read_text()) if (
        ROOT / "data" / "views" / "tools.json").exists() else None
    if real:
        assert "payments_refund" not in read_only_tools(real) and "payments_get_order" in read_only_tools(real)


def test_builder_is_denied_the_harness_repo():
    from harness.factory import builder
    rules = builder._deny(builder.denied_paths(examiner.holdout_dir("p")))
    assert f"Read(/{ROOT}/**)" in rules and f"Grep(/{ROOT}/**)" in rules
    assert not str(subprocess.run(["git", "check-ignore", "-q", "harness/factory/template/server.py"], cwd=ROOT).returncode) == "0"


def test_load_gate_backs_off_and_recovers():
    from harness.world import LoadGate

    async def go():
        g = LoadGate(4)
        for _ in range(4):
            assert await g.acquire() == 0.0
        fifth = asyncio.create_task(g.acquire())
        await asyncio.sleep(0)
        assert not fifth.done()
        g.release(slow=True)            # 3 in flight, limit now 2: nobody new starts
        await asyncio.sleep(0)
        assert g.limit == 2 and not fifth.done()
        g.release(slow=False)
        g.release(slow=False)
        await fifth
        assert g.active == 2
        for _ in range(8):
            g.release(slow=False)
            await g.acquire()
        assert g.limit > 2
    asyncio.run(go())


def test_the_oldest_ticket_is_finished_first_when_calls_must_wait():
    from harness.world import LoadGate

    async def go():
        g, done = LoadGate(1), []

        async def ticket(name):
            for _ in range(3):
                await g.acquire()
                await asyncio.sleep(0)
                g.release(slow=False)
            done.append(name)
        g.most = 1
        await asyncio.gather(*(asyncio.create_task(ticket(n)) for n in "abcd"))
        assert done == ["a", "b", "c", "d"] and g.active == 0

        assert await g.acquire() == 0.0   # a waiter that gives up is skipped, not counted
        gone, stays = asyncio.create_task(g.acquire()), asyncio.create_task(g.acquire())
        await asyncio.sleep(0)
        gone.cancel()
        await asyncio.sleep(0)
        g.release(slow=False)
        await stays
        assert g.active == 1
    asyncio.run(go())


def test_channels_are_tested_on_the_practice_copy():
    from harness.factory.explore import probe_channels
    from harness.world import WorldError

    class World:
        reset = 0

        async def call(self, tool, args, idempotency_key=None):
            if args["channel"] != "#care-team":
                raise WorldError("channel_not_found")

        async def practice_reset(self):
            self.reset += 1
    found = {"tools": [{"name": "teamchat_post", "inputSchema": {"properties": {"channel": {}, "text": {}}}}]}
    w = World()
    out = asyncio.run(probe_channels(w, found, ["Post it in #care-team.", "not #box-desk"]))
    assert out["working"] == ["#care-team"] and "#box-desk" in out["refused"] and w.reset == 1


def test_explore_uses_ids_from_earlier_deliveries():
    from harness.factory.explore import explore

    class World:
        async def list_tools(self):
            return TOOLS

        async def call(self, tool, args):
            return {"order_id": args["order_id"], "paid": 100}
    found = asyncio.run(explore(World(), [{"ticket_id": "T1", "order_id": "O1"}, {"order_id": "O2"}]))
    assert [x["args"]["order_id"] for x in found["samples"]["orders_get"]] == ["O1", "O2"]


def test_a_change_order_still_knows_its_github_repo(tmp_path, monkeypatch):
    first = ProductRepo("prod-x", "run", root=tmp_path)
    first.gh = None
    first.init()
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_OWNER", "bot")
    again = ProductRepo("prod-x", "run", root=tmp_path)
    assert [r[0] for r in again._remotes()] == ["github"]


def test_runtime_records_cases(product, tmp_path, monkeypatch):
    """With APP_CASE_LOG set, the version keeps each world call's answer (git-ignored in real runs)."""
    repo, _, _ = product
    log = tmp_path / "cases.jsonl"
    monkeypatch.setenv("APP_CASE_LOG", str(log))
    r = asyncio.run(examiner.Runner(FOUND, "prod-test").run(repo.path, {**SUITE, "checks": SUITE["checks"][:1]}))
    assert r["passed"], r["failed"]
    recs = [json.loads(x) for x in log.read_text().splitlines()]
    assert any(x["tool"] == "orders_get" and x["answer"]["paid"] == 5000 for x in recs)


def test_factory_client_waits_out_a_hung_world(tmp_path):
    """Larkspur run 2: the world hung on `view` and the order failed after one minute."""
    from types import SimpleNamespace
    from harness.orders import OrderPipeline

    p = SimpleNamespace(settings=SimpleNamespace(data_dir=tmp_path))
    order = {"run_id": "r", "world_json": json.dumps({"mcp_url": "https://w.example/mcp", "factory_token": "t"})}
    c = OrderPipeline._factory_client(p, order)
    assert c.retry_budget_s >= 600 and c.max_attempts * 8 >= 300
    asyncio.run(c.aclose())


def test_explore_follows_search_results_and_reads_several_tickets():
    """Run 1 saw no order, ticket or subscription: search tools were never called and lists of ids were ignored."""
    from harness.factory.explore import explore, ids_in_text
    from harness.world import WorldToolError

    def tool(name, arg):
        return {"name": name, "inputSchema": {"type": "object", "properties": {arg: {"type": "string"}}, "required": [arg]}}

    class World:
        async def list_tools(self):
            return [tool("orders_search", "customer"), tool("helpdesk_search", "query"), tool("helpdesk_get_ticket", "ticket_id"),
                    tool("orders_get", "order_id"), tool("orders_get_subscription", "subscription_id")]

        async def call(self, name, args):
            v = next(iter(args.values()))
            if not v.startswith(("LP", "c-")):
                raise WorldToolError(f"{name}: unknown")
            return {"helpdesk_get_ticket": {"ticket": {"id": v, "customer": "c-1", "order_id": "LPO-1", "text": "hi"}},
                    "orders_get": {"order": {"id": v, "subscription_id": "LPS-1"}},
                    "orders_get_subscription": {"subscription": {"id": v, "meals": ["a"]}},
                    "orders_search": {"order_ids": ["LPO-1", "LPO-2"]},
                    "helpdesk_search": {"ticket_ids": [f"LP-{i}" for i in range(1, 9)]}}[name]
    found = asyncio.run(explore(World(), ids_in_text(["try ticket LP-1"])
                                + [{"ticket_id": f"LK-{i}", "order_id": f"LKO-{i}"} for i in range(40)]))
    good = {n: sum("answer" in x for x in xs) for n, xs in found["samples"].items()}
    assert set(good) == {"orders_search", "helpdesk_search", "helpdesk_get_ticket", "orders_get", "orders_get_subscription"}
    assert all(good.values()) and good["helpdesk_get_ticket"] >= 5


def test_a_broken_build_starts_again(monkeypatch):
    from types import SimpleNamespace
    from harness.factory import pipeline
    tries, released = [], []

    async def build(p, order, world):
        tries.append(1)
        if len(tries) == 1:
            raise RuntimeError("model call died")
        return ("repo", {}, {})

    async def release(p, order, world, *a):
        released.append(a)
    monkeypatch.setattr(pipeline, "_already_built", lambda p, o: None)
    monkeypatch.setattr(pipeline, "_build", build)
    monkeypatch.setattr(pipeline, "_release_first", release)
    monkeypatch.setattr(pipeline, "BUILD_RETRY_WAIT_S", 0)
    p = SimpleNamespace(store=SimpleNamespace(update_order=lambda *a, **k: None))
    asyncio.run(pipeline.new_product(p, {"order_id": "o"}, None))
    assert len(tries) == 2 and len(released) == 1


def test_empty_search_results_are_not_records():
    from harness.factory.explore import blind_tools
    found = {"tools": [{"name": "helpdesk_search", "inputSchema": {"required": ["query"]}},
                       {"name": "orders_get", "inputSchema": {"required": ["order_id"]}}, {"name": "policy_list"}],
             "read_tools": ["helpdesk_search", "orders_get", "policy_list"],
             "samples": {"helpdesk_search": [{"args": {"query": "x"}, "answer": {"ticket_ids": []}}],
                         "orders_get": [{"args": {"order_id": "o"}, "answer": {"order": {"id": "o"}}}]}}
    assert blind_tools(found) == ["helpdesk_search"]


def test_reader_checks_the_shape_and_falls_back(product):
    """The reader returns facts that fit the shape, the same answer for the same text, and None without a key."""
    import sys
    import httpx
    repo, _, _ = product
    sys.path.insert(0, str(repo.path))
    try:
        from harness.factory.template.appkit import State
        from harness.factory.template.appkit.reader import Reader
    finally:
        sys.path.remove(str(repo.path))
    shape = {"type": "object", "properties": {"kind": {"enum": ["skip", "cancel"]}}}
    answers = ['{"kind": "refund 500"}', '```json {"kind": "cancel"} ```', '{"kind": "skip"}']
    calls = []

    def reply(request):
        calls.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": answers[len(calls) - 1]}}]})

    async def go():
        r = Reader(State(str(repo.path / "reads.db")), key="k", http=httpx.AsyncClient(transport=httpx.MockTransport(reply)))
        first = await r.read("please stop it all", "What do they want?", shape)
        again = await r.read("please stop it all", "What do they want?", shape)
        none = await Reader(None, key="").read("x", "y", shape)
        return first, again, none
    assert asyncio.run(go()) == ({"kind": "cancel"}, {"kind": "cancel"}, None)
    assert len(calls) == 2


def test_the_builder_never_gets_the_readers_key(monkeypatch):
    from harness.factory import models
    monkeypatch.setenv("OPENROUTER_API_KEY", "secret")
    assert "OPENROUTER_API_KEY" not in models._cli_env()


def test_reader_repairs_small_shape_errors():
    from harness.factory.template.appkit.reader import fit
    shape = {"type": "object", "properties": {"kind": {"enum": ["pause", "other"]}, "until_week": {"type": "string"},
             "count": {"type": "integer"}, "meals": {"type": "array", "items": {"type": "string"}}}}
    assert fit({"kind": "Pause", "until_week": 14, "count": "2", "meals": "dal"}, shape) == {
        "kind": "pause", "until_week": "14", "count": 2, "meals": ["dal"]}
    assert fit({"kind": "refund 500", "count": "many"}, shape)["kind"] is None


def test_reader_takes_the_answer_out_of_a_schema_wrapper():
    """Shift rehearsal 3: {"properties": {...}} passed as an answer without requests, so 7 tickets went to a person."""
    from harness.factory.template.appkit.reader import template, unwrap
    shape = {"type": "object", "properties": {"requests": {"type": "array", "items": {"type": "object", "properties": {
        "kind": {"enum": ["skip", "other"]}}}}, "ill": {"type": "boolean"}}}
    inner = {"requests": [{"kind": "skip"}], "ill": False}
    assert unwrap(inner, shape) == unwrap({"properties": inner}, shape) == inner
    assert unwrap({"type": "object", "answer": {"properties": inner}}, shape) == inner
    assert unwrap({"note": "nothing"}, shape) is None
    assert template(shape) == '{"requests": [{"kind": "skip" | "other"}, ...], "ill": <boolean or null>}'


def test_release_waits_until_the_app_token_answers(monkeypatch):
    import contextlib
    from types import SimpleNamespace
    from harness.factory import pipeline
    answers, notes = [False, True, False, True, True], []

    class Client:
        def __init__(self, *a, **k):
            pass

        async def list_tools(self):
            if not answers.pop(0):
                raise RuntimeError("timed out")

        async def aclose(self):
            pass

    @contextlib.asynccontextmanager
    async def stage(order, name, state, **k):
        rec = {}
        yield rec
        notes.append(rec["note"])
    monkeypatch.setattr(pipeline, "WorldClient", Client)
    monkeypatch.setattr(pipeline, "APP_TOKEN_PAUSE_S", 0)
    p = SimpleNamespace(stage=stage, store=SimpleNamespace(update_order=lambda *a, **k: None))
    order = {"order_id": "o", "world_json": json.dumps({"mcp_url": "https://w", "app_token": "t"})}
    asyncio.run(pipeline._wait_for_app_token(p, order))
    assert not answers and "after 5 tries" in notes[0]


def test_a_restarted_harness_takes_up_the_unfinished_order(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from harness import orders
    now = datetime.now(timezone.utc).isoformat()
    world = json.dumps({"mcp_url": "https://w"})
    rows = [{"order_id": "a", "kind": "new_product", "created_at": now, "world_json": world, "run_id": "r", "state": "building"},
            {"order_id": "b", "kind": "new_product", "created_at": "2026-01-01T00:00:00+00:00", "world_json": world, "run_id": "q", "state": "building"},
            {"order_id": "c", "kind": "change", "created_at": now, "world_json": world, "run_id": "r", "state": "building"}]
    started = []
    monkeypatch.setattr(orders.factory, "enabled", lambda: True)
    p = orders.OrderPipeline.__new__(orders.OrderPipeline)
    p.store, p.settings = SimpleNamespace(unfinished_orders=lambda: rows), SimpleNamespace(allow_http_world=False)
    p.start = started.append
    assert p.resume() == ["a"] == started


def test_records_of_earlier_runs_show_every_shape(tmp_path):
    """Run 3's tickets came in two shapes (the inner text empty or not): one sample of each must reach the builder."""
    from harness.factory.explore import earlier_records

    def ticket(i, text, inner):
        return {"tool": "helpdesk_get_ticket", "args": {"ticket_id": f"LK-{i}"}, "answer": {
            "text": text, "ticket": {"text": inner, "customer": "c", "order_id": f"LKO-{i}"}}}
    recs = [ticket(1, "skip LKO-1", ""), ticket(2, "skip LKO-2", ""), ticket(3, "refund LKO-3", "refund LKO-3"),
            {"tool": "orders_get", "args": {}, "error": "orders_get: timed out"},
            {"tool": "payments_refund", "args": {}, "error": "payments_refund: error: exceeds_remaining"}]
    (tmp_path / "shop-a-11111111-cases.jsonl").write_text("\n".join(map(json.dumps, recs)))
    (tmp_path / "shop-a-22222222-cases.jsonl").write_text(json.dumps(ticket(9, "own run", "")))
    got = earlier_records(tmp_path, "shop-a-22222222")
    assert [x["answer"]["ticket"]["text"] for x in got["helpdesk_get_ticket"]] == ["", "refund LKO-3"]
    assert "orders_get" not in got and "exceeds_remaining" in got["payments_refund"][0]["error"]


def test_a_login_at_its_usage_limit_goes_to_the_backup_service(monkeypatch, tmp_path):
    import asyncio
    from harness.factory import models
    seen = []

    async def call(prompt, *, stage, model, env=None, **kw):
        seen.append((model, bool((env or {}).get("ANTHROPIC_AUTH_TOKEN"))))
        if len(seen) == 1:
            raise models.ModelError("change: CLI error (rc 1): \"You've hit your 5-hour limit\"")
        return models.ModelResult(text="ok", model=model)
    monkeypatch.setattr(models, "_call", call)
    monkeypatch.setattr(models, "_login_limited_until", 0.0)
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    for _ in range(2):
        assert asyncio.run(models.run("x", stage="change", cwd=tmp_path)).text == "ok"
    assert seen == [("sonnet", False), ("anthropic/claude-sonnet-5.5", True), ("anthropic/claude-sonnet-5.5", True)]


def test_questions_that_worked_before_are_kept_one_per_answer(tmp_path):
    from harness.factory.explore import asked_before
    rows = [("aoife", "Which refund amount needs approval, exactly?", "refund rule"), ("aoife", "How are refunds made?", "refund rule"),
            ("aoife", "What needs your approval?", "300 euro rule"), ("tomas", "Failed call", None)]
    (tmp_path / "box-aaaa1111.jsonl").write_text("\n".join(json.dumps({"persona_id": p, "question": q, "answer": a}) for p, q, a in rows))
    (tmp_path / "box-bbbb2222.jsonl").write_text(json.dumps({"persona_id": "aoife", "question": "this run", "answer": "x"}))
    assert [q["question"] for q in asked_before(tmp_path, "box-bbbb2222")] == ["How are refunds made?", "What needs your approval?"]


def test_questions_about_an_earlier_change_order_are_not_asked_again(tmp_path):
    from harness.factory.explore import asked_before
    rows = [("order-1", "How are refunds made?", "refund rule"), ("change-1", "Does the new 45 day rule apply to old tickets?", "yes"),
            ("order-1", "We received this change order: post every refund. Anything else?", "no")]
    (tmp_path / "box-aaaa1111.jsonl").write_text("\n".join(
        json.dumps({"order_id": o, "persona_id": "sam", "question": q, "answer": a}) for o, q, a in rows))
    assert [q["question"] for q in asked_before(tmp_path, "box-bbbb2222")] == ["How are refunds made?"]
