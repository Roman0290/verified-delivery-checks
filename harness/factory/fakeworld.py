"""A scripted world for holdout checks: one in-process MCP server, one script per check trial.

Each trial gets its own token; the token selects the trial's script and call record. A script maps a tool to:
  <value>                                   the response, every call
  {"sequence": [<value>, ...]}              one per call, the last one repeating
  {"error": "<text>", "retryable": bool}    a tool error (retryable ones say 503)
Unscripted read tools answer with the practice copy's first real answer, if one was saved, else not_found.
Unscripted changing tools answer {"ok": true, "id": "<tool>-<n>", "<stem>_id": "<...>"}.
Changing calls are idempotent per idempotency_key (a repeat gets the first answer, marked replayed),
like the real services. Answers are wrapped in the Sim Hours envelope the real world uses.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route


class Trial:
    def __init__(self, script: dict, read_tools: set[str], samples: dict[str, Any]):
        self.script = script or {}
        self.read_tools = read_tools
        self.samples = samples
        self.calls: list[dict] = []
        self.seq: dict[str, int] = {}
        self.by_key: dict[tuple[str, str], Any] = {}
        self.n = 0

    def answer(self, tool: str, args: dict) -> tuple[Any, str | None]:
        """(response, error text or None)"""
        key = args.get("idempotency_key")
        replayed = key is not None and (tool, key) in self.by_key
        self.calls.append({"tool": tool, "args": args, "replayed": replayed})
        if replayed:
            return self.by_key[(tool, key)], None
        spec = self.script.get(tool, _MISSING)
        if isinstance(spec, dict) and "sequence" in spec and isinstance(spec["sequence"], list) and spec["sequence"]:
            i = self.seq.get(tool, 0)
            self.seq[tool] = i + 1
            spec = spec["sequence"][min(i, len(spec["sequence"]) - 1)]
        if isinstance(spec, dict) and set(spec) <= {"error", "retryable"} and "error" in spec:
            text = str(spec["error"])
            if spec.get("retryable") and "503" not in text:
                text = "503 service unavailable: " + text
            return None, text
        if spec is _MISSING:
            if tool in self.read_tools or key is None:
                if tool in self.samples:
                    spec = self.samples[tool]
                else:
                    return None, f"not_found: no data for {tool} {json.dumps(args)[:200]}"
            else:
                self.n += 1
                stem = tool.split("_", 1)[-1].replace("request_", "").replace("create_", "")
                spec = {"ok": True, "id": f"{tool}-{self.n}", f"{stem}_id": f"{stem}-{self.n}"}
        if key is not None:
            self.by_key[(tool, key)] = spec
        return spec, None


_MISSING = object()


class FakeWorld:
    def __init__(self, tools: list[dict]):
        self.tools = tools
        self.trials: dict[str, Trial] = {}
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def add(self, token: str, trial: Trial) -> None:
        self.trials[token] = trial

    def drop(self, token: str) -> None:
        self.trials.pop(token, None)

    async def _mcp(self, request: Request) -> JSONResponse:
        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        trial = self.trials.get(token)
        if trial is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        msg = await request.json()
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if mid is None:   # a notification
            return JSONResponse({}, status_code=202)
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                      "serverInfo": {"name": "holdout-world", "version": "1"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": self.tools}
        elif method == "tools/call":
            name, args = params.get("name", ""), params.get("arguments") or {}
            value, err = trial.answer(name, args)
            if err:
                result = {"isError": True, "content": [{"type": "text", "text": err}]}
            else:
                env = {"ok": True, "data": {"status": "ok", "replayed": False, "response": value, "tool": name}}
                result = {"content": [{"type": "text", "text": json.dumps(env)}]}
        else:
            return JSONResponse({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": method}})
        return JSONResponse({"jsonrpc": "2.0", "id": mid, "result": result})

    def start(self) -> None:
        app = Starlette(routes=[Route("/mcp", self._mcp, methods=["POST"])])
        self._server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning"))
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()

    async def wait_ready(self) -> None:
        for _ in range(100):
            if self._server is not None and self._server.started:
                return
            await asyncio.sleep(0.05)
        raise RuntimeError("holdout world did not start")

    def stop(self) -> None:
        if self._server:
            self._server.should_exit = True
        if self._thread:
            self._thread.join(timeout=5)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
