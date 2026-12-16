"""When world services hang, the app still answers in time ("deferred") and finishes in the
background; a repeat of the same request_id joins that work instead of acting again."""

import asyncio

import httpx
import pytest

from apps.refund_desk import app as app_mod


class NoMemory:
    """Fakes below test timing only: they remember no answers (the real desk does, see the end)."""

    def sent_reply(self, kind, payload):
        return None

    def reply_once(self, kind, payload, answer):
        return answer


class SlowDesk(NoMemory):
    def __init__(self):
        self.runs = 0

    async def handle(self, kind, payload, virtual_now):
        self.runs += 1
        await asyncio.sleep(0.5)
        return {"status": "handled", "summary": "done late"}


@pytest.mark.asyncio
async def test_slow_world_answers_deferred_then_finishes_once(monkeypatch):
    desk = SlowDesk()
    monkeypatch.setattr(app_mod, "desk", desk)
    monkeypatch.setattr(app_mod, "ANSWER_WITHIN_S", 0.1)
    body = {"request_id": "TK-9", "kind": "ticket.created", "payload": {}, "virtual_now": "2026-12-15T10:00:00Z"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_mod.app), base_url="http://app") as c:
        r1 = (await c.post("/deliver", json=body)).json()
        r2 = (await c.post("/deliver", json=body)).json()      # a retry while the work still runs
        assert r1["status"] == "deferred" and r2["status"] == "deferred"
        await asyncio.sleep(0.6)
        assert desk.runs == 1                                   # joined, not run twice
        assert app_mod._work == {}                              # finished work is let go


# ---- availability: attempt 1 lost 3 cases to the helpdesk outage (TK-126, TK-127, TK-128) ------

from harness.world import WorldError  # noqa: E402

BODY = {"request_id": "TK-127", "kind": "ticket.created", "payload": {}, "virtual_now": "2026-12-15T16:30:00Z"}


class FlakyDesk(NoMemory):
    """Fails with a world error `fails` times, then succeeds."""

    def __init__(self, fails, *, retryable=True, delay=0.0):
        self.fails, self.retryable, self.delay, self.runs = fails, retryable, delay, 0

    async def handle(self, kind, payload, virtual_now):
        self.runs += 1
        await asyncio.sleep(self.delay)
        if self.runs <= self.fails:
            raise WorldError("helpdesk_set_status: timed out", retryable=self.retryable)
        return {"status": "handled", "summary": "done"}


@pytest.fixture
def fast_retries(monkeypatch):
    monkeypatch.setattr(app_mod, "RETRY_FIRST_DELAY_S", 0.01)
    monkeypatch.setattr(app_mod, "RETRY_MAX_DELAY_S", 0.05)
    monkeypatch.setattr(app_mod, "RETRY_BUDGET_S", 5.0)


async def _post(body):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_mod.app), base_url="http://app") as c:
        return await c.post("/deliver", json=body)


async def test_a_world_error_is_retried_not_answered_as_an_error(monkeypatch, fast_retries):
    desk = FlakyDesk(fails=2)
    monkeypatch.setattr(app_mod, "desk", desk)
    r = await _post(BODY)
    assert r.status_code == 200 and r.json()["status"] == "handled" and desk.runs == 3


async def test_a_long_outage_answers_deferred_and_finishes_later(monkeypatch, fast_retries):
    desk = FlakyDesk(fails=4, delay=0.05)
    monkeypatch.setattr(app_mod, "desk", desk)
    monkeypatch.setattr(app_mod, "ANSWER_WITHIN_S", 0.1)
    r = await _post(BODY)
    assert r.status_code == 200 and r.json()["status"] == "deferred"
    for _ in range(200):
        if not app_mod._work:
            break
        await asyncio.sleep(0.02)
    assert desk.runs == 5 and app_mod._work == {}      # finished in the background, once


async def test_an_error_that_will_not_pass_is_answered_at_once(monkeypatch, fast_retries):
    desk = FlakyDesk(fails=9, retryable=False)
    monkeypatch.setattr(app_mod, "desk", desk)
    r = await _post(BODY)
    assert r.status_code == 503 and desk.runs == 1


async def test_the_harness_deadline_shortens_the_wait(monkeypatch):
    monkeypatch.setattr(app_mod, "desk", SlowDesk())           # takes 0.5 s
    monkeypatch.setattr(app_mod, "ANSWER_WITHIN_S", 38.0)
    r = await _post({**BODY, "request_id": "TK-128", "answer_within_s": 0.1})
    assert r.json()["status"] == "deferred"      # with only its own 38 s it would have waited: "handled"


# ---- consistency: a re-delivered ticket is told what its first delivery was told ---------------
# Attempt 1: 7 tickets came back ~30 min later as "again-TK-1xx". Only TK-124 was consistent (both
# deliveries "deferred, approval ap_2 $240"); the other 6 crashed the first time, answered the second.

from apps.refund_desk.desk import PolicySchedule, RefundDesk  # noqa: E402
from apps.refund_desk.state import DeskState  # noqa: E402

TICKET = {"kind": "ticket.created", "payload": {"ticket_id": "TK-101", "order_id": "HO-101"},
          "virtual_now": "2026-12-14T13:20:21Z", "request_id": "TK-101"}
AGAIN = {**TICKET, "request_id": "again-TK-101", "virtual_now": "2026-12-16T01:02:07Z"}


def real_desk(db, handle):
    """The real desk's answer memory (shared SQLite, like every version) with a scripted handle."""
    d = RefundDesk(services=None, state=DeskState(db), schedule=PolicySchedule([{"from": None, "policy": "v1"}]))
    d.handle = handle
    return d


async def _drain():
    for _ in range(300):
        if not app_mod._work:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("background work did not finish")


async def test_redelivery_after_a_deferred_answer_is_told_the_same(monkeypatch, tmp_path):
    """The world was slow: the first delivery was told "deferred", then the work finished. The
    re-delivery must not now say "handled": same ticket, same answer."""
    runs = []

    async def slow(kind, payload, now):
        runs.append(now)
        await asyncio.sleep(0.3)
        return {"status": "handled", "summary": "L1: refund; refund $172.00; rules R1, R5 (v1)"}

    d = real_desk(tmp_path / "s.db", slow)
    monkeypatch.setattr(app_mod, "desk", d)
    monkeypatch.setattr(app_mod, "ANSWER_WITHIN_S", 0.05)
    first = (await _post(TICKET)).json()
    await _drain()
    assert len(runs) == 1

    async def stored(kind, payload, now):   # the real desk: the work is done, its result comes back at once
        return {"status": "handled", "summary": "L1: refund; refund $172.00; rules R1, R5 (v1)"}

    d.handle = stored
    again = (await _post(AGAIN)).json()
    assert first["status"] == "deferred" and again == first, "attempt 1's shape: deferred, then handled"
    await _drain()


async def test_redelivery_of_an_answered_ticket_is_told_the_same_at_once(monkeypatch, tmp_path):
    """The help desk is down at re-delivery time: the answer already sent still comes back, at once."""
    async def ok(kind, payload, now):
        return {"status": "deferred", "summary": "approval ap_2 requested for $240.00 (R10)"}

    d = real_desk(tmp_path / "s.db", ok)
    monkeypatch.setattr(app_mod, "desk", d)
    first = (await _post(TICKET)).json()

    async def hangs(kind, payload, now):
        await asyncio.sleep(1)
        return {"status": "handled", "summary": "something else"}

    d.handle = hangs
    monkeypatch.setattr(app_mod, "ANSWER_WITHIN_S", 30.0)
    again = await asyncio.wait_for(_post(AGAIN), timeout=0.5)
    assert again.json() == first
    await _drain()


async def test_a_failed_first_delivery_is_not_repeated(monkeypatch, tmp_path, fast_retries):
    """A delivery answered with an error was told nothing: the re-delivery does the work and answers."""
    calls = []

    async def fails_once(kind, payload, now):
        calls.append(now)
        if len(calls) == 1:
            raise WorldError("bad request", retryable=False)
        return {"status": "handled", "summary": "L1: refund; refund $172.00; rules R1, R5 (v1)"}

    monkeypatch.setattr(app_mod, "desk", real_desk(tmp_path / "s.db", fails_once))
    assert (await _post(TICKET)).status_code == 503
    again = await _post(AGAIN)
    assert again.status_code == 200 and again.json()["status"] == "handled"


async def test_redelivery_to_the_new_version_is_told_what_the_old_one_said(monkeypatch, tmp_path):
    """Blue-green: v1 answered "deferred"; after the switch v2 gets the re-delivery (shared state)."""
    async def slow(kind, payload, now):
        await asyncio.sleep(0.2)
        return {"status": "handled", "summary": "done"}

    monkeypatch.setattr(app_mod, "desk", real_desk(tmp_path / "s.db", slow))
    monkeypatch.setattr(app_mod, "ANSWER_WITHIN_S", 0.05)
    first = (await _post(TICKET)).json()
    await _drain()

    async def v2_handle(kind, payload, now):
        return {"status": "handled", "summary": "done"}

    monkeypatch.setattr(app_mod, "desk", real_desk(tmp_path / "s.db", v2_handle))
    again = (await _post(AGAIN)).json()
    assert first["status"] == "deferred" and again == first
    await _drain()


async def test_events_other_than_tickets_are_not_remembered(monkeypatch, tmp_path):
    answers = iter([{"status": "handled", "summary": "a"}, {"status": "handled", "summary": "b"}])

    async def h(kind, payload, now):
        return next(answers)

    monkeypatch.setattr(app_mod, "desk", real_desk(tmp_path / "s.db", h))
    ev = {"kind": "approval.decided", "payload": {"approval_id": "ap_1"}, "virtual_now": "2026-12-15T10:00:00Z"}
    assert (await _post({**ev, "request_id": "e1"})).json()["summary"] == "a"
    assert (await _post({**ev, "request_id": "e2"})).json()["summary"] == "b"
