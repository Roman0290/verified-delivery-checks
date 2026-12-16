"""The item's real deadline reaches the app: it answers before Sim Hours stops waiting."""

import time

from harness import deadline
from harness.traffic import TrafficChannel


def test_deadline_from_a_relay_item(monkeypatch):
    monkeypatch.setattr(deadline, "REPLY_MARGIN_S", 8.0)
    ctx_token = deadline.ANSWER_BY.set(None)
    try:
        assert deadline.app_answer_within() is None and deadline.traffic_wait(50) == 50
        deadline.set_from_item({"deadline_ms": (time.time() + 60) * 1000})
        app = deadline.app_answer_within()
        wait = deadline.traffic_wait(50)
        assert 51 <= app <= 52                 # 60 s less the 8 s reply margin
        assert min(38.0, app) < wait <= 50     # the app answers first (its own 38 s), traffic waits longer
        deadline.set_from_item({"deadline_ms": (time.time() + 20) * 1000})   # a late pickup
        app, wait = deadline.app_answer_within(), deadline.traffic_wait(50)
        assert 11 <= app <= 12 and app < wait <= 16 < 20   # both shrink; still before the deadline
    finally:
        deadline.ANSWER_BY.reset(ctx_token)


class _Store:
    def __init__(self):
        self.saved = None

    def retire_delivery_of_other_product(self, *a): pass
    def get_delivery(self, request_id): return None
    def get_product(self, pid): return {"product_id": pid, "live_version": "1.1.0", "run_id": "r"}
    def save_delivery(self, rec): self.saved = rec; return True


class _Deployer:
    running = {("p", "1.1.0"): type("RV", (), {"url": "http://app"})()}


async def test_traffic_sends_the_answer_time_to_the_app(tmp_path):
    seen = {}

    async def fake_app(url, body):
        seen.update(body)
        return {"status": "handled", "summary": "ok"}
    traffic = TrafficChannel(_Store(), _Deployer(), tmp_path, timeout_s=50)
    traffic._call_app = fake_app
    token = deadline.ANSWER_BY.set(time.time() + 60)
    try:
        r = await traffic.deliver("p", "TK-1", "ticket.created", "2026-12-15T10:00:00Z", {"ticket_id": "TK-1"})
    finally:
        deadline.ANSWER_BY.reset(token)
    assert r["status"] == "handled"
    assert 40 < seen["answer_within_s"] < 60
    await traffic.aclose() if hasattr(traffic, "aclose") else None


class _StoppingDeployer:
    def __init__(self):
        self.running = {("p", "1.0.0"): type("RV", (), {"url": "http://old"})()}
        self.stopped = []

    def stop(self, pid, version):
        self.stopped.append(version)


class _VersionStore(_Store):
    def upsert_version(self, *a, **k): pass


async def test_switch_waits_for_background_work_before_stopping_the_old_version(tmp_path, monkeypatch):
    """After a "deferred" answer the old version keeps working; stopping it then would cut a ticket off."""
    import asyncio
    dep = _StoppingDeployer()
    traffic = TrafficChannel(_VersionStore(), dep, tmp_path, timeout_s=50)
    busy = [2, 1, 0]

    async def fake_busy(pid, version):
        return busy.pop(0) if busy else 0
    traffic._busy = fake_busy
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)
    await traffic.drain_and_stop("p", "1.0.0", max_wait_s=30)
    assert busy == [] and dep.stopped == ["1.0.0"]


_real_sleep = __import__("asyncio").sleep


async def _fast_sleep(s):
    await _real_sleep(0)
