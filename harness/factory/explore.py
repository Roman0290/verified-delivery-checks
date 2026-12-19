"""Explore the practice copy (read-only) and set up a product repository from the template.

Explore: list the world's tools, keep the ones a product may call (not run-control or ask_person),
and call the read-only ones on the practice copy to save real answers. Ids found in one answer feed the
next call (a ticket gives an order id, an order gives a customer). Read-only means no idempotency_key in
the schema, so nothing in the practice copy changes. The factory token stays in the harness: the builder
only sees the saved answers.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any

from ..world import CONTROL_TOOLS, WorldClient, WorldError, read_only_tools
from .repo import ProductRepo, write_json

log = logging.getLogger("harness.factory.explore")

TEMPLATE = Path(__file__).resolve().parent / "template"
HARNESS_WORLD = Path(__file__).resolve().parent.parent / "world.py"
NOT_FOR_APPS = CONTROL_TOOLS | {"view"}
MAX_CALLS = 40


async def explore(world: WorldClient, seeds: list[dict] | None = None) -> dict:
    """{"tools": [...product tools...], "read_tools": [...], "samples": {name: [{args, answer}]}}

    seeds: payloads of deliveries seen in earlier runs for this client. Their ids (a ticket, an order) are
    tried on the practice copy, so the builder sees real record shapes; many tools list nothing by themselves."""
    tools = [t for t in await world.list_tools() if t.get("name") not in NOT_FOR_APPS]
    reads = [n for n in read_only_tools(tools) if n not in NOT_FOR_APPS]
    by_name = {t["name"]: t for t in tools}
    samples: dict[str, list[dict]] = {}
    ids: dict[str, list[str]] = {}
    for seed in seeds or []:
        _harvest(seed, ids)
    calls = 0

    async def call(name: str, args: dict) -> Any:
        nonlocal calls
        calls += 1
        try:
            ans = await world.call(name, args)
        except (WorldError, ValueError) as e:
            samples.setdefault(name, []).append({"args": args, "error": str(e)[:300]})
            return None
        samples.setdefault(name, []).append({"args": args, "answer": ans})
        _harvest(ans, ids)
        return ans

    for _round in range(3):   # ids found in round n feed tools that need them in round n+1
        for name in reads:
            if calls >= MAX_CALLS:
                break
            schema = by_name[name].get("inputSchema") or {}
            props = schema.get("properties") or {}
            required = list(schema.get("required") or [])
            tried = samples.get(name, [])
            if sum("answer" in x for x in tried) >= 3 or len(tried) >= 5:
                continue
            if not required:
                if name not in samples:
                    await call(name, {})
                continue
            args = {}
            for r in required:
                v = _value_for(r, props.get(r) or {}, ids, name, len(tried))
                if v is None:
                    break
                args[r] = v
            else:
                if all(s.get("args") != args for s in samples.get(name, [])):
                    await call(name, args)
    return {"tools": tools, "read_tools": reads, "samples": samples}


def _harvest(value: Any, ids: dict[str, list[str]], parent: str = "") -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(v, (str, int)) and (k == "id" or k.endswith("_id") or k in ("email", "customer", "slug")):
                key = f"{parent}_id" if k == "id" and parent else k
                lst = ids.setdefault(key, [])
                if str(v) not in lst and len(lst) < 5:
                    lst.append(str(v))
            else:
                _harvest(v, ids, k.rstrip("s"))
    elif isinstance(value, list):
        for v in value[:10]:
            _harvest(v, ids, parent)


async def probe_channels(world: WorldClient, found: dict, texts: list[str]) -> dict:
    """Which team chat channels exist: post to every #channel the client named, on the practice copy, then
    reset it. Larkspur run 1 posted to a guessed channel and lost 133 deliveries."""
    tool = next((t["name"] for t in found["tools"] if {"channel", "text"} <= set(
        (t.get("inputSchema") or {}).get("properties") or {})), None)
    names = sorted({m.rstrip("-") for x in texts for m in re.findall(r"(?<![\w&/])#([a-z][a-z0-9_-]{2,40})", x or "", re.I)})
    out: dict[str, Any] = {"tool": tool, "working": [], "refused": {}}
    if not tool or not names:
        return out
    for name in names[:12]:
        for form in (f"#{name}", name):
            try:
                await world.call(tool, {"channel": form, "text": "Practice check: does this channel exist?"},
                                 idempotency_key=f"probe-{form}")
                out["working"].append(form)
                break
            except (WorldError, ValueError) as e:
                out["refused"][form] = str(e)[:300]
    try:
        await world.practice_reset()
    except WorldError as e:
        log.warning("practice_reset after the channel check failed: %s", e)
    return out


def _value_for(arg: str, schema: dict, ids: dict[str, list[str]], tool: str, nth: int = 0):
    if "enum" in schema:
        return schema["enum"][0]
    if schema.get("type") == "integer":
        return 30 if re.search(r"day", arg) else None
    cands = ids.get(arg)
    if not cands:
        stem = arg.removesuffix("_id")
        cands = ids.get(f"{stem}_id") or next((v for k, v in ids.items() if stem and stem in k), None)
    if not cands and arg in ("id", "slug", "name"):
        prefix = tool.split("_")[0]
        cands = next((v for k, v in ids.items() if k.startswith(prefix)), None)
    return cands[nth] if cands and nth < len(cands) else None


def scaffold(repo: ProductRepo, found: dict) -> None:
    """Copy the runtime template into the repo, with the world client and the practice context."""
    for src in TEMPLATE.rglob("*"):
        if src.is_dir() or "__pycache__" in src.parts:
            continue
        dest = repo.path / src.relative_to(TEMPLATE)
        if dest.exists() and dest.parent.name in ("policy", "tests") or dest.name == "logic.py" and dest.exists():
            continue   # the builder's files are not overwritten
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    (repo.path / "appkit" / "world.py").write_text(_standalone_world())
    write_json(repo.path / "context" / "tools.json", found.get("tools", []))
    write_json(repo.path / "context" / "read_tools.json", found.get("read_tools", []))
    write_json(repo.path / "context" / "channels.json", found.get("channels") or {"working": [], "refused": {}})
    for name, items in (found.get("samples") or {}).items():
        write_json(repo.path / "context" / "samples" / f"{name}.json", items)


def _standalone_world() -> str:
    """harness/world.py without its two harness imports, so the product repo stands alone."""
    src = HARNESS_WORLD.read_text()
    src = src.replace("from .records import append_jsonl\nfrom .store import now_iso\n", '''
from datetime import datetime, timezone


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, sort_keys=True, default=str) + "\\n")
''')
    assert "from ." not in src, "harness/world.py gained a relative import: update _standalone_world"
    return "# Copied from the harness (harness/world.py) when this repository was made. Do not edit.\n" + src


def save_found(path: Path, found: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(found, indent=2, default=str))
