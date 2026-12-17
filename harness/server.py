"""The front door over the HTTPS transport: an MCP server implementing Factory contract v1.

Tools: describe, submit_order, order_status, deliver (see frontdoor.py).
Transport: MCP Streamable HTTP at /mcp, stateless, JSON responses.
Every request except GET /health must carry valid Standard Webhooks headers.
For a laptop behind NAT use the relay transport instead: python -m harness.relay

Run:  python -m harness.server
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from .config import Settings, settings as default_settings
from .frontdoor import FrontDoor, FrontDoorError
from .signing import SignatureError, SimHoursAuthMiddleware, verify_signature

log = logging.getLogger("harness")


def build_app(settings: Settings = default_settings):
    if not settings.secret and not settings.allow_unsigned:
        raise SystemExit("SIMHOURS_SIGNING_SECRET is not set (set ALLOW_UNSIGNED=1 for local development only)")
    door = FrontDoor(settings, transport="https")

    mcp = MCPServer(name=settings.name, version=settings.version,
                    instructions="Delivery harness front door (Factory contract v1).")

    async def run(coro) -> dict[str, Any]:
        try:
            return await coro
        except FrontDoorError as e:
            raise ToolError(f"{e.code}: {e}") from e

    @mcp.tool(description="Describe this harness. Factory contract v1.")
    async def describe() -> dict[str, Any]:
        return await door.describe()

    @mcp.tool(description="Place an order for a new product or a change. Answers at once; work runs in the background.")
    async def submit_order(order_id: str, run_id: str, kind: str, client_name: str, request_text: str,
                           world: dict[str, Any], virtual_now: str, product_id: str | None = None,
                           model_gateway: dict[str, Any] | None = None) -> dict[str, Any]:
        return await run(door.submit_order(order_id, run_id, kind, client_name, request_text, world, virtual_now,
                                           product_id, model_gateway))

    @mcp.tool(description="State of an order: queued, discovering, building, testing, deploying, live or failed.")
    async def order_status(order_id: str) -> dict[str, Any]:
        return await run(door.order_status(order_id))

    @mcp.tool(description="Pass one live request to the product's live version. Same request_id twice returns the first result.")
    async def deliver(product_id: str, request_id: str, kind: str, virtual_now: str,
                      payload: dict[str, Any]) -> dict[str, Any]:
        return await run(door.deliver(product_id, request_id, kind, virtual_now, payload))

    @mcp.custom_route("/webhooks/{run_id}", methods=["POST"])
    async def world_webhook(request: Request) -> JSONResponse:
        """World events (approval.decided, refund.settled) for a run's app, signed with world.webhook_secret.
        The release's webhook_url points here when HARNESS_PUBLIC_URL is set. Answers 2xx within 10 s:
        the event is passed to the live version (which answers fast or defers); a repeat webhook-id gets the
        first answer from the traffic channel."""
        run_id = request.path_params["run_id"]
        body = await request.body()
        secret = door.webhook_secret(run_id)
        if secret is None:
            return JSONResponse({"error": "unknown run"}, status_code=404)
        try:
            webhook_id = verify_signature(secret, {k.lower(): v for k, v in request.headers.items()}, body,
                                          settings.signature_tolerance_s)
        except SignatureError as e:
            return JSONResponse({"error": "unauthorized", "detail": str(e)}, status_code=401)
        try:
            event = __import__("json").loads(body)
            out = await door.webhook(run_id, webhook_id, event)
        except FrontDoorError as e:
            return JSONResponse({"error": e.code, "detail": str(e)}, status_code=503)
        return JSONResponse({"ok": True, **{k: out.get(k) for k in ("status", "served_by_version")}})

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "name": settings.name, "version": settings.version})

    # DNS-rebinding protection checks the Host header against a fixed list; behind a tunnel the
    # host is the tunnel's. Every call is authenticated by its Standard Webhooks signature instead.
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    inner_lifespan = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(a):
        async with inner_lifespan(a):
            try:
                yield
            finally:
                await door.close()

    app.router.lifespan_context = lifespan
    return SimHoursAuthMiddleware(app, settings.secret, settings.signature_tolerance_s, store=door.store,
                                  enabled=not settings.allow_unsigned)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(build_app(), host="0.0.0.0", port=default_settings.port, log_level="info")


if __name__ == "__main__":
    main()
