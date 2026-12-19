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
MAX_CALLS = 120
MAX_IDS = 12      # candidate values kept per id name
WANT_TEXTS = 8    # tickets are worth more samples than other records: they show how customers write


async def explore(world: WorldClient, seeds: list[dict] | None = None) -> dict:
    """{"tools": [...product tools...], "read_tools": [...], "samples": {name: [{args, answer}]}}

    seeds: payloads of deliveries seen in earlier runs for this client. Their ids (a ticket, an order) are
    tried on the practice copy, so the builder sees real record shapes; many tools list nothing by themselves."""
    tools = [t for t in await world.list_tools() if t.get("name") not in NOT_FOR_APPS]
    reads = [n for n in read_only_tools(tools) if n not in NOT_FOR_APPS]
    by_name = {t["name"]: t for t in tools}
    samples: dict[str, list[dict]] = {}
    ids: dict[str, list[str]] = {}
    for seed in _spread(seeds or []):
        _harvest(seed, ids)
    calls = 0
    known: dict[str, list[str]] = {}

    async def call(name: str, args: dict) -> Any:
        nonlocal calls
        calls += 1
        try:
            ans = await world.call(name, args)
        except (WorldError, ValueError) as e:
            samples.setdefault(name, []).append({"args": args, "error": str(e)[:300]})
            return None
        samples.setdefault(name, []).append({"args": args, "answer": ans})
        real: dict[str, list[str]] = {}   # ids the practice copy itself named come before ids from earlier runs
        _harvest(ans, real)
        for k, vs in real.items():
            ids[k] = list(dict.fromkeys([*known.get(k, []), *vs, *ids.get(k, [])]))[:3 * MAX_IDS]
            known[k] = list(dict.fromkeys([*known.get(k, []), *vs]))[:MAX_IDS]
        return ans

    for _round in range(3):   # ids found in round n feed tools that need them in round n+1
        for name in reads:
            if calls >= MAX_CALLS:
                break
            schema = by_name[name].get("inputSchema") or {}
            props = schema.get("properties") or {}
            required = list(schema.get("required") or [])
            if not required:
                if name not in samples:
                    await call(name, {})
                continue
            while calls < MAX_CALLS:
                tried = samples.get(name, [])
                want = WANT_TEXTS if any(_has_text(x.get("answer")) for x in tried) else 3
                if sum("answer" in x for x in tried) >= want:
                    break
                args = _next_args(required, props, ids, name, [x.get("args") for x in tried])
                fresh = args and any(v in vs for v in args.values() for vs in known.values())
                if args is None or (len(tried) >= MAX_IDS and not fresh):
                    break
                await call(name, args)
    return {"tools": tools, "read_tools": reads, "samples": samples}


def _shape(v: Any) -> Any:
    """What a record looks like, values aside: keys, types, and whether a text is empty."""
    if isinstance(v, dict):
        return tuple(sorted((k, _shape(x)) for k, x in v.items()))
    if isinstance(v, list):
        return ("list", *sorted({str(_shape(x)) for x in v}))
    return (type(v).__name__, v in ("", None))


def earlier_records(apps_dir: Path, product_id: str, want_texts: int = 30, want_shapes: int = 4) -> dict[str, list[dict]]:
    """What the live services answered this client's earlier products (data/apps/<client>-<run>-cases.jsonl): for
    each tool, one example of every shape of record or refusal, and of every different customer text. Larkspur
    run 3's practice copy held none of the live ids, so the builder guessed the shapes, wrongly."""
    prefix = product_id.rsplit("-", 1)[0] + "-"
    out: dict[str, list[dict]] = {}
    seen: set = set()
    per: dict[tuple, int] = {}
    files = [f for f in sorted(apps_dir.glob(f"{prefix}*-cases.jsonl"), key=lambda f: -f.stat().st_mtime)
             if not f.name.startswith(product_id)]
    for f in files[:3]:
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            tool, ans, err = r.get("tool"), r.get("answer"), str(r.get("error") or "")
            if not tool or (ans is None and (not err or re.search(r"timed out|HTTP 5|connect|transport", err))):
                continue
            text = _has_text(ans)
            shape = (tool, str(_shape(ans)) if ans is not None else re.sub(r"\d+", "#", err))
            sig = (*shape, re.sub(r"[A-Z]{2,5}-\d+", "#", str(ans.get("text") or ans)) if text else "")
            per[shape] = per.get(shape, 0)
            limit = want_texts if text else want_shapes
            if (text and sig in seen) or per[shape] >= (limit if text else 1) or len(out.get(tool, [])) >= limit:
                continue
            seen.add(sig)
            per[shape] += 1
            out.setdefault(tool, []).append({"args": r.get("args"), **({"answer": ans} if ans is not None else {"error": err[:300]}),
                                             "from": "the live service, an earlier run"})
    return out


def asked_before(conversations_dir: Path, product_id: str) -> list[dict]:
    """One question per different answer this client's people gave in earlier runs, worded as it was when it worked.
    Only the questions are used: the answers must come from the people again. A person may answer by keyword, so a
    new wording can miss a rule that an old one reached (Larkspur run 4 missed the 300 euro approval this way).
    Questions about a later change order are left out: they quote it, and the new build would apply it too early
    (seen in the contract check of 2026-12-19)."""
    prefix = product_id.rsplit("-", 1)[0] + "-"
    best: dict[tuple, dict] = {}
    for f in sorted(conversations_dir.glob(f"{prefix}*.jsonl")):
        if f.stem == product_id:
            continue
        first_order = None
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            first_order = first_order or r.get("order_id")
            if r.get("order_id") != first_order or "change order" in str(r.get("question")).lower():
                continue
            if not (r.get("answer") and r.get("question") and r.get("persona_id")):
                continue
            k = (r["persona_id"], str(r["answer"]))
            if k not in best or len(r["question"]) < len(best[k]["question"]):
                best[k] = {"persona_id": r["persona_id"], "question": r["question"]}
    return list(best.values())


def _spread(seeds: list[dict]) -> list[dict]:
    """Seeds reordered so that different kinds of id (LK-1, LR-5, ...) come first, not five of one kind."""
    groups: dict[str, list[dict]] = {}
    for x in seeds:
        groups.setdefault(re.sub(r"\d+", "#", json.dumps(x, sort_keys=True, default=str)), []).append(x)
    out = []
    while any(groups.values()):
        out += [g.pop(0) for g in groups.values() if g]
    return out


def _has_text(answer: Any) -> bool:
    return isinstance(answer, dict) and (isinstance(answer.get("text"), str) or any(
        isinstance(v, dict) and isinstance(v.get("text"), str) and "customer" in v for v in answer.values()))


def blind_tools(found: dict) -> list[str]:
    """Read tools that take an argument and gave no record: never called, only errors, or only empty lists."""
    def record(x: dict) -> bool:
        a = x.get("answer")
        return bool(a) and not (isinstance(a, dict) and all(v in ([], {}, None, "", 0, False) for v in a.values()))
    by_name = {t.get("name"): t for t in found.get("tools", [])}
    return [n for n in found.get("read_tools", []) if ((by_name.get(n) or {}).get("inputSchema") or {}).get("required")
            and not any(record(x) for x in found.get("samples", {}).get(n, []))]


def ids_in_text(texts: list[str]) -> list[dict]:
    """Record ids people wrote in their answers ("try LK-900"), as seeds: each is tried as a ticket, an order, ..."""
    found = dict.fromkeys(m for t in texts for m in re.findall(r"\b[A-Za-z]{2,6}-\d{1,6}\b", t or ""))
    return [{"ticket_id": x, "order_id": x, "subscription_id": x, "customer_id": x} for x in list(found)[:8]]


def _harvest(value: Any, ids: dict[str, list[str]], parent: str = "") -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(v, (str, int)) and (k == "id" or k.endswith("_id") or k in ("email", "customer", "slug")):
                key = f"{parent}_id" if k == "id" and parent else k
                lst = ids.setdefault(key, [])
                if v != "" and str(v) not in lst and len(lst) < MAX_IDS:
                    lst.append(str(v))
            elif isinstance(v, list) and v and all(isinstance(x, str) for x in v) and re.search(r"(_ids|^ids|tickets|orders|subscriptions|customers)$", k):
                base = k.removesuffix("_ids").rstrip("s") if k != "ids" else (parent or "id")
                for x in v:   # a search answers a list of ids
                    _harvest({f"{base}_id": x}, ids)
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


def _next_args(required: list[str], props: dict, ids: dict, tool: str, tried: list) -> dict | None:
    """The next arguments not tried yet, or None when the known ids are used up."""
    for nth in range(3 * MAX_IDS):
        args = {r: _value_for(r, props.get(r) or {}, ids, tool, nth) for r in required}
        if None in args.values():
            return None
        if args not in tried:
            return args
    return None


def _value_for(arg: str, schema: dict, ids: dict[str, list[str]], tool: str, nth: int = 0):
    if "enum" in schema:
        return schema["enum"][0]
    if schema.get("type") == "integer":
        return 30 if re.search(r"day", arg) else None
    cands = ids.get(arg)
    if arg in ("query", "q", "search"):   # a search takes an id: an order's, then a customer's
        cands = (ids.get("order_id") or [])[:2] + (ids.get("customer") or ids.get("customer_id") or [])[:2]
    if not cands:
        stem = arg.removesuffix("_id")
        cands = ids.get(f"{stem}_id") or ids.get(stem) or next((v for k, v in ids.items() if stem and stem in k), None)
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
    write_json(repo.path / "context" / "payloads.json", found.get("payloads") or {})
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
