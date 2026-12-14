"""Poke the world directly, outside a run's pipeline. Use the PRACTICE copy (factory token).

  WORLD_MCP_URL=... WORLD_TOKEN=... python scripts/world.py tools            # names + schemas
  WORLD_MCP_URL=... WORLD_TOKEN=... python scripts/world.py view
  WORLD_MCP_URL=... WORLD_TOKEN=... python scripts/world.py payments_get_order '{"order_id": "..."}'
  ... python scripts/world.py payments_refund '{...}' --key my-key            # changing calls need a key
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from harness.world import WorldClient  # noqa: E402


async def main() -> None:
    argv = sys.argv[1:]
    key = None
    if "--key" in argv:
        i = argv.index("--key")
        key = argv[i + 1]
        del argv[i:i + 2]
    w = WorldClient(os.environ["WORLD_MCP_URL"], os.environ["WORLD_TOKEN"], label="cli")
    try:
        if not argv or argv[0] == "tools":
            for t in await w.list_tools():
                print(f"## {t['name']}\n{t.get('description', '')}\n{json.dumps(t.get('inputSchema', {}), indent=2)}\n")
            return
        args = json.loads(argv[1]) if len(argv) > 1 else {}
        print(json.dumps(await w.call(argv[0], args, idempotency_key=key), indent=2, default=str))
    finally:
        await w.aclose()


if __name__ == "__main__":
    asyncio.run(main())
