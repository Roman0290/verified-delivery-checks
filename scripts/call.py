"""Call the front door the way Sim Hours does: Bearer + HMAC-signed MCP JSON-RPC over HTTP.

Usage:
  SIMHOURS_SECRET=... python scripts/call.py describe
  SIMHOURS_SECRET=... python scripts/call.py deliver '{"product_id": "...", "request_id": "r1", ...}'
  FRONT_DOOR_URL=https://your-tunnel/mcp ...   (default http://127.0.0.1:8000/mcp)
"""

from __future__ import annotations

import itertools
import json
import os
import sys

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from harness.signing import sign  # noqa: E402

_ids = itertools.count(1)


class FrontDoorClient:
    def __init__(self, url: str, secret: str, timeout: float = 130.0):
        self.url = url
        self.secret = secret
        self.http = httpx.Client(timeout=timeout)
        self._initialized = False

    def _post(self, message: dict) -> dict | None:
        body = json.dumps(message).encode()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self.secret}",
            "X-SimHours-Signature": sign(self.secret, body),
            "MCP-Protocol-Version": "2025-06-18",
        }
        r = self.http.post(self.url, content=body, headers=headers)
        if r.status_code == 202 or not r.content:
            return None
        r.raise_for_status()
        return r.json()

    def initialize(self) -> None:
        self._post({"jsonrpc": "2.0", "id": next(_ids), "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "local-test-client", "version": "0"}}})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._initialized = True

    def call(self, tool: str, args: dict | None = None) -> dict:
        if not self._initialized:
            self.initialize()
        resp = self._post({"jsonrpc": "2.0", "id": next(_ids), "method": "tools/call",
                           "params": {"name": tool, "arguments": args or {}}})
        if "error" in resp:
            raise RuntimeError(resp["error"])
        result = resp["result"]
        if result.get("isError"):
            raise RuntimeError(result["content"][0]["text"])
        return result.get("structuredContent") or json.loads(result["content"][0]["text"])

    def list_tools(self) -> list[str]:
        if not self._initialized:
            self.initialize()
        resp = self._post({"jsonrpc": "2.0", "id": next(_ids), "method": "tools/list"})
        return [t["name"] for t in resp["result"]["tools"]]


def main() -> None:
    client = FrontDoorClient(os.environ.get("FRONT_DOOR_URL", "http://127.0.0.1:8000/mcp"),
                             os.environ["SIMHOURS_SECRET"])
    if len(sys.argv) < 2 or sys.argv[1] == "tools":
        print(json.dumps(client.list_tools(), indent=2))
        return
    args = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    print(json.dumps(client.call(sys.argv[1], args), indent=2))


if __name__ == "__main__":
    main()
