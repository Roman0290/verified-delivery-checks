"""Runs product versions as separate local processes, one port each.

Each version is an HTTP app with:
  GET  /health   -> 200 {"ok": true, "version": ...}
  POST /deliver  -> {"status": handled|deferred|rejected, "summary": ...}
Running versions side by side is what makes a blue-green switch possible.
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import httpx

from .config import ROOT


@dataclass
class RunningVersion:
    product_id: str
    version: str
    url: str
    process: subprocess.Popen


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Deployer:
    def __init__(self) -> None:
        self.running: dict[tuple[str, str], RunningVersion] = {}

    async def start(self, product_id: str, version: str, app_module: str, env: dict[str, str] | None = None,
                    health_timeout_s: float = 30.0, cwd: Path | None = None) -> RunningVersion:
        """Start one version. A built product runs its own server.py from cwd (the worktree of its release
        commit, so blue and green each run their own code); a module of this repo runs with `-m`."""
        port = _free_port()
        # Secrets (world tokens) go through the environment, never the command line.
        proc_env = {**os.environ, **(env or {}), "PRODUCT_ID": product_id, "APP_VERSION": version, "PORT": str(port)}
        if cwd is not None:
            proc_env = {k: v for k, v in proc_env.items()
                        if not k.startswith(("SIMHOURS_", "GITHUB_", "ANTHROPIC_", "OPENAI_"))}
            proc_env["PYTHONPATH"] = str(cwd)
            argv = [sys.executable, "server.py"]
        else:
            argv = [sys.executable, "-m", app_module]
        err = None
        if cwd is not None and (env or {}).get("APP_STATE_DB"):   # a built product's log, next to its state
            log_path = Path(env["APP_STATE_DB"]).parent / f"{product_id}-{version}.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            err = log_path.open("ab")
        try:
            proc = subprocess.Popen(argv, cwd=cwd or ROOT, env=proc_env, stdout=subprocess.DEVNULL, stderr=err)
        finally:
            if err is not None:
                err.close()
        rv = RunningVersion(product_id, version, f"http://127.0.0.1:{port}", proc)
        self.running[(product_id, version)] = rv
        if not await self.wait_healthy(rv, health_timeout_s):
            self.stop(product_id, version)
            raise RuntimeError(f"{product_id} {version} did not become healthy")
        return rv

    async def wait_healthy(self, rv: RunningVersion, timeout_s: float) -> bool:
        deadline = asyncio.get_running_loop().time() + timeout_s
        async with httpx.AsyncClient(timeout=2.0) as client:
            while asyncio.get_running_loop().time() < deadline:
                if rv.process.poll() is not None:
                    return False
                try:
                    r = await client.get(f"{rv.url}/health")
                    if r.status_code == 200 and r.json().get("version") == rv.version:
                        return True
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.2)
        return False

    def stop(self, product_id: str, version: str) -> None:
        rv = self.running.pop((product_id, version), None)
        if rv and rv.process.poll() is None:
            rv.process.terminate()
            try:
                rv.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                rv.process.kill()

    def stop_all(self) -> None:
        for product_id, version in list(self.running):
            self.stop(product_id, version)
