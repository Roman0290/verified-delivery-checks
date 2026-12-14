"""Stub product app: the placeholder each version runs until a real app is built.

It takes no action in the world and says so: every delivery is answered "rejected"
with a summary that names the version. Replace with the refund desk.

Run:  PORT=9001 APP_VERSION=v1 python -m apps.stub.app
"""

from __future__ import annotations

import os

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

VERSION = os.environ.get("APP_VERSION", "v0")
PRODUCT_ID = os.environ.get("PRODUCT_ID", "unknown")


async def health(_: Request) -> JSONResponse:
    return JSONResponse({"ok": True, "product_id": PRODUCT_ID, "version": VERSION})


async def deliver(request: Request) -> JSONResponse:
    body = await request.json()
    return JSONResponse({
        "status": "rejected",
        "summary": f"stub app {VERSION}: no policy implemented, no action taken on {body.get('kind')}",
    })


app = Starlette(routes=[Route("/health", health), Route("/deliver", deliver, methods=["POST"])])

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ["PORT"]), log_level="warning")
