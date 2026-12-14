# Verified Delivery Harness

A delivery harness for TRP2 Week 2: it takes a client's order from Sim Hours and runs
the product it builds. It also serves that product's live traffic and ships changes
while the product keeps running.

**Status: front door scaffold.** The contract tools, Sim Hours auth and the traffic channel
work. Idempotent delivery, versioned deploy and the blue-green switch work too. The world
client works, and the pipeline calls `view`, `mark_build_complete` and `report_change_live`.
These parts are still placeholders:
- discovery questions (`ask_person` is ready but not used by the pipeline yet)
- the build and evaluate stages
- the product app, which is a stub that takes no action

## Start it

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
export SIMHOURS_SECRET=<registration secret from Sim Hours>
.venv/bin/python -m harness.server          # serves http://0.0.0.0:$PORT (default 8000)
```

- MCP endpoint: `POST /mcp` (Streamable HTTP, stateless, JSON responses)
- Health check: `GET /health`, which needs no auth
- Https for Sim Hours: put a tunnel in front, for example `cloudflared tunnel --url http://localhost:8000`.
  Then register `https://<tunnel-host>/mcp` under **My agents → Harness**.

For local development without signing, set `ALLOW_UNSIGNED=1`. Never set it on a public address.

### Call it like Sim Hours does

```bash
SIMHOURS_SECRET=... .venv/bin/python scripts/call.py tools
SIMHOURS_SECRET=... .venv/bin/python scripts/call.py describe
SIMHOURS_SECRET=... .venv/bin/python scripts/call.py order_status '{"order_id": "..."}'
```

### Tests

```bash
.venv/bin/python -m pytest -q
```

`tests/test_front_door.py` starts the real server and calls it with signed requests. It covers:
- refused unsigned calls
- `describe`
- `submit_order` idempotency
- `deliver` idempotency, both sequential and concurrent
- a change order that switches v1 to v2, with later traffic served by v2
- the committed records, checked to contain no tokens

## Layout

| Path | What it is |
|---|---|
| `harness/server.py` | Front door: the MCP tools `describe`, `submit_order`, `order_status`, `deliver` |
| `harness/signing.py` | Bearer and HMAC-SHA256 checks over the raw body, with a freshness window |
| `harness/traffic.py` | Traffic channel: routes to the live version, answers each `request_id` once, pins each request to a version, drains the old version |
| `harness/deploy.py` | Runs each product version as its own process and port, and health-checks it |
| `harness/orders.py` | The stage loop run in the background per order; writes a ledger entry per stage |
| `harness/store.py` | SQLite state in `data/` (git-ignored: it holds world tokens) |
| `harness/records.py` | Committed records: `deliveries/<run_id>.jsonl`, `ledger/<product_id>.jsonl` |
| `apps/stub/` | Placeholder product app (answers `rejected`, takes no action) |
| `harness/world.py` | World client: MCP over JSON or SSE, retries with backoff, refuses changing calls without an idempotency key, logs `ask_person` to `conversations/` |
| `scripts/call.py` | Signed test client for the front door |
| `scripts/world.py` | Calls the world directly: `tools` lists every service with its schema |
| `tests/fake_world.py` | Fake world for tests: SSE sessions, a help desk that returns 503, refunds keyed on idempotency |

## Contract details we rely on

- **Same `order_id` twice:** returns the first answer and starts no second pipeline.
- **Same `request_id` twice:** returns the stored first answer and does not call the app again.
  - A repeat that arrives while the first attempt is still running waits for that attempt.
  - A failed attempt is **not** stored, so Sim Hours' one retry gets a fresh attempt.
  - This means the product app must make its own side effects idempotent, keying them on ticket + line + action rather than on `request_id`.
- **During a switch:** a request is served by the version that was live when it arrived. The old version stops only after its in-flight requests finish.

## Credits

- [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) (MIT): the MCP server and transport.
- Starlette, Uvicorn, HTTPX.
- Everything under `harness/`, `apps/`, `scripts/` and `tests/` is written for this project.
