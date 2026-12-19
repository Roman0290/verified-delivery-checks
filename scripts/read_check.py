"""How well do models read customers' messages? The rehearsal's messages, each with the request it makes.

    .venv/bin/python scripts/read_check.py [model ...]      # needs OPENROUTER_API_KEY; about $0.01 a model
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import harness.config  # noqa: E402,F401 - reads .env
from harness.factory.template.appkit.reader import Reader  # noqa: E402
from scripts.rehearse_shift import HARD, KINDS  # noqa: E402

WANT = {"skip_late": "skip", "skip_thu_after": "skip", "office_cancel": "cancel", "address_late": "address",
        "swap_allergen": "swap", "missing_big": "missing", "missing_after": "missing", "spoiled_nophoto": "spoiled",
        "spoiled_after": "spoiled"}
SHAPE = {"type": "object", "properties": {"requests": {"type": "array", "items": {"type": "object", "properties": {
    "kind": {"enum": ["skip", "pause", "cancel", "address", "swap", "missing", "spoiled", "other"]},
    "meals": {"type": "array", "items": {"type": "string"}}, "photo": {"type": "boolean"},
    "until_week": {"type": "string"}}}}, "illness": {"type": "boolean"}}}
WHAT = ("A customer of a meal box company wrote. Which requests do they make? skip = no box for one week; pause = stop "
        "for some weeks; cancel = end it for good; address = a new delivery address; swap = another meal; missing = a "
        "meal did not arrive; spoiled = a meal arrived bad. illness = someone was ill or had a reaction. Meals in the "
        "box: lentil dal, fish pie, veg chilli, tomato orzo. Today is 2026-03-09, week 2026-W11.")


async def main() -> None:
    cases = [(k, t) for k in KINDS for t in [*KINDS[k][2], *HARD.get(k, [])]]
    for model in sys.argv[1:] or ["anthropic/claude-haiku-5.5"]:
        r = Reader(model=model)
        t0 = time.time()
        got = await asyncio.gather(*(r.read(t, WHAT, SHAPE) for _, t in cases))
        bad = []
        for (kind, text), out in zip(cases, got):
            want = WANT.get(kind, kind)
            kinds = [x.get("kind") for x in (out or {}).get("requests") or [] if isinstance(x, dict)]
            ok = bool(out) and (out.get("illness") is True if kind == "ill" else want in kinds and not out.get("illness"))
            if ok and want == "spoiled":
                photo = any(x.get("photo") for x in out["requests"])
                ok = photo == (kind != "spoiled_nophoto")
            if not ok:
                bad.append((kind, text, out))
        print(f"{model}: {len(cases) - len(bad)}/{len(cases)} read right, {time.time() - t0:.0f} s in all")
        for b in bad:
            print("   ", *b)
        await r.aclose()


if __name__ == "__main__":
    asyncio.run(main())
