# Verified Delivery Harness

A delivery harness for TRP2 Week 2: it takes a client's order from Sim Hours and runs
the product it builds. It also serves that product's live traffic and ships changes
while the product keeps running.

**Status: front door scaffold.** The contract tools over relay and HTTPS (Standard Webhooks),
and the traffic channel work. Idempotent delivery, versioned deploy and the blue-green switch work too. The world
client works, and the pipeline calls `view`, `mark_build_complete` and `report_change_live`.
These parts are still placeholders:
- discovery questions (`ask_person` is ready but not used by the pipeline yet)
- the build and evaluate stages
- the product app is the hand-written refund desk (`apps/refund_desk/`), not yet built by agents

## Start it

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

Secrets go in `.env` (git-ignored, read at start; real environment variables win):

```bash
printf 'SIMHOURS_RELAY_KEY=%s\n' 'swrelay.v1...' > .env && chmod 600 .env
```

### Relay transport (laptop, behind NAT): recommended

Register under **My agents → Endpoints → New endpoint**, contract `factory@1.0.0`, transport **Relay**.
Save the shown-once `swrelay.v1...` key as `SIMHOURS_RELAY_KEY`. Then:

```bash
.venv/bin/python -m harness.relay
```

The harness connects out to `SIMHOURS_RELAY_URL` (default `https://simhours.10academy.org/api/mcp/relay`)
and loops `endpoint_inbox_next → endpoint_inbox_ack → handle → endpoint_reply`. No tunnel or public URL.
World webhooks (`approval.decided`, `refund.settled`) arrive the same way. Raw items, with tokens
blanked, are logged to `data/relay/inbox.jsonl` (git-ignored).

### Pause before deploy, to apply discovery (optional)

```bash
HOLD_BEFORE_DEPLOY=1 .venv/bin/python -m harness.relay
```

After discovery, the harness writes the answers to `data/discovery/<order_id>.md` and waits before deploy
(Phase 1's clock is frozen). Change the app as [docs/discovery-cheatsheet.md](docs/discovery-cheatsheet.md)
says, run the tests, commit, then `touch data/release-go`. It waits while `apps/` or `harness/` has
uncommitted changes, so the release names the code that runs, and goes on by itself after `HOLD_MAX_S`
(default 14400 s). The ledger records the pause and the commit before and after.

### HTTPS transport (public host or tunnel)

Register the public `https://<host>/mcp` URL and save the shown-once `whsec_...` secret as
`SIMHOURS_SIGNING_SECRET`. Then `.venv/bin/python -m harness.server` (port `$PORT`, default 8000).
Every call must carry valid Standard Webhooks headers (`webhook-id`, `webhook-timestamp`,
`webhook-signature`), at most 5 minutes off. A repeated `webhook-id` gets the first answer back.
Not done yet for HTTPS: a `webhook_url` for world webhooks (use the relay).

For local development without signing, set `ALLOW_UNSIGNED=1`. Never set it on a public address.

### Call it like Sim Hours does (HTTPS)

```bash
SIMHOURS_SIGNING_SECRET=whsec_... .venv/bin/python scripts/call.py tools
SIMHOURS_SIGNING_SECRET=whsec_... .venv/bin/python scripts/call.py describe
SIMHOURS_SIGNING_SECRET=whsec_... .venv/bin/python scripts/call.py order_status '{"order_id": "..."}'
```

### Tests

```bash
.venv/bin/python -m pytest -q
```

`tests/test_relay.py` drives the relay loop with a fake relay (health, calls, re-offered items, webhooks, errors).
`tests/test_front_door.py` starts the real server and calls it with signed requests. It covers:
- refused unsigned, badly signed and stale calls
- a retry with the same `webhook-id` getting the first answer back
- `describe`
- `submit_order` idempotency
- `deliver` idempotency, both sequential and concurrent
- a change order that switches 1.0.0 to 1.1.0, with later traffic served by 1.1.0
- the committed records, checked to contain no tokens

## Layout

| Path | What it is |
|---|---|
| `harness/frontdoor.py` | Front door behaviour, shared by both transports: `describe`, `submit_order`, `order_status`, `deliver`, world webhooks |
| `harness/relay.py` | Relay transport: polls the Sim Hours relay, answers each item, stores first answers per message |
| `harness/server.py` | HTTPS transport: the same tools as an MCP Streamable HTTP server |
| `harness/signing.py` | Standard Webhooks check over the raw body (5-minute window), first-answer cache per `webhook-id` |
| `harness/traffic.py` | Traffic channel: routes to the live version, answers each `request_id` once, pins each request to a version, drains the old version |
| `harness/deploy.py` | Runs each product version as its own process and port, and health-checks it |
| `harness/orders.py` | The stage loop run in the background per order; writes a ledger entry per stage |
| `harness/store.py` | SQLite state in `data/` (git-ignored: it holds world tokens) |
| `harness/records.py` | Committed records: `deliveries/<run_id>.jsonl`, `ledger/<product_id>.jsonl` |
| `apps/stub/` | Placeholder product app (answers `rejected`, takes no action) |
| `apps/refund_desk/` | Halden Trail refund desk, **hand-written** (not generated by the harness): `policy.py` (v1, v2 as data), `engine.py` (pure decision, cents), `extract.py` (ticket text to facts, keyword-based), `services.py` (every world call; arguments fitted to the real schemas), `desk.py` (plans, approvals, exactly-once keys), `state.py` (SQLite shared by all versions), `app.py` (HTTP) |
| `scripts/mutate_engine.py` | Plants bugs in the engine and records which tests catch them in `mutation/<timestamp>.jsonl` |
| `harness/world.py` | World client: MCP over JSON or SSE, retries with backoff, refuses changing calls without an idempotency key, logs `ask_person` to `conversations/` |
| `scripts/call.py` | Signed test client for the front door |
| `scripts/world.py` | Calls the world directly: `tools` lists every service with its schema |
| `scripts/capture_practice.py` | Phase 1 only: saves the practice copy's raw answers to `data/views/practice/`; `--writes` also makes changing calls, then `practice_reset` |
| `tests/test_real_world_shapes.py` | The refund desk on answers saved from the real world, every call checked against the real schemas |
| `tests/fake_world.py` | Fake world for tests: SSE sessions, a help desk that returns 503, refunds keyed on idempotency |

## Contract details we rely on

- **Versions** are `1.0.0` for the first release, then `1.1.0`, `1.2.0` per change. `order_status.release` is that string.
- **Check contract** sends a synthetic `world.mcp_url`. World calls are made only to `https://` world addresses; otherwise the stub app is deployed and nothing is reported.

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
