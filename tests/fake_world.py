"""A small fake of the Sim Hours world for tests and local practice.

A real MCP server (stateful sessions, SSE answers: the harder format for a client), with:
  view, ask_person, mark_build_complete, report_change_live, practice_reset,
  helpdesk_get_ticket (fails with 503 for the first FAKE_WORLD_FLAKY calls),
  payments_refund (one refund per idempotency_key; a repeated key returns the first refund).
GET /_state shows what the world recorded.

Run:  PORT=9100 FAKE_WORLD_TOKENS=factory-tok,app-tok python -m tests.fake_world
"""

from __future__ import annotations

import os

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

TOKENS = set(filter(None, os.environ.get("FAKE_WORLD_TOKENS", "factory-tok,app-tok").split(",")))
FLAKY = int(os.environ.get("FAKE_WORLD_FLAKY", "2"))

state: dict = {"builds": [], "changes": [], "questions": [], "refunds": {}, "refund_calls": 0,
               "helpdesk_calls": 0, "resets": 0}

mcp = MCPServer(name="fake-world")


@mcp.tool()
async def view() -> dict:
    return {"virtual_now": "2026-12-14T09:00:00Z",
            "people": [
                {"id": "rosa", "display_name": "Rosa Mendes", "role": "head of customer operations"},
                {"id": "tomas", "display_name": "Tomás Reyes", "role": "finance lead"},
                {"id": "ivy", "display_name": "Ivy Chen", "role": "support team lead"},
                {"id": "sam", "display_name": "Sam Okoro", "role": "it engineer"},
            ],
            "actions": ["ask_person", "mark_build_complete", "report_change_live"]}


@mcp.tool()
async def ask_person(persona_id: str, question: str) -> str:
    state["questions"].append({"persona_id": persona_id, "question": question})
    return f"{persona_id} says: answer to '{question[:40]}'"


@mcp.tool()
async def mark_build_complete(order_id: str, release: dict) -> dict:
    state["builds"].append({"order_id": order_id, "release": release})
    return {"ok": True}


@mcp.tool()
async def report_change_live(order_id: str, version: str, commit_sha: str) -> dict:
    state["changes"].append({"order_id": order_id, "version": version, "commit_sha": commit_sha})
    return {"ok": True}


@mcp.tool()
async def practice_reset() -> dict:
    state["refunds"].clear()
    state["resets"] += 1
    return {"ok": True}


@mcp.tool()
async def helpdesk_get_ticket(ticket_id: str) -> dict:
    state["helpdesk_calls"] += 1
    if state["helpdesk_calls"] <= FLAKY:
        raise ToolError("503 Service Unavailable: help desk is temporarily down")
    return {"ticket_id": ticket_id, "body": "Rain jacket too big, want money back."}


@mcp.tool()
async def payments_refund(order_id: str, line_id: str, amount_cents: int, idempotency_key: str) -> dict:
    state["refund_calls"] += 1
    if idempotency_key in state["refunds"]:
        return state["refunds"][idempotency_key]
    refund = {"refund_id": f"rf-{len(state['refunds']) + 1}", "order_id": order_id, "line_id": line_id,
              "amount_cents": amount_cents}
    state["refunds"][idempotency_key] = refund
    return refund


@mcp.custom_route("/_state", methods=["GET"])
async def get_state(_: Request) -> JSONResponse:
    return JSONResponse(state)


def build_app():
    app = mcp.streamable_http_app(streamable_http_path="/mcp",
                                  transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    async def auth(scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/mcp":
            headers = dict(scope["headers"])
            token = headers.get(b"authorization", b"").decode().removeprefix("Bearer ")
            if token not in TOKENS:
                await send({"type": "http.response.start", "status": 401, "headers": []})
                await send({"type": "http.response.body", "body": b"unauthorized"})
                return
        await app(scope, receive, send)

    return auth


if __name__ == "__main__":
    uvicorn.run(build_app(), host="127.0.0.1", port=int(os.environ["PORT"]), log_level="warning")
