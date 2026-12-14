"""The refund desk as a running version: GET /health, POST /deliver.

Started by the harness's deployer with:
  PRODUCT_ID, APP_VERSION, PORT
  WORLD_MCP_URL, WORLD_APP_TOKEN   live services (app token only, never the factory token)
  APP_STATE_DB                     SQLite file shared by every version of this product
  APP_POLICY_SCHEDULE              JSON [{"from": <virtual time or null>, "policy": "v1"}, ...]
"""

from __future__ import annotations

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


@asynccontextmanager
async def lifespan(_app):
    global desk
    world = WorldClient(os.environ["WORLD_MCP_URL"], os.environ["WORLD_APP_TOKEN"], label=f"app-{VERSION}",
                        call_log=Path(os.environ["APP_STATE_DB"]).parent / f"{PRODUCT_ID}-calls.jsonl",
                        retry_budget_s=float(os.environ.get("APP_RETRY_BUDGET_S", "40")))
    schedule = PolicySchedule(json.loads(os.environ.get("APP_POLICY_SCHEDULE", '[{"from": null, "policy": "v1"}]')))
    desk = RefundDesk(Services(world), DeskState(Path(os.environ["APP_STATE_DB"])), schedule)
    try:
        yield
    finally:
        await world.aclose()


async def health(_: Request) -> JSONResponse:
    return JSONResponse({"ok": desk is not None, "product_id": PRODUCT_ID, "version": VERSION})


async def deliver(request: Request) -> JSONResponse:
    body = await request.json()
    try:
        result = await desk.handle(body["kind"], body.get("payload") or {}, body["virtual_now"])
    except WorldError as e:
        log.warning("delivery %s failed: %s", body.get("request_id"), e)
        return JSONResponse({"error": str(e)}, status_code=503)
    except Exception as e:  # noqa: BLE001 - answer with an error, never crash the version
        log.exception("delivery %s crashed", body.get("request_id"))
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)
    return JSONResponse(result)


app = Starlette(routes=[Route("/health", health), Route("/deliver", deliver, methods=["POST"])], lifespan=lifespan)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ["PORT"]), log_level="warning")
