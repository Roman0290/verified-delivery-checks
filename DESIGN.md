# Design

One harness process takes an order from Sim Hours, builds the product with agents, checks it with checks the
builders cannot see, runs it, serves its traffic, and ships changes while it keeps serving.

```
Sim Hours ──relay or HTTPS──▶ front door (harness/frontdoor.py)
                               ├─ submit_order ─▶ stage loop (harness/orders.py → harness/factory/pipeline.py)
                               │                   explore → discover → analyse → plan → examine ∥ implement
                               │                   → evaluate (gate, repair) → deploy → release
                               └─ deliver / webhooks ─▶ traffic channel (harness/traffic.py) ─▶ live version
                                                         (each version: its own process, from its own commit)
```

## Front door

`harness/frontdoor.py` implements Factory contract v1 (`describe`, `submit_order`, `order_status`, `deliver`)
once, for two transports: the relay (`harness/relay.py`, the laptop runs) and MCP over HTTPS with Standard
Webhooks signatures (`harness/server.py`, `harness/signing.py`, the sandbox image). `submit_order` answers at
once and starts the stage loop in the background; the same `order_id` within a run is one order. A repeated
`webhook-id` gets the first answer back. World events arrive as relay items, or over HTTPS at
`/webhooks/<run_id>`, checked with that run's `world.webhook_secret`.

## Discovery and the mold

`explore` lists the world's tools and calls the read-only ones on the practice copy. A tool is read-only when
its schema has no `idempotency_key`, so nothing changes. The saved answers show the builder and the examiner
the real data shapes. The factory token stays in the harness.

`discover` asks the people up to 58 of the 60 allowed questions (`harness/discovery.py`). It asks each
person's own suggested questions first, then questions a model writes from the brief and the people's roles,
one topic each. It follows up on answers that name another person, then runs a second model-written round
on what is still unclear. An open question to each person is planned last, and asked if the budget leaves room. Halden Trail keeps its hand-written
questions from the Wednesday runs. Every exchange is logged to `conversations/<product_id>.jsonl`.

`analyse` turns the order, the brief, the answers and the service schemas into the mold (`mold.json`,
rendered as `mold.md`, in the product repository). It holds the delivery kinds, the numbered rules with
their source (brief, a person, or **DEFAULT**), the evidence and the reason for each, the policy values,
the services, and the decisions. A rule nobody stated is marked DEFAULT with the reason it was chosen.
Every number is also a policy value, written to `policy/v1.json`.

## Stages and routing

| stage | harness | model | why |
|---|---|---|---|
| plan_questions, follow_up | Claude Code CLI, no tools | sonnet | reading a brief; cheap and fast |
| analyse, analyse_change | Claude Code CLI, no tools | sonnet | structured writing from text |
| implement, repair | Claude Code CLI as a coding agent | sonnet | writes and tests code in the repo |
| examine, examine_review | Claude Code CLI, no tools | opus | a second opinion: a different model from the builder, and the checks decide releases |
| explore, discover, plan, evaluate, deploy, release | none | none | plain code: no judgement needed |

Routes are in `harness/factory/models.py` (`ROUTES`). Any stage can be moved with
`HARNESS_MODEL_<STAGE>`. Each stage writes one ledger line (`ledger/<product_id>.jsonl`): harness,
model, tokens, cost, time, outcome and commit. A run budget (`SIMHOURS_BUDGET_USD` or
`HARNESS_BUDGET_USD`) and a kill file (`data/kill`) stop new model calls, and each call has its own
`--max-budget-usd`.

The product does not call a model. The builder writes the decisions as code (`logic.py`) on a
runtime the harness provides (`server.py`, `appkit/`). That runtime gives one answer per
`request_id`, a `deferred` answer when the world is slow with the work finished in the background,
whole-delivery retries on retryable errors, durable state, and policy files chosen by virtual time.

## Where the checks live, and how the builders are kept from them

- **Who writes them.** The examiner model writes the checks from the mold, the schemas and the practice
  answers. It never sees the product's code.
- **Where they live.** In `HARNESS_HOLDOUT_DIR` (default `data/holdout/<product_id>/checks.json`), inside
  the harness repository. Product repositories live outside it (`<harness>-work/products/<product_id>`, or
  `SIMHOURS_WORKDIR`).
- **What the builder can do.** It runs inside the product repository only. Read, Glob, Grep, Edit and Write
  are denied on the whole harness repository and the holdout folder. It has no shell except `python -m
  pytest`, `py_compile` and `ls`, and no web tools. Its environment carries no world token.
- **The audit.** Every builder run's full tool transcript is kept and searched for the holdout and harness
  paths. The result (`mentions`, `permission_denials`) goes in each gate record (`gates/<product_id>.jsonl`).
- **How a check runs.** It scripts the world's answers (`harness/factory/fakeworld.py`), starts the
  version's own `server.py` from the release commit, sends the check's deliveries, and compares the app's
  world calls and answers with what the rules require.
- **Money checks run more than once.** They run twice from a fresh start (pass^2). The first request is
  then sent again, and the last one is re-sent under a new request id: the money calls' idempotency keys
  must not grow.
- **The gate.** It releases only when every check passes. The builder gets a failure report naming the
  rules and what the app did, never the checks themselves, and up to `HARNESS_REPAIR_ROUNDS` (2) repair
  rounds. After that, the examiner may withdraw a check that contradicts the mold, and the reason is recorded.
  If checks still fail, `HARNESS_GATE_ON_FAIL=release` (the default) releases and records which checks
  failed; `stop` refuses the release instead.
- **Planted bugs.** After each release, numbers in the policy and comparisons in `logic.py` are mutated in a
  copy. The checks run on each mutant, and which ones were caught goes to `mutation/<product_id>.jsonl`.

## Deployment and the traffic channel

Each released version is a git worktree of its release commit, run as its own process on its own
port (`harness/deploy.py`) and health-checked before it gets traffic. `harness/traffic.py` passes each
`deliver` to the product's live version. It stores the first answer per `request_id`, so a repeat gets
that answer and changes nothing. It pins a request to the version that was live when it arrived, and
records that version in `deliveries/<run_id>.jsonl`. Every world write in a product carries an
idempotency key built from business ids, never from the request id, so a retry, a duplicate event or a
re-sent ticket cannot act twice.

## How a change goes live

A `submit_order` of kind `change` runs `analyse_change`: a model applies the order to the mold and writes
the next policy file (`policy/v2.json`). The builder runs only if the order needs a code change. The gate
then runs every existing check, each under its own policy version, so nothing that held before breaks.
The new version starts beside the old one, the traffic switches when it is healthy, and
`report_change_live` names the product commit. The old version stops only after its in-flight requests
finish, so no delivery is dropped during the switch. The policy schedule is by virtual time: cases
opened before the change keep the old policy, cases opened after it follow the new one.

With `HARNESS_CHANGE_GATE=fast` (the default), the change's own new checks are written alongside and run
on the live version as soon as they are ready. A failure opens an issue for a follow-up version. With
`full`, they gate the switch instead. That costs a few minutes of the shift.
