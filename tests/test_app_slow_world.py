"""When world services hang, the app still answers in time ("deferred") and finishes in the
background; a repeat of the same request_id joins that work instead of acting again."""

import asyncio

import httpx
import pytest

from apps.refund_desk import app as app_mod


class SlowDesk:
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
