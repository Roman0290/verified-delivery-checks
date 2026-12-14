"""The front door: an MCP server implementing Factory contract v1.

Tools: describe, submit_order, order_status, deliver.
Transport: MCP Streamable HTTP at /mcp, stateless, JSON responses.
Every request except GET /health must carry the Sim Hours Bearer token and HMAC signature.

Run:  python -m harness.server
"""

from __future__ import annotations

import contextlib
import json
import hashlib
import logging
import re
from typing import Any

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from .config import Settings, settings as default_settings
from .deploy import Deployer
from .orders import OrderPipeline
from .signing import SimHoursAuthMiddleware
from .store import Store
from .traffic import DeliveryError, TrafficChannel

log = logging.getLogger("harness")

ORDER_KINDS = ("new_product", "change")


def _product_id_for(client_name: str, order_id: str) -> str:
    """Deterministic, so the same order always maps to the same product."""
    slug = re.sub(r"[^a-z0-9]+", "-", (client_name or "product").lower()).strip("-")[:32] or "product"
    return f"{slug}-{hashlib.sha256(order_id.encode()).hexdigest()[:8]}"


def build_app(settings: Settings = default_settings):
    store = Store(settings.data_dir / "harness.db")
    deployer = Deployer()
    traffic = TrafficChannel(store, deployer, settings.deliveries_dir, settings.deliver_timeout_s)
    pipeline = OrderPipeline(settings, store, deployer, traffic)

    mcp = MCPServer(name=settings.name, version=settings.version,
                    instructions="Delivery harness front door (Factory contract v1).")

    @mcp.tool(description="Describe this harness. Factory contract v1.")
    async def describe() -> dict[str, Any]:
        return {
            "contract_version": "1",
            "name": settings.name,
            "version": settings.version,
            "repo_url": settings.repo_url,
            "harnesses": settings.harnesses,
            "models": settings.models,
        }

    @mcp.tool(description="Place an order for a new product or a change. Answers at once; work runs in the background.")
    async def submit_order(order_id: str, run_id: str, kind: str, client_name: str, request_text: str,
                           world: dict[str, Any], virtual_now: str, product_id: str | None = None,
                           model_gateway: dict[str, Any] | None = None) -> dict[str, Any]:
        existing = store.get_order(order_id)
        if existing:  # the same order_id twice is one order
            return {"accepted": True, "product_id": existing["product_id"], "message": "order already received"}
        if kind not in ORDER_KINDS:
            raise ToolError(f"kind must be one of {ORDER_KINDS}")
        if kind == "change":
            if not product_id or not store.get_product(product_id):
                raise ToolError("a change order needs the product_id of an existing product")
        else:
            product_id = _product_id_for(client_name, order_id)

        order = {"order_id": order_id, "run_id": run_id, "kind": kind, "product_id": product_id,
                 "client_name": client_name, "request_text": request_text, "world": world,
                 "virtual_now": virtual_now, "model_gateway": model_gateway}
        if store.insert_order_if_new(order):
            store.ensure_product(product_id, run_id, client_name)
            pipeline.start(order_id)
        return {"accepted": True, "product_id": product_id, "message": f"{kind} order accepted"}

    @mcp.tool(description="State of an order: queued, discovering, building, testing, deploying, live or failed.")
    async def order_status(order_id: str) -> dict[str, Any]:
        o = store.get_order(order_id)
        if not o:
            raise ToolError(f"unknown order_id {order_id}")
        return {"order_id": order_id, "state": o["state"], "stage": o["stage"], "note": o["note"],
                "release": json.loads(o["release_json"]) if o["release_json"] else None}

    @mcp.tool(description="Pass one live request to the product's live version. Same request_id twice returns the first result.")
    async def deliver(product_id: str, request_id: str, kind: str, virtual_now: str,
                      payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await traffic.deliver(product_id, request_id, kind, virtual_now, payload)
        except DeliveryError as e:
            # Not cached: Sim Hours retries once with the same request_id.
            raise ToolError(str(e)) from e

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "name": settings.name, "version": settings.version})

    # DNS-rebinding protection checks the Host header against a fixed list; behind a tunnel the
    # host is the tunnel's. Every call is authenticated by Bearer + HMAC instead.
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
                deployer.stop_all()
                await traffic.close()

    app.router.lifespan_context = lifespan

    if not settings.secret and not settings.allow_unsigned:
        raise SystemExit("SIMHOURS_SECRET is not set (set ALLOW_UNSIGNED=1 for local development only)")
    return SimHoursAuthMiddleware(app, settings.secret, settings.signature_tolerance_s,
                                  enabled=not settings.allow_unsigned)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(build_app(), host="0.0.0.0", port=default_settings.port, log_level="info")


if __name__ == "__main__":
    main()
