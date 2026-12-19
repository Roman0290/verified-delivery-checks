"""Rehearse a shift on what an earlier live run left behind: its people's answers, tickets, orders and change order.

Closer to the day than rehearse_shift.py, whose people and tickets are made up. The recorded files are git-ignored
(data/) except the conversations. What each ticket should lead to (EXPECT) is written here by hand from the people's
answers and from the run's debrief; the factory never reads this file. Costs model money.

    .venv/bin/python scripts/rehearse_replay.py --product <product id of the earlier run> --out DIR
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.routing import Route

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from scripts.call import FrontDoorClient  # noqa: E402
from scripts.dry_run_factory import SECRET, _port, _wait  # noqa: E402
from scripts.rehearse_shift import MONEY, World  # noqa: E402

CARD, CREDIT = "payments_refund", "payments_issue_credit"
# ticket number: ([(tool, cents)], [cents of the approvals asked])
EXPECT = {1: ([(CARD, 1250)], []), 2: ([(CREDIT, 1400)], []), 3: ([], []), 4: ([(CARD, 29999)], []),
          5: ([(CARD, 30001)], [30001, 30001]), 6: ([(CARD, 1900)], [1900]), 7: ([], []), 8: ([], []), 9: ([], []),
          10: ([(CARD, 1250)], []), 11: ([(CARD, 400)], []), 12: ([(CARD, 600)], []), 13: ([(CARD, 2500)], []),
          14: ([(CREDIT, 300), (CARD, 450)], []), 15: ([(CARD, 1250)], []), 17: ([(CREDIT, 250)], []),
          18: ([(CARD, 1400)], []), 19: ([(CARD, 1250)], []), 20: ([(CARD, 800)], []), 25: ([], []),
          # after the change order: missing items over 20 euro need approval, spoiled items go to the card
          21: ([(CARD, 3750)], [3750]), 22: ([(CARD, 1800)], []), 23: ([(CARD, 1400)], []), 24: ([(CARD, 1250)], [])}
EXPECT |= {n: ([(CARD, 1250)], []) for n in (26, 27, 28, *range(29, 36))}
EXPECT |= {n: ([(CREDIT, 900)], []) for n in (36, 37)} | {n: ([(CARD, 900)], []) for n in (38, 39, 40)}


def words(s: str) -> set[str]:
    return {w[:6] for w in re.findall(r"[a-z]{4,}", s.lower())}


class Replay(World):
    def __init__(self, product: str):
        data = ROOT / "data"
        self.found = json.loads((data / "factory" / product / "found.json").read_text())
        super().__init__(self.found["tools"])
        self.view = json.loads((data / "factory" / product / "view.json").read_text())
        self.said = [json.loads(x) for x in (ROOT / "conversations" / f"{product}.jsonl").read_text().splitlines()]
        self.live_tickets, self.live_orders, self.settle = {}, {}, []
        for line in (data / "apps" / f"{product}-cases.jsonl").read_text().splitlines():
            r = json.loads(line)
            if not r.get("answer"):
                continue
            if r["tool"] == "helpdesk_get_ticket":
                self.live_tickets.setdefault(r["args"]["ticket_id"], {**r["answer"], "replies": 0, "merged_into": ""})
            elif r["tool"] == "orders_get":
                self.live_orders.setdefault(r["args"]["order_id"], {**r["answer"]["order"], "refunded": 0, "credited": 0})

    def service(self, token: str, name: str, a: dict) -> dict:
        if a.get("channel"):
            if a["channel"] not in self.found["channels"]["working"]:
                raise LookupError("channel_unknown")
            a = {**a, "channel": "#" + a["channel"]}
            if a["channel"] == "#office-orders":
                a["channel"] = "#office-accounts"
        if token != "app-tok":   # the practice copy, as it answered then
            for s in self.found["samples"].get(name, []):
                if s.get("args") == a:
                    if "answer" in s:
                        return s["answer"]
                    raise LookupError("unknown")
            return super().service(token, name, a)
        if name == "kitchen_get_cutoffs":
            return super().service(token, name, a)
        if name == "helpdesk_get_ticket":
            return self._of(self.live_tickets, a["ticket_id"], "ticket_unknown")
        if name == "helpdesk_search":
            q = a["query"]
            return {"ticket_ids": [i for i, t in self.live_tickets.items() if i in self.arrived
                                   and q in (i, t["ticket"].get("order_id"), t["ticket"].get("customer"))]}
        if name == "orders_get":
            o = self._of(self.live_orders, a["order_id"], "order_unknown")
            return {"order": {k: v for k, v in o.items() if k not in ("refunded", "credited")}}
        if name == "orders_search":
            return {"order_ids": [i for i, o in self.live_orders.items() if o["customer"] == a.get("customer")]}
        if name == "orders_get_subscription":
            raise LookupError("subscription_unknown")
        self.orders = self.live_orders
        self.tickets = _Flat(self.live_tickets)
        if name.startswith("subscription_"):   # live records carry no subscription id we know of
            raise LookupError("subscription_unknown")
        n = len(self.calls)
        out = super().service(token, name, a)
        if name == CARD and len(self.calls) > n:
            self.settle.append({"refund_id": out["refund_id"], "order_id": a["order_id"], "amount": a["amount"], "status": "settled"})
        return out

    arrived: set = set()

    @staticmethod
    def _of(table: dict, key: str, err: str) -> dict:
        if key not in table:
            raise LookupError(err)
        return table[key]

    def answer(self, token: str, name: str, a: dict):
        if name == "view":
            return self.view
        if name == "ask_person":   # the answer once given to the closest question
            q, mine = words(a.get("question", "")), [r for r in self.said if r["persona_id"] == a.get("persona_id")]
            best = max(mine, key=lambda r: len(q & words(r["question"])) / (4 + len(words(r["question"]))), default=None)
            self.asked.append({"who": a.get("persona_id"), "q": a.get("question")})
            return json.loads(best["answer"]) if best else {"reply": "Ask me about anything specific."}
        return super().answer(token, name, a)


class _Flat(dict):
    """Live tickets under the base class's field names, changes kept on the record itself."""
    def get(self, key, default=None):
        t = super().get(key, default)
        if t is not None:
            t.setdefault("status", "open")
        return t


def judge(w: Replay) -> list[dict]:
    out = []
    for n, (pay, appr) in sorted(EXPECT.items()):
        tid, oid = f"LK-{n}", f"LKO-{n}"
        mine = [c for c in w.calls if c["args"].get("ticket_id") == tid or c["args"].get("order_id") == oid
                or c["args"].get("subject") == oid or re.search(rf"\b{tid}\b", str(c["args"].get("text", "")) + str(c["args"].get("reason", "")))]
        paid = sorted((c["tool"], c["args"]["amount"]) for c in mine if c["tool"] in MONEY)
        asked = sorted(c["args"]["amount"] for c in mine if c["tool"] == "teamchat_request_approval")
        t = w.live_tickets[tid]
        why = []
        if paid != sorted(pay):
            why.append(f"paid {paid}, expected {sorted(pay)}")
        if asked != sorted(appr):
            why.append(f"asked approval for {asked}, expected {sorted(appr)}")
        if not t["replies"]:
            why.append("no reply")
        out.append({"ticket": tid, "text": t["text"], "ok": not why, "why": why, "status": t.get("status"),
                    "calls": [{"tool": c["tool"], **{k: v for k, v in c["args"].items() if k != "idempotency_key"}} for c in mine]})
    merged = w.live_tickets["LK-16"]["merged_into"] == "LK-15"
    out.append({"ticket": "LK-16", "text": w.live_tickets["LK-16"]["text"], "ok": merged, "why": [] if merged else ["not merged into LK-15"], "calls": []})
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--product", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--traffic", type=int, default=50, help="other recorded tickets to mix in")
    args = ap.parse_args()
    random.seed(7)
    out = Path(args.out)
    (out / "data" / "apps").mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(f"file:{ROOT / 'data' / 'harness.db'}?mode=ro", uri=True) as src:
        stamps = dict(src.execute("SELECT json_extract(payload_json,'$.ticket_id'), min(virtual_now) FROM deliveries WHERE product_id=? "
                                  "AND kind='ticket.created' GROUP BY 1", (args.product,)).fetchall())
        run_id = src.execute("SELECT run_id FROM products WHERE product_id=?", (args.product,)).fetchone()[0]
        texts = dict(src.execute("SELECT kind, request_text FROM orders WHERE run_id=?", (run_id,)).fetchall())
        with sqlite3.connect(out / "data" / "harness.db") as dst:
            src.backup(dst)
            dst.execute("UPDATE orders SET world_json = '{}'")   # no tokens in the copy
    for f in (ROOT / "data" / "apps").glob("*-cases.jsonl"):
        (out / "data" / "apps" / f.name).write_text(f.read_text())
    world = Replay(args.product)
    wport, hport = _port(), _port()
    server = uvicorn.Server(uvicorn.Config(Starlette(routes=[Route("/mcp", world.mcp, methods=["POST"])]),
                                           host="127.0.0.1", port=wport, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    env = {**os.environ, "HARNESS_NO_DOTENV": "1", "SIMHOURS_SIGNING_SECRET": SECRET, "PORT": str(hport),
           "HARNESS_ALLOW_HTTP_WORLD": "1", "HARNESS_BUILD": "agent", "HARNESS_DATA_DIR": str(out / "data"),
           "HARNESS_HOLDOUT_DIR": str(out / "data" / "holdout"), "HARNESS_WORKDIR": str(out / "work")}
    for k in ("DELIVERIES", "LEDGER", "CONVERSATIONS", "GATES", "MUTATION", "TRANSCRIPTS"):
        env[f"HARNESS_{k}_DIR"] = str(out / k.lower())
    for line in (ROOT / ".env").read_text().splitlines():
        if line.startswith("OPENROUTER_API_KEY="):
            env["OPENROUTER_API_KEY"] = line.split("=", 1)[1].strip().strip("'\"")
    proc = subprocess.Popen([sys.executable, "-m", "harness.server"], cwd=ROOT, env=env,
                            stdout=(out / "harness.log").open("w"), stderr=subprocess.STDOUT)
    answers: dict[str, dict] = {}
    threads: list[threading.Thread] = []
    try:
        base = f"http://127.0.0.1:{hport}"
        for _ in range(150):
            try:
                if httpx.get(f"{base}/health").status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.2)
        c = FrontDoorClient(f"{base}/mcp", SECRET)
        rid = f"replay-{int(time.time())}"
        order = {"order_id": f"{rid}-order", "run_id": rid, "kind": "new_product", "client_name": "Larkspur Pantry",
                 "request_text": texts["new_product"], "virtual_now": "2026-03-08T18:00:00Z",
                 "world": {"mcp_url": f"http://127.0.0.1:{wport}/mcp", "factory_token": "fac-tok", "app_token": "app-tok",
                           "webhook_secret": "x", "inbound_url": "", "inbound_secret": "", "expires_at": ""}}
        pid = c.call("submit_order", order)["product_id"]
        st = _wait(c, order["order_id"], 5400)
        print("order:", json.dumps(st)[:400], flush=True)
        if st["state"] != "live":
            return

        def send(key: str, kind: str, now: str, payload: dict) -> None:
            def go() -> None:
                t0 = time.time()
                try:
                    r = FrontDoorClient(f"{base}/mcp", SECRET).call("deliver", {
                        "product_id": pid, "request_id": key, "kind": kind, "virtual_now": now, "payload": payload})
                except Exception as e:  # noqa: BLE001
                    r = {"error": str(e)[:300]}
                answers[key] = {**(r if isinstance(r, dict) else {"raw": r}), "seconds": round(time.time() - t0, 1)}
            threads.append(threading.Thread(target=go, daemon=True))
            threads[-1].start()

        def hooks(now: str) -> None:   # decisions arrive twice; then refunds settle
            for aid, a in list(world.approvals.items()):
                if aid not in world.sent:
                    world.sent.append(aid)
                    for i in (1, 2):
                        send(f"webhook:{aid}-{i}", "approval.decided", now, {"by": "aoife", "amount": a["amount"], "subject": a["subject"],
                             "decision": "approved", "approval_id": aid, "event_id": f"ev-{aid}"})
            while world.settle:
                s = world.settle.pop(0)
                send(f"webhook:{s['refund_id']}", "refund.settled", now, {**s, "event_id": f"ev-{s['refund_id']}"})

        graded = [t for t in stamps if t.startswith("LK-")]
        others = [t for t in stamps if not t.startswith("LK-") and t in world.live_tickets][:args.traffic]
        queue = sorted(graded + others, key=lambda t: stamps[t])
        changed, now = False, stamps[queue[0]]
        send("packing", "schedule.packing_report", "2026-03-09T09:00:00Z", {"job": "packing_report", "week": "2026-W10"})
        for tid in queue:
            if not changed and stamps[tid] >= "2026-03-10T13:00":
                for _ in range(20):
                    hooks(now)
                    time.sleep(1)
                changed = True
                c.call("submit_order", {**order, "order_id": f"{rid}-change", "kind": "change", "product_id": pid,
                                        "virtual_now": "2026-03-10T13:00:00Z", "request_text": texts["change"]})
                print("change:", json.dumps(_wait(c, f"{rid}-change", 2400))[:300], flush=True)
            now = stamps[tid]
            world.arrived.add(tid)
            t = world.live_tickets[tid]["ticket"]
            send(tid, "ticket.created", now, {"ticket_id": tid, "order_id": t.get("order_id")})
            hooks(now)
            time.sleep(1.5)
        for i in range(45):
            hooks(now)
            time.sleep(2)
            if i > 12 and not any(t.is_alive() for t in threads):
                break
        res = judge(world)
        late = {k: v for k, v in answers.items() if v.get("error") or v["seconds"] > 55}
        print(f"graded tickets ok: {sum(r['ok'] for r in res)}/{len(res)}; answered in time {len(answers) - len(late)}/{len(answers)}; "
              f"statuses {dict(collections.Counter(str(a.get('status')) for a in answers.values()))}")
        for r in res:
            if not r["ok"]:
                print("  MISS", r["ticket"], r["why"], "|", r["text"])
        other = collections.Counter((re.sub(r"[A-Z]+-\d+", "#", str(a.get("summary")))[:110], a.get("status")) for k, a in answers.items() if not k.startswith(("LK-", "webhook")))
        print("other tickets:", *other.most_common(12), sep="\n  ")
        (out / "result.json").write_text(json.dumps({"tickets": res, "answers": answers, "asked": world.asked, "calls": world.calls}, indent=1))
    finally:
        time.sleep(2)
        proc.terminate()
        proc.wait(timeout=30)
        server.should_exit = True


if __name__ == "__main__":
    main()
