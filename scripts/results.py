"""Write RESULTS.md from the committed records, so every figure follows from a file.

    .venv/bin/python scripts/results.py [--products p1,p2] > RESULTS.md

Per product: cost and time per stage (from ledger/<product>.jsonl), per accepted change (the stages of each
change order), and per delivery (build and change cost over the deliveries in deliveries/<run>.jsonl that
the product served). Routing changes are read from docs/routing-changes.md (reason and measured effect).
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


# Products that read messages with ctx.read: those calls go to OpenRouter and are not in the ledger.
WITH_READER = ("larkspur-pantry-62566a91", "larkspur-pantry-9237f05d", "larkspur-pantry-f595547b")
READER = " The product's message reader is billed apart and not included (docs/routing-changes.md)."


def summary(pids: list[str]) -> list[str]:
    """One line per product that had a model-built version or a change: what a build, a change, a delivery cost."""
    out = ["## Summary", "", "| product | build USD | build stages s | accepted changes | USD per accepted change | deliveries | USD per delivery |",
           "|---|---|---|---|---|---|---|"]
    for pid in pids:
        led = load(ROOT / "ledger" / f"{pid}.jsonl")
        if not led or led[0]["run_id"].startswith("check"):
            continue
        ch = {e["order_id"] for e in led if e["stage"] == "analyse_change"}
        good = {o for o in ch if any(e["order_id"] == o and e["stage"] == "report_live" and e["outcome"] == "ok" for e in led)}
        build = [e for e in led if e["order_id"] not in ch]
        cost = sum(e["cost_usd"] for e in led)
        n = len([d for d in load(ROOT / "deliveries" / f"{led[0]['run_id']}.jsonl") if d.get("product_id") == pid])
        per = f"{sum(e['cost_usd'] for e in led if e['order_id'] in good) / len(good):.4f}" if good else "none"
        out.append(f"| {pid} | {sum(e['cost_usd'] for e in build):.4f} | {sum(e['duration_s'] for e in build):.0f} | "
                   f"{len(good)} of {len(ch)} | {per} | {n} | {f'{cost / n:.4f}' if n else 'none'} |")
    return out + ["", "Stage seconds are added up; stages that ran side by side (examine, implement) count twice. The Halden and",
                  "first contract-check products are hand-written, so their model cost is 0.", ""]


def load(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()] if path.exists() else []


def product_section(pid: str) -> list[str]:
    led = load(ROOT / "ledger" / f"{pid}.jsonl")
    if not led:
        return []
    run_id = led[0]["run_id"]
    orders: dict[str, list[dict]] = defaultdict(list)
    for e in led:
        orders[e["order_id"]].append(e)
    out = [f"## {pid}", "", f"Run `{run_id}`. Source: `ledger/{pid}.jsonl`"
           + (f", `deliveries/{run_id}.jsonl`" if (ROOT / "deliveries" / f"{run_id}.jsonl").exists() else "") + ".", ""]
    out += ["### Per stage", "", "| order | stage | harness | model | runs | tokens in | tokens out | cost USD | time s |",
            "|---|---|---|---|---|---|---|---|---|"]
    for oid, es in orders.items():
        by: dict[tuple, list[dict]] = defaultdict(list)
        for e in es:
            by[(e["stage"], e["harness"], e["model"])].append(e)
        for (stage, h, m), xs in by.items():
            out.append(f"| {oid} | {stage} | {h} | {m} | {len(xs)} | {sum(x['tokens_in'] for x in xs)} | "
                       f"{sum(x['tokens_out'] for x in xs)} | {sum(x['cost_usd'] for x in xs):.4f} | "
                       f"{sum(x['duration_s'] for x in xs):.1f} |")
    out += ["", "### Per order (the first build, then each accepted change)", "",
            "| order | stages | cost USD | stage time s | outcome |", "|---|---|---|---|---|"]
    totals = {}
    for oid, es in orders.items():
        cost = sum(e["cost_usd"] for e in es)
        t = sum(e["duration_s"] for e in es)
        totals[oid] = cost
        last = {e["stage"]: e["outcome"] for e in es}
        failed = [s for s, o in last.items() if o != "ok"]
        retried = sorted({e["stage"] for e in es if e["outcome"] != "ok"} - set(failed))
        ok = "failed: " + ", ".join(failed) if failed else "ok" + (f" (after a retry: {', '.join(retried)})" if retried else "")
        out.append(f"| {oid} | {len(es)} | {cost:.4f} | {t:.1f} | {ok} |")
    dels = [d for d in load(ROOT / "deliveries" / f"{run_id}.jsonl") if d.get("product_id") == pid]
    if dels:
        by_v: dict[str, list[dict]] = defaultdict(list)
        for d in dels:
            by_v[d["served_by_version"]].append(d)
        total = sum(totals.values())
        out += ["", "### Per delivery", "",
                f"{len(dels)} deliveries served, {sum(d['request_id'].startswith('webhook') for d in dels)} of them world "
                f"events. Build and change cost spread over them: {total:.4f} / {len(dels)} = "
                f"**{total / len(dels):.4f} USD per delivery**." + (READER if pid in WITH_READER else ""), "",
                "| version | deliveries | handled | deferred | rejected |", "|---|---|---|---|---|"]
        for v, ds in sorted(by_v.items()):
            c = defaultdict(int)
            for d in ds:
                c[d["status"]] += 1
            out.append(f"| {v} | {len(ds)} | {c['handled']} | {c['deferred']} | {c['rejected']} |")
    return out + [""]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--products", default="")
    a = ap.parse_args()
    pids = [p for p in a.products.split(",") if p] or sorted(p.stem for p in (ROOT / "ledger").glob("*.jsonl"))
    lines = ["# Results", "", "Generated by `scripts/results.py` from `ledger/` and `deliveries/`; do not edit by hand.",
             "Costs are what the Claude Code CLI reported per call (`total_cost_usd`). Time is wall-clock per stage.", ""]
    lines += summary(pids)
    for pid in pids:
        lines += product_section(pid)
    rc = ROOT / "docs" / "routing-changes.md"
    lines += ["## Routing changes", ""] + (rc.read_text().splitlines()[2:] if rc.exists() else ["None recorded yet."])
    print("\n".join(lines))


if __name__ == "__main__":
    main()
