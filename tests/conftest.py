import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# Tests never read the developer's .env (real secrets); child processes inherit this.
os.environ["HARNESS_NO_DOTENV"] = "1"
# These tests run the hand-written app; the factory (agents) has its own tests with a fake model.
os.environ.setdefault("HARNESS_BUILD", "handwritten")

FACTORY_TOKEN = "FACTORY-TOKEN-7f3a"
APP_TOKEN = "APP-TOKEN-91c2"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_process(module: str, env: dict, health_url: str) -> subprocess.Popen:
    proc = subprocess.Popen([sys.executable, "-m", module], cwd=ROOT, env={**os.environ, **env},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            if httpx.get(health_url).status_code < 500:
                return proc
        except httpx.HTTPError:
            time.sleep(0.1)
    proc.kill()
    pytest.fail(f"{module} did not start")


@pytest.fixture(scope="module")
def fake_world():
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    proc = start_process("tests.fake_world", {"PORT": str(port), "FAKE_WORLD_FLAKY": "2",
                                              "FAKE_WORLD_TOKENS": f"{FACTORY_TOKEN},{APP_TOKEN}"},
                         f"{base}/_state")
    yield {"base": base, "mcp_url": f"{base}/mcp", "state": lambda: httpx.get(f"{base}/_state").json()}
    proc.terminate()
    proc.wait(timeout=10)
