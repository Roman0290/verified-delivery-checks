# Verified Delivery Harness

A delivery harness for TRP2 Week 2: it takes a client's order from Sim Hours and runs
the product it builds. It also serves that product's live traffic and ships changes
while the product keeps running.

**Status.** The front door works over the relay and over HTTPS. So do the traffic channel, versioned deploy
with a blue-green switch, and exactly-once delivery. The **factory** (`harness/factory/`) builds a product with
agents and gates it on holdout checks written by a different model. It builds the Larkspur Pantry product
(Friday); the runs are in RELEASES.md. Two rehearsals run it on made-up clients. The Halden Trail runs (Wednesday) used the
**hand-written** refund desk in `apps/refund_desk/`; see RELEASES.md and CLAIMS.md.

How it is built: [DESIGN.md](DESIGN.md). What each run did: [RELEASES.md](RELEASES.md). Cost and time:
[RESULTS.md](RESULTS.md). What we claim, with the file behind each claim, and what does not work: [CLAIMS.md](CLAIMS.md).

## Coding harnesses and models

| registered | used for |
|---|---|
| Claude Code CLI (`claude -p`), coding harness | every model call: plain answers (no tools) and the builder agent (file tools in the product repo) |
| `sonnet` (Claude Sonnet) | discovery questions, the mold, change orders, the builder and its repairs |
| `anthropic/claude-sonnet-5.5`, `anthropic/claude-opus-5.5` (OpenRouter) | the same stages, only while the Claude login is at its usage limit |
| `anthropic/claude-haiku-5.5` (OpenRouter) | inside a product: reads what a customer's message says (`ctx.read`) |
| `opus` (Claude Opus) | the examiner: holdout checks and their review (a different model from the builder) |

Routes are in `harness/factory/models.py`. Override one stage with `HARNESS_MODEL_<STAGE>=<model>`.
Models come from the CLI's own login locally, and from `SIMHOURS_MODEL_ANTHROPIC_BASE_URL` with
`SIMHOURS_MODEL_API_KEY` in the sandbox. The budget comes from `SIMHOURS_BUDGET_USD` or `HARNESS_BUDGET_USD`,
and `touch data/kill` stops new model calls. `HARNESS_BUILD=handwritten` runs the hand-written refund desk instead.

## Start it

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

Secrets go in `.env` (git-ignored, read at start; real environment variables win):

```bash
printf 'SIMHOURS_RELAY_KEY=%s\n' 'swrelay.v1...' > .env && chmod 600 .env
```

Optional in `.env`: `OPENROUTER_API_KEY` (the products' message reader; without it they read by keywords),
`GITHUB_TOKEN` and `GITHUB_OWNER` (product repositories on GitHub).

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

### Product repositories

Each product gets its own git repository, made under the harness's identity
(`verified-delivery-harness[bot]`) in `HARNESS_WORKDIR`. That is `SIMHOURS_WORKDIR` in the sandbox, and
`../verified-delivery-checks-work/` otherwise, outside this repository so the builder can be denied all of
it. Each repository holds the mold, the code, `issues/`, and commits naming their issue and run. To
publish:
- **GitHub:** set `GITHUB_TOKEN` (a GitHub App installation token or a bot's token with repo scope) and
  `GITHUB_OWNER`. The harness then creates the repository and opens its issues there.
- **Any git remote:** set `PRODUCT_GIT_REMOTE` (a URL with `{product_id}`) or `SIMHOURS_GIT_REMOTE`.

### Sandbox image (Final 2)

```bash
docker build --platform linux/amd64 -t verified-delivery-harness .
docker run -p 8080:8080 -e SIMHOURS_SIGNING_SECRET=whsec_... verified-delivery-harness
```

The entrypoint serves the HTTPS front door on `$PORT`. Set `HARNESS_PUBLIC_URL` so releases name a
`webhook_url` (`<url>/webhooks/<run_id>`).

### Factory dry run (costs model money, about $2.50 and 10 minutes)

```bash
.venv/bin/python scripts/dry_run_factory.py --out /tmp/dry
```

### Shift rehearsal (about $4 and 25 minutes)

A look-alike of the Friday client with a shift's load: slow services, a stall, repeats, approvals, a change order.
It compares each ticket's effect with what the client's (made-up) answers imply. It needs the service schemas
saved by an earlier run.

```bash
.venv/bin/python scripts/rehearse_shift.py --found data/factory/<product_id>/found.json --out /tmp/shift
```

### Replay rehearsal (about $4 and 20 minutes)

The same, on what an earlier live run left behind: its people's answers, its tickets and orders, its change order.

```bash
.venv/bin/python scripts/rehearse_replay.py --product <product_id> --out /tmp/replay
```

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
| `harness/factory/` | The factory: `models.py` (routing, budget), `repo.py` (product repos, issues), `explore.py` (practice samples, scaffold), `mold.py` (questions, mold, change), `builder.py` (coding agent, audit), `examiner.py` + `fakeworld.py` (holdout checks, gate, planted bugs), `pipeline.py` (stage loop), `template/` (product runtime) |
| `evidence/` | Debriefs as pasted from Sim Hours, rehearsal outputs, the message reader measurements |
| `molds/`, `checks/` | Copies of each closed run's mold, policies and holdout checks, with a table of the rules each check covers (`scripts/publish_records.py`) |
| `gates/`, `mutation/`, `transcripts/` | Committed records: gate decisions, planted-bug results, model calls and builder transcripts |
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

Reused, not ours:
- [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) (MIT): the MCP server and transport.
- Starlette, Uvicorn, HTTPX, pytest.
- [Claude Code](https://docs.anthropic.com/en/docs/claude-code) CLI: the coding harness the factory drives.
  It is installed in the image, not vendored.
- Standard Webhooks (signing scheme) and mutation testing (DeMillo et al. 1978) as published techniques.

Ours: everything under `harness/` (including `harness/factory/` and its product template), `apps/`,
`scripts/` and `tests/`, written for this project with an AI coding assistant. Code inside product
repositories is written by the factory's builder agent, except `server.py`, `appkit/` and `CONTRACT.md`,
which the harness copies from `harness/factory/template/`.
