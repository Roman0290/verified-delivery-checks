"""The refund desk as a running version: GET /health, POST /deliver.

Started by the harness's deployer with:
  PRODUCT_ID, APP_VERSION, PORT
  WORLD_MCP_URL, WORLD_APP_TOKEN   live services (app token only, never the factory token)
  APP_STATE_DB                     SQLite file shared by every version of this product
  APP_POLICY_SCHEDULE              JSON [{"from": <virtual time or null>, "policy": "v1"}, ...]
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from harness.world import WorldClient, WorldError

from .desk import PolicySchedule, RefundDesk
from .services import Services
from .state import DeskState

VERSION = os.environ.get("APP_VERSION", "v0")
PRODUCT_ID = os.environ.get("PRODUCT_ID", "unknown")
log = logging.getLogger("refund_desk.app")

desk: RefundDesk | None = None
# A delivery answers within ANSWER_WITHIN_S. If the world is slow, the work goes on in the
# background and the answer is "deferred"; a repeat of the same request_id joins the same work.
# Every world write carries an idempotency key, so finishing late never acts twice.
ANSWER_WITHIN_S = float(os.environ.get("APP_ANSWER_WITHIN_S", "38"))
# The harness may send answer_within_s (the item's real deadline less a reply margin): the app
# answers by the earlier of the two.
# A delivery that fails on the world is retried in the background for up to RETRY_BUDGET_S.
RETRY_BUDGET_S = float(os.environ.get("APP_DELIVERY_RETRY_BUDGET_S", "300"))
RETRY_FIRST_DELAY_S = 2.0
RETRY_MAX_DELAY_S = 30.0
_work: dict[str, asyncio.Task] = {}


@asynccontextmanager
async def lifespan(_app):
    global desk
    world = WorldClient(os.environ["WORLD_MCP_URL"], os.environ["WORLD_APP_TOKEN"], label=f"app-{VERSION}",
                        call_log=Path(os.environ["APP_STATE_DB"]).parent / f"{PRODUCT_ID}-calls.jsonl",
                        timeout_s=float(os.environ.get("APP_CALL_TIMEOUT_S", "12")),
                        retry_budget_s=float(os.environ.get("APP_RETRY_BUDGET_S", "90")))
    schedule = PolicySchedule(json.loads(os.environ.get("APP_POLICY_SCHEDULE", '[{"from": null, "policy": "v1"}]')))
    desk = RefundDesk(Services(world), DeskState(Path(os.environ["APP_STATE_DB"])), schedule)
    # git-ignored, next to the state DB: lets a debrief case be traced to the ticket text and order
    desk.case_log = Path(os.environ["APP_STATE_DB"]).parent / f"{PRODUCT_ID}-cases.jsonl"
    try:
        yield
    finally:
        await world.aclose()


async def health(_: Request) -> JSONResponse:
    # busy: deliveries still being worked on, also after a "deferred" answer. The harness waits for
    # 0 before it stops this version after a switch, so background work is not cut off.
    return JSONResponse({"ok": desk is not None, "product_id": PRODUCT_ID, "version": VERSION, "busy": len(_work)})


async def _handle(body: dict) -> dict:
    """The delivery, retried while the world fails in a way that may pass (an outage, a timeout).

    Safe to repeat: every world write is keyed, a ticket's first answer is stored, approvals move
    once. Attempt 1's TK-127 failed on a status update after its refund was made: retrying finishes
    the ticket instead of leaving it half done with an error answer."""
    t0 = asyncio.get_running_loop().time()
    attempt = 0
    while True:
        attempt += 1
        try:
            return await desk.handle(body["kind"], body.get("payload") or {}, body["virtual_now"])
        except WorldError as e:
            spent = asyncio.get_running_loop().time() - t0
            delay = min(RETRY_MAX_DELAY_S, RETRY_FIRST_DELAY_S * 2 ** (attempt - 1))
            if not e.retryable or spent + delay > RETRY_BUDGET_S:
                raise
            log.warning("delivery %s: world failed (%s); retrying the whole delivery in %.0f s (attempt %d)",
                        body.get("request_id"), e, delay, attempt + 1)
            await asyncio.sleep(delay)


def _finished(request_id: str, task: asyncio.Task) -> None:
    _work.pop(request_id, None)
    if not task.cancelled() and task.exception() is not None:
        log.warning("delivery %s failed in the background: %s", request_id, task.exception())


DEFERRED = {"status": "deferred",
            "summary": "services are slow; the decision is being carried out and will finish "
                       "shortly (every action is keyed, so nothing is done twice)"}


async def deliver(request: Request) -> JSONResponse:
    body = await request.json()
    request_id = str(body.get("request_id") or "")
    kind, payload = body.get("kind", ""), body.get("payload") or {}
    task = _work.get(request_id) if request_id else None
    if task is None:
        task = asyncio.create_task(_handle(body))
        if request_id:
            _work[request_id] = task
            task.add_done_callback(lambda t, r=request_id: _finished(r, t))
    # A re-delivered ticket (new request id, same ticket) is told what the first delivery was told,
    # at once. The work above still runs: it returns the stored result, or finishes a first attempt
    # whose version died (the claim is taken over), so the ticket is never left half done.
    sent = desk.sent_reply(kind, payload)
    if sent is not None:
        return JSONResponse(sent)
    within = ANSWER_WITHIN_S
    if isinstance(body.get("answer_within_s"), (int, float)):
        within = max(0.5, min(within, float(body["answer_within_s"])))
    try:
        result = await asyncio.wait_for(asyncio.shield(task), timeout=within)
    except asyncio.TimeoutError:
        log.warning("delivery %s still working after %.1fs: answering deferred", request_id, within)
        return JSONResponse(desk.reply_once(kind, payload, DEFERRED))
    except WorldError as e:
        log.warning("delivery %s failed: %s", request_id, e)
        return JSONResponse({"error": str(e)}, status_code=503)
    except Exception as e:  # noqa: BLE001 - answer with an error, never crash the version
        log.exception("delivery %s crashed", request_id)
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)
    return JSONResponse(desk.reply_once(kind, payload, result))


app = Starlette(routes=[Route("/health", health), Route("/deliver", deliver, methods=["POST"])], lifespan=lifespan)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ["PORT"]), log_level="warning")
