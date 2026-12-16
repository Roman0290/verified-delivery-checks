"""The optional pause between discovery and deploy (HOLD_BEFORE_DEPLOY=1)."""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from harness.hold import answers_markdown, clear_go, code_is_committed, wait_for_go
from tests.conftest import APP_TOKEN, FACTORY_TOKEN, ROOT, free_port
from scripts.call import FrontDoorClient

SECRET = "whsec_dGVzdC1zZWNyZXQtMTIzNDU2"


# ---- the wait ---------------------------------------------------------------------------------

async def test_go_file_releases_the_hold_and_is_used_up(tmp_path):
    go = tmp_path / "release-go"
    task = asyncio.create_task(wait_for_go(go, max_s=10, poll_s=0.02, is_committed=lambda: True))
    await asyncio.sleep(0.1)
    assert not task.done(), "went on without a go"
    go.touch()
    h = await asyncio.wait_for(task, 2)
    assert h["outcome"] == "go" and h["committed"] and not go.exists()


async def test_go_waits_while_code_is_uncommitted(tmp_path):
    go = tmp_path / "release-go"
    committed = {"now": False}
    go.touch()
    task = asyncio.create_task(wait_for_go(go, max_s=10, poll_s=0.02, is_committed=lambda: committed["now"]))
    await asyncio.sleep(0.15)
    assert not task.done(), "deployed uncommitted code"
    committed["now"] = True
    h = await asyncio.wait_for(task, 2)
    assert h["outcome"] == "go"


async def test_no_go_deploys_anyway_after_the_limit(tmp_path):
    h = await wait_for_go(tmp_path / "release-go", max_s=0.1, poll_s=0.02, is_committed=lambda: True)
    assert h["outcome"] == "timeout"


def test_a_go_file_left_from_an_earlier_run_is_cleared(tmp_path):
    go = tmp_path / "release-go"
    go.touch()
    clear_go(go)
    assert not go.exists()


def test_only_code_counts_as_uncommitted(tmp_path):
    """Records the harness writes during the run (conversations/, ledger/) must not block the go."""
    def git(*a):
        subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)
    git("init", "-q")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "start")
    (tmp_path / "apps").mkdir()
    (tmp_path / "conversations").mkdir()
    (tmp_path / "conversations" / "p.jsonl").write_text("{}\n")
    assert code_is_committed(tmp_path)
    (tmp_path / "apps" / "policy.py").write_text("LIMIT = 1\n")
    assert not code_is_committed(tmp_path)


def test_answers_page_groups_by_person_and_shows_failures():
    found = {"asked": 2, "answered": 1, "skipped": 0, "answers": [
        {"persona_id": "tomas", "purpose": "R10 approval amount", "question": "Q1?", "answer": "Above $200."},
        {"persona_id": "sam", "purpose": "service outages", "question": "Q2?", "error": "timed out"}]}
    md = answers_markdown(found, {"order_id": "o1"}, go_file=Path("data/release-go"))
    assert "## tomas" in md and "> Above $200." in md and "[R10 approval amount]" in md
    assert "## sam" in md and "no answer: timed out" in md and "touch data/release-go" in md


# ---- end to end: the real harness process, the fake world -----------------------------------

@pytest.fixture(scope="module")
def held_server(tmp_path_factory, fake_world):
    tmp = tmp_path_factory.mktemp("held")
    port = free_port()
    env = {**os.environ, "SIMHOURS_SIGNING_SECRET": SECRET, "PORT": str(port), "HARNESS_ALLOW_HTTP_WORLD": "1",
           "HARNESS_DATA_DIR": str(tmp / "data"), "HARNESS_DELIVERIES_DIR": str(tmp / "deliveries"),
           "HARNESS_LEDGER_DIR": str(tmp / "ledger"), "HARNESS_CONVERSATIONS_DIR": str(tmp / "conversations"),
           "HARNESS_APP_MODULE": "apps.stub.app",
           "HOLD_BEFORE_DEPLOY": "1", "HOLD_MAX_S": "4", "HOLD_POLL_S": "0.1"}
    (tmp / "data").mkdir()
    (tmp / "data" / "release-go").touch()   # left from an earlier run: must not skip the pause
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
    yield {"client": FrontDoorClient(f"{base}/mcp", SECRET), "tmp": tmp}
    proc.terminate()
    proc.wait(timeout=10)


def test_order_stops_before_deploy_with_the_answers_written(held_server, fake_world):
    c, tmp = held_server["client"], held_server["tmp"]
    world = {"mcp_url": fake_world["mcp_url"], "factory_token": FACTORY_TOKEN, "app_token": APP_TOKEN,
             "expires_at": "x"}
    c.call("submit_order", {"order_id": "ord-hold", "run_id": "run-h", "kind": "new_product",
                            "client_name": "Halden Trail", "request_text": "refund desk", "world": world,
                            "virtual_now": "2026-12-14T09:00:00Z"})
    page = tmp / "data" / "discovery" / "ord-hold.md"
    deadline = time.time() + 15
    while not page.exists() and time.time() < deadline:
        time.sleep(0.1)
    assert page.exists(), "no answers page"
    assert "## rosa" in page.read_text()
    st = c.call("order_status", {"order_id": "ord-hold"})
    assert st["state"] != "live", "deployed during the pause"
    assert not fake_world["state"]()["builds"] or all(b["order_id"] != "ord-hold"
                                                     for b in fake_world["state"]()["builds"])
    deadline = time.time() + 20   # HOLD_MAX_S=4: goes on by itself
    while time.time() < deadline:
        st = c.call("order_status", {"order_id": "ord-hold"})
        if st["state"] in ("live", "failed"):
            break
        time.sleep(0.2)
    assert st["state"] == "live", st
    ledger = "".join(p.read_text() for p in (tmp / "ledger").glob("*.jsonl"))
    assert '"stage": "hold"' in ledger and "paused for a person to apply discovery: timeout" in ledger
