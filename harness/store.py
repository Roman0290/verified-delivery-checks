"""SQLite state for the harness: orders, products, versions, deliveries.

data/harness.db holds world tokens, so data/ is git-ignored. The committed records
(deliveries/*.jsonl, ledger/*.jsonl) never contain tokens.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id      TEXT PRIMARY KEY,
    run_id        TEXT NOT NULL,
    kind          TEXT NOT NULL,          -- new_product | change
    product_id    TEXT NOT NULL,
    client_name   TEXT,
    request_text  TEXT,
    world_json    TEXT,                   -- {mcp_url, factory_token, app_token, expires_at}: secret
    virtual_now   TEXT,
    model_gateway_json TEXT,
    state         TEXT NOT NULL,          -- queued|discovering|building|testing|deploying|live|failed
    stage         TEXT,
    note          TEXT,
    release_json  TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS products (
    product_id    TEXT PRIMARY KEY,
    run_id        TEXT NOT NULL,
    client_name   TEXT,
    live_version  TEXT,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS versions (
    product_id    TEXT NOT NULL,
    version       TEXT NOT NULL,
    url           TEXT,
    pid           INTEGER,
    commit_sha    TEXT,
    state         TEXT NOT NULL,          -- starting|healthy|live|draining|stopped|failed
    created_at    TEXT NOT NULL,
    PRIMARY KEY (product_id, version)
);
CREATE TABLE IF NOT EXISTS deliveries (
    request_id    TEXT PRIMARY KEY,
    product_id    TEXT NOT NULL,
    kind          TEXT,
    virtual_now   TEXT,
    payload_json  TEXT,
    status        TEXT NOT NULL,          -- handled|deferred|rejected
    summary       TEXT,
    served_by_version TEXT,
    result_json   TEXT NOT NULL,          -- the exact answer we returned; a repeat gets this back
    received_at   TEXT NOT NULL,
    answered_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS webhook_responses (
    webhook_id    TEXT PRIMARY KEY,       -- Sim Hours message id (HTTPS webhook-id or relay message)
    response_json TEXT NOT NULL,          -- the first successful answer; a repeat gets it back
    created_at    TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()

    def _one(self, sql: str, *args: Any) -> dict | None:
        with self._lock:
            row = self._db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def _exec(self, sql: str, *args: Any) -> None:
        with self._lock:
            self._db.execute(sql, args)

    # ---- orders -------------------------------------------------------------------------
    def get_order(self, order_id: str) -> dict | None:
        return self._one("SELECT * FROM orders WHERE order_id = ?", order_id)

    def unfinished_orders(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM orders WHERE state NOT IN ('live', 'failed') ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    def orders_for_product(self, product_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM orders WHERE product_id = ? ORDER BY created_at, rowid",
                                    (product_id,)).fetchall()
        return [dict(r) for r in rows]

    def retire_order_of_other_run(self, order_id: str, run_id: str) -> bool:
        """Sim Hours reuses order ids across runs (every Halden run sends halden-order-1). An order
        is one order only within its run: a row left by another run is renamed order_id@run_id so
        the new run's order is new. Returns True if a row was renamed."""
        with self._lock:
            cur = self._db.execute("UPDATE orders SET order_id = order_id || '@' || run_id "
                                   "WHERE order_id = ? AND run_id != ?", (order_id, run_id))
            return cur.rowcount > 0

    def insert_order_if_new(self, order: dict) -> bool:
        """Insert; return False if the order_id already exists (same order twice is one order)."""
        ts = now_iso()
        with self._lock:
            cur = self._db.execute(
                """INSERT OR IGNORE INTO orders (order_id, run_id, kind, product_id, client_name, request_text,
                   world_json, virtual_now, model_gateway_json, state, stage, note, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,'queued','received','order received',?,?)""",
                (order["order_id"], order["run_id"], order["kind"], order["product_id"], order.get("client_name"),
                 order.get("request_text"), json.dumps(order.get("world") or {}), order.get("virtual_now"),
                 json.dumps(order.get("model_gateway")) if order.get("model_gateway") else None, ts, ts),
            )
            return cur.rowcount == 1

    def update_order(self, order_id: str, *, state: str | None = None, stage: str | None = None,
                     note: str | None = None, release: dict | None = None) -> None:
        sets, args = ["updated_at = ?"], [now_iso()]
        for col, val in (("state", state), ("stage", stage), ("note", note)):
            if val is not None:
                sets.append(f"{col} = ?")
                args.append(val)
        if release is not None:
            sets.append("release_json = ?")
            args.append(json.dumps(release))
        self._exec(f"UPDATE orders SET {', '.join(sets)} WHERE order_id = ?", *args, order_id)

    # ---- products and versions ----------------------------------------------------------
    def ensure_product(self, product_id: str, run_id: str, client_name: str | None) -> None:
        self._exec("INSERT OR IGNORE INTO products (product_id, run_id, client_name, created_at) VALUES (?,?,?,?)",
                   product_id, run_id, client_name, now_iso())

    def get_product(self, product_id: str) -> dict | None:
        return self._one("SELECT * FROM products WHERE product_id = ?", product_id)

    def set_live_version(self, product_id: str, version: str) -> None:
        self._exec("UPDATE products SET live_version = ? WHERE product_id = ?", version, product_id)

    def next_version(self, product_id: str) -> str:
        """Release versions as the contract shows them: 1.0.0 first, then 1.1.0, 1.2.0 per change."""
        with self._lock:
            n = self._db.execute("SELECT COUNT(*) FROM versions WHERE product_id = ?", (product_id,)).fetchone()[0]
        return f"1.{n}.0"

    def upsert_version(self, product_id: str, version: str, **cols: Any) -> None:
        self._exec("INSERT OR IGNORE INTO versions (product_id, version, state, created_at) VALUES (?,?,'starting',?)",
                   product_id, version, now_iso())
        if cols:
            sets = ", ".join(f"{k} = ?" for k in cols)
            self._exec(f"UPDATE versions SET {sets} WHERE product_id = ? AND version = ?",
                       *cols.values(), product_id, version)

    def get_version(self, product_id: str, version: str) -> dict | None:
        return self._one("SELECT * FROM versions WHERE product_id = ? AND version = ?", product_id, version)

    # ---- deliveries ---------------------------------------------------------------------
    def retire_delivery_of_other_product(self, request_id: str, product_id: str) -> None:
        """Request ids (ticket ids) repeat across runs; a stored answer counts only for its product."""
        self._exec("UPDATE deliveries SET request_id = request_id || '@' || product_id "
                   "WHERE request_id = ? AND product_id != ?", request_id, product_id)

    def get_delivery(self, request_id: str) -> dict | None:
        return self._one("SELECT * FROM deliveries WHERE request_id = ?", request_id)

    def save_delivery(self, rec: dict) -> bool:
        """Store the first answer for a request_id. Returns False if one was already stored."""
        with self._lock:
            cur = self._db.execute(
                """INSERT OR IGNORE INTO deliveries (request_id, product_id, kind, virtual_now, payload_json, status,
                   summary, served_by_version, result_json, received_at, answered_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (rec["request_id"], rec["product_id"], rec.get("kind"), rec.get("virtual_now"),
                 json.dumps(rec.get("payload")), rec["status"], rec.get("summary"), rec.get("served_by_version"),
                 json.dumps(rec["result"]), rec["received_at"], rec["answered_at"]),
            )
            return cur.rowcount == 1

    # ---- repeated Sim Hours messages ----------------------------------------------------
    def get_webhook_response(self, webhook_id: str) -> dict | None:
        r = self._one("SELECT response_json FROM webhook_responses WHERE webhook_id = ?", webhook_id)
        return json.loads(r["response_json"]) if r else None

    def save_webhook_response(self, webhook_id: str, response: dict) -> None:
        self._exec("INSERT OR IGNORE INTO webhook_responses VALUES (?,?,?)",
                   webhook_id, json.dumps(response), now_iso())

    def payloads_for_client(self, product_id: str, limit: int = 60) -> list[dict]:
        """Payloads of earlier runs' deliveries for the same client (product ids are <client>-<run hash>)."""
        prefix = product_id.rsplit("-", 1)[0] + "-"
        with self._lock:
            rows = self._db.execute("SELECT payload_json FROM deliveries WHERE substr(product_id, 1, ?) = ? "
                                    "AND product_id != ? AND kind = 'ticket.created' ORDER BY received_at LIMIT ?",
                                    (len(prefix), prefix, product_id, limit)).fetchall()
        return [json.loads(r["payload_json"]) for r in rows]

    def payload_examples(self, product_id: str) -> dict[str, dict]:
        """One payload of each delivery kind seen in earlier runs of the same client."""
        prefix = product_id.rsplit("-", 1)[0] + "-"
        with self._lock:
            rows = self._db.execute("SELECT kind, max(payload_json) AS p FROM deliveries WHERE "
                                    "substr(product_id, 1, ?) = ? AND product_id != ? GROUP BY kind",
                                    (len(prefix), prefix, product_id)).fetchall()
        return {r["kind"]: json.loads(r["p"]) for r in rows}

    def product_for_run(self, run_id: str) -> dict | None:
        """The product a run built (one product per run)."""
        return self._one("SELECT * FROM products WHERE run_id = ? ORDER BY created_at DESC LIMIT 1", run_id)
