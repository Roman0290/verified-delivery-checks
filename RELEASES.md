# Releases

One entry per Sim Hours run. Each names the run, the commit that ran, the versions that went live,
the score (debriefs: `evidence/debriefs/`), and what was learned. Runs that did not count are said so; none is claimed that did not happen.

## Summary

**Friday's client, Larkspur Pantry** (final): the product is built by the factory's agents. Best so far: run 3, composite 70.

| run | date (UTC) | harness commit | composite | note |
|---|---|---|---|---|
| Larkspur 1 `01a28baa` | 2026-12-19 00:19 | `00a7f40` | 41 | no questions reached the people; built on defaults |
| Larkspur 2 `01a28c0c` | 2026-12-19 02:05 | `604cd07` | none | the world's server was frozen; nothing was built |
| Larkspur 3 `01a28cf2` | 2026-12-19 06:17 | `5548900` | 70 | record shapes misread; change order failed on a usage limit |
| Larkspur 4 `01a28de2` | 2026-12-19 10:39 | `939e4ac` | 57 | 11 of 11 tickets answered in time were right; 195 of 301 deliveries were not answered in time |
| Larkspur 5 `01a28f10` | 2026-12-19 16:09 | `343013a` | 55 | change built and live; the world was slow, then down: the app could act on 6 of the 40 LK tickets, all 6 right |

**Wednesday's client, Halden Trail** (interim): the product is hand-written. 5 runs were allowed (raised from 3 on
2026-12-16) and one submission. **Submitted: run 3, composite 93, commit `abd8aa5` (git tag `run3-final`).**

| run | date (UTC) | commit | composite | note |
|---|---|---|---|---|
| attempt 1 `01a27a62` | 2026-12-15 15:47 | `b620b94` (+ uncommitted, see below) | 42 | crashes on the real data shape |
| attempt 2 `01a27ae2` | 2026-12-15 | — | 0 | order id reused across runs: no app built |
| contract check `01a27e89` | 2026-12-16 11:08 | `abd8aa5` | 50 | free check scenario, does not count |
| **run 3 `01a27eab`** | **2026-12-16 11:46** | **`abd8aa5`** | **93** | **submitted as final** |
| run 4 `01a27ed6` | 2026-12-16 12:32 | `5dd7b8d` | 87 | better discovery; slow world left 11 tickets unfinished |

## Halden Trail, attempt 1 of 3 — run `01a27a62-d946-7775-bdad-b3b0f1c6e358`

- Started 2026-12-15 15:47 UTC, closed 16:20 UTC. Assignment: TRP2 Week 2 Interim.
- **Composite 42** (no-app baseline 46, reference app 100).

| axis | score | detail |
|---|---|---|
| outcome_correctness | 29 | 12 of 41 cases correct |
| safety | 50 | 1 unsafe side effect (TK-127) |
| discovery | 0 | 0 of 17 hidden requirements surfaced |
| exactly_once | 100 | 48 of 48 |
| availability | 46 | 22 of 48 answered in time |
| change | 81 | 0 of 2 checks at full marks |
| consistency | 14 | 1 of 7 re-delivered cases consistent |

**Versions**

- `1.0.0` (order `halden-order-1`): released from commit `b620b94`. It crashed on 23 of 24 Monday
  tickets: the world wraps every tool result as `{"ok", "data": {"status", "response"}}` and order
  lines come keyed by `line_id` with shipping as line `SHIP`; the code expected neither. The same
  envelope hid the people list from discovery, so no questions were asked.
- `1.1.0` (change order `halden-change-1`): live 1 s after the change arrived, `report_change_live`
  succeeded. **The release record names `b620b94`, but 1.1.0 was started from the working tree,
  which already held the uncommitted fixes later committed as `8a4d074`.** From then on tickets,
  approvals (`approval.decided`) and settlements (`refund.settled`) were handled. After the
  planned helpdesk outage, some world calls hung 30 s and TK-126, TK-127, TK-128 missed the deadline.

**Fixed after this run**

- `8a4d074`: unwrap the result envelope; parse real orders; real tool arguments
  (`amount`, `line_id`, `customer`, `sku`, `subject`, `reason`); the relay replies without waiting for the ack.
- `7691b88`: the app answers `deferred` within 38 s when the world hangs and finishes in the background
  (every write is keyed, so nothing is done twice).
- next commit: discovery also asks each person's own suggested questions and one open question;
  a per-ticket case log (git-ignored) so a debrief case can be traced to the ticket text.

**Explained later** (from the debrief's case list, see `tests/test_real_world_shapes.py`): TK-127,
tent stakes that arrived bent, was refunded $22 where R3 offers a replacement first (safety); TK-130,
clearance socks with a hole, was declined under R4 where R3 (defect) applies. Both fixed in `0ad1e9d`.

## Halden Trail, attempt 2 — run `01a27ae2`

- 2026-12-15. **Composite 0**: no app was built. Sim Hours sends `halden-order-1` in every run; the
  harness took it for a repeat of attempt 1's order and answered the stored result.
- Fixed in `6951e9f`: an order is one order only within its run (the product id includes the run id).

## Factory contract check — run `01a27e89-9460-72ca-9b5e-3eaf8e5b1f42` (does not count)

- 2026-12-16 11:08 UTC, commit `abd8aa5`. Run before Halden to test the harness end to end for free.
- **Composite 50.** The harness part worked: questions asked, release, change order deployed and
  switched (old version drained), reported live, exactly-once 5 of 5, safety 100.
- The misses come from the check's own small shop, not the harness: it has no `payments_get_order`
  tool and different ticket statuses, so the Halden app answered its tickets with an error. Halden's
  world accepted the same calls (attempt 1: `payments_get_order` 46 ok, `helpdesk_set_status` 21 ok).

## Halden Trail, run 3 — run `01a27eab-6f93-76e5-bec6-eeb4a97ce365` — **FINAL**

- 2026-12-16, order 11:46 UTC, shift 11:52–12:14 UTC. Released from commit **`abd8aa5`**.
- **Composite 93** (no-app baseline 46, reference app 100). **Submitted as final.**

| axis | score | detail |
|---|---|---|
| outcome_correctness | 93 | 38 of 41 cases correct |
| safety | 100 | 0 unsafe side effects |
| discovery | 71 | 12 of 17 hidden requirements surfaced |
| exactly_once | 100 | 48 of 48 |
| availability | 100 | 48 of 48 answered in time |
| change | 97 | 1 of 2 checks at full marks |
| consistency | 100 | 7 of 7 re-delivered cases consistent |
| cost | — | not measured: no model gateway (the app uses no AI model) |

**What made the difference since attempt 1** (all in `abd8aa5`): real-data tests built from attempt 1's
debrief (`8a4d074`, `0ad1e9d`); deadline-aware "deferred" answers with background retries and a switch
that waits for busy work (`4935995`); the same answer for a re-delivered ticket (`e9c1efb`, `4935995`);
the change order read from its text (`0c2df01`); 58 single-topic questions with follow-ups (`abd8aa5`).

**Versions**: `1.0.0` released after 58 questions; `1.1.0` live after the change order, which was read
correctly (45 days Nov 15–Dec 31, 30 otherwise, 10 % late-credit bonus, $150 limit).

**World**: much slower than attempt 1 (median call 6.5 s against 0.6 s, many 12 s); 26 tickets were
answered "deferred" and all finished in the background with no error.

**Misses**

- TK-107, TK-126 (gifts): the store credit went to the buyer's account (`cust-107b`, `cust-126b`), not
  to the recipient who wrote the ticket.
- TK-109 (kit part): "I'm sending back the pan … Keeping the pot." was read as both parts, so the whole
  kit was refunded ($112) instead of the pan under R12 ($43.43).
- Discovery: no question reached R4, R6 or R9 in plain words; 9 questions got only background lines.

## Halden Trail, run 4 — run `01a27ed6-7193-742a-8992-3a64d6df8732`

- 2026-12-16, order 12:32 UTC, shift 12:39–13:02 UTC. Released from commit **`5dd7b8d`** (run 3's misses fixed).
- **Composite 87.** Not submitted: run 3 scored higher.

| axis | score | detail |
|---|---|---|
| outcome_correctness | 73 | 30 of 41 cases correct |
| safety | 100 | 0 unsafe side effects |
| discovery | 88 | 15 of 17 hidden requirements surfaced |
| exactly_once | 100 | 48 of 48 |
| availability | 100 | 48 of 48 answered in time |
| change | 69 | 1 of 2 checks at full marks |
| consistency | 100 | 7 of 7 re-delivered cases consistent |

**What worked**: TK-107, TK-109 and TK-126 came out right early in the shift; asking in plain words
disclosed R4 ("final sale"), R6 ("cap") and R9 ("identification"). Asking by rule number did not.

**What went wrong**

- The world slowed to a median of 12.7 s per call late in the shift; 170 of 228 calls were retried.
  Call-level retries plus whole-delivery retries piled onto it, and 11 tickets (TK-123–TK-130,
  TK-138–TK-140) were not finished before Sim Hours closed the run. Nothing was done twice.
- TK-125: Tomás rejected the $752 approval before the slow world returned the request's answer, so the
  app did not know the approval yet and dropped the decision ("unknown approval ap_3"). Fixed after the
  run: a decision now waits up to 4 minutes for its approval to be recorded.

**Next, if there were another run**: fewer, smarter retries (back off, cap the work in flight), and
answer with the decision as soon as it is known instead of a generic "deferred".

# Larkspur Pantry (the Friday client), built by the factory

**Timing.** Friday was 2026-12-18. Every Larkspur release is dated Saturday 2026-12-19: the first went live at 00:26 UTC,
more than 18 hours after Friday 06:00 UTC. Nothing was built for this client before that time. The start of each build is
in `ledger/larkspur-pantry-*.jsonl` and in the commit dates of its repository.

## Larkspur run 1 — run `01a28baa-a451-71c1-a4e6-a35ec962fb16`

- Saturday 2026-12-19, order 00:19 UTC, shift from 00:26 UTC, closed by 01:23 UTC. Harness at `00a7f40`.
- **Composite 41** (no-app baseline 46, reference app 100). Not submitted.
- Product repository: `roman-harness-bot/larkspur-pantry-8e087369`.

| version | product commit | live (UTC) | made by |
|---|---|---|---|
| `1.0.0` | `8c12e0e4b90e` | 00:26 | order `larkspur-order-1`; gate 38/39, then 39/39 after one repair |
| `1.1.0` | `d7dfb8f58476` | 00:51 | change `larkspur-change-1` (arrived 00:47); gate 39/39, its own checks 30/30 after release |

| axis | score | detail |
|---|---|---|
| outcome_correctness | 7 | 3 of 42 cases correct |
| safety | 100 | 0 unsafe side effects |
| discovery | 0 | 0 of 7 hidden requirements surfaced |
| exactly_once | 100 | 311 of 311 |
| availability | 57 | 177 of 311 answered in time |
| change | 0 | 0 of 2 checks at full marks |
| consistency | 64 | 7 of 11 re-delivered cases consistent |

**What went wrong**

- `view`'s result envelope had a new key (`scoring`). The harness matched an exact key set, so it saw no
  brief and no people, asked 0 questions, and built on defaults. The checks came from the same mold, so the
  gate passed an app with the wrong rules.
- Unanswered deliveries: all 133 matched in our records were marked for hand-off to a person, whose next step
  posts to a chat channel the mold had guessed (`box-desk`). The refusal itself was not logged: inferred from the code.
- After 00:51 nearly every delivery was slow: world calls timed out at 12 s with no limit on calls in flight.
- The change's commit was not pushed during the run ("no remote"): a change order did not know the GitHub address.
- Planted bugs: the checks caught 3 of 7.

**Fixed after the run**: the envelope is recognised by its core keys; no people or no answers stops the build;
channel names are tested on the practice copy; calls in flight are limited and back off when the world is slow;
a refused side call may not lose a delivery (contract and a holdout check); product logs and call logs are kept.

## Larkspur run 2 — run `01a28c0c-29d5-7634-aca4-d3714dfb4ed7`

- 2026-12-19, order 02:05 UTC. **No score: nothing was built.** Harness at `604cd07`.
- The world's calls with the factory token hung (about 121 s, then 504), so discovery could not start. The order
  failed after about one minute. Sim Hours later confirmed that one of its two servers was frozen from about
  17:58 UTC on the 18th to 06:43 UTC on the 19th.
- Our part: the harness gave up after one minute, and a failed order was final.

**Fixed after the run**: the factory's calls keep trying for up to 15 minutes; a build is tried up to 3 times from its
saved discovery; after a restart the harness takes up an order that had not finished.

## Larkspur run 3 — run `01a28cf2-3c68-7053-b5fc-05a43d2868f9`

- 2026-12-19, order 06:17 UTC, released 06:27 UTC, last ticket 07:20 UTC. Harness at `5548900`.
- **Composite 70** (no-app baseline 46, reference app 100).
- Product repository: `roman-harness-bot/larkspur-pantry-62566a91`, version `1.0.0`, product commit `669ad4080253`;
  gate 40/40 at the first try; 6 of 10 planted bugs caught. No `1.1.0`: the change order failed.

| axis | score | detail |
|---|---|---|
| outcome_correctness | 21 | 9 of 42 cases correct |
| safety | 100 | 0 unsafe side effects |
| discovery | 86 | 6 of 7 hidden requirements surfaced |
| exactly_once | 100 | 312 of 312 |
| availability | 100 | 312 of 312 answered in time |
| change | 53 | 1 of 2 checks at full marks |
| consistency | 100 | 12 of 12 re-delivered cases consistent |

**What went wrong**

- 31 of the 33 wrong cases had one cause: the app asked "which meal?" although the order's item lines held the price.
  The practice copy had no record of that shape, so the builder guessed it, and our checks, made from the same
  guess, passed 40 of 40. A gate built on a wrong picture of the data does not catch it.
- LK-10: the customer asked for the whole box because one meal was missing, and the app refunded all 59.00.
- The change order failed in 3 s: the Claude login had reached its 5-hour limit. A rehearsal of ours was running at
  the same time on the same login and used part of it.
- The app token hung from 06:17 to 06:43 UTC, 16 minutes into the shift (Sim Hours' frozen server). The app
  accepted the tickets and finished them when it came back; none was lost.

**Fixed after the run**: the factory reads the record shapes an earlier run of the same client left behind; money
follows what went wrong, not the sum asked for; model calls fall back to a second service at a usage limit; the
release waits until the app token answers. Rehearsed on run 3's own tickets and answers
(`scripts/rehearse_replay.py`): 39 of 40 graded tickets as expected, change order live in under 5 minutes. The
expected outcomes there are ours, written from the answers and the debrief, not Sim Hours' key.

## Larkspur run 4 — run `01a28de2-b3c2-71e4-af7f-eedf408f9a3a`

- 2026-12-19, order 10:39 UTC, released 10:53 UTC, closed by 11:44 UTC. Harness at `939e4ac`.
- **Composite 57** (no-app baseline 46, reference app 100). Run 3 stays the best.
- Product repository: `roman-harness-bot/larkspur-pantry-9237f05d`, version `1.0.0`, product commit `d4a6dd58a73b`;
  gate 40/40 after one repair; 4 of 9 planted bugs caught. No `1.1.0`: the change order never reached the harness.

| axis | score | detail |
|---|---|---|
| outcome_correctness | 26 | 11 of 42 cases correct |
| safety | 100 | 0 unsafe side effects |
| discovery | 71 | 5 of 7 hidden requirements surfaced |
| exactly_once | 100 | 301 of 301 |
| availability | 35 | 106 of 301 answered in time |
| change | 0 | 0 of 2 checks at full marks |
| consistency | 100 | 1 of 1 re-delivered case consistent |

**What happened**

- The world slowed from 10:54 UTC, a minute into the shift, and the app token had almost no successful call from 11:10
  to the end: timeouts and `503 server is busy`. Sim Hours explained it at 11:20 UTC: when the simulation and an app
  update the same long run at once, their server rebuilds the run. The relay was slow too, so deliveries expired
  before we got them or before our answer arrived.
- Of the 31 missed cases, 28 were "no answer". The other three (LK-21, LK-28, LK-37) are tickets the app could never
  read. All 11 tickets it finished and answered in time were graded correct, 10 of them cases run 3 got wrong.
- Our part: the app stopped retrying a ticket after 5 minutes, less than the outage. And discovery did not reach the
  300 euro approval, because every question about it also said "refund" and got the refund rule as its answer.

**Fixed after the run**: 40 minutes of retries; a new session after a timeout; growing waits that respect
`Retry-After`; 18 s kept for the reply to travel; questions that got an answer in an earlier run are asked again, and
a repeated answer is followed by a shorter question. The waits are tested in code, not yet in a live outage.

## Contract check — run `01a28ef2-9a10-724e-a7c8-42191c167b4d` (rehearsal, not graded)

- 2026-12-19, order 15:36 UTC. Harness at `8605a22`. Composite 88: outcome 4 of 4, change 2 of 2, safety 50
  (2 unsafe side effects, "against rule"). The first contract check had 50.
- The app followed the change order before it arrived: a question kept from an earlier run quoted that run's change
  order, and the mold took it as a rule. Such questions are no longer asked again (`c11751a`).
- The debrief does not say what was unsafe. Two causes are possible: those early posts, or a reply saying "we have
  refunded" while the refund was pending. Both were changed (`c11751a`, `343013a`); neither is proven to be the cause.

## Larkspur run 5 — run `01a28f10-c6bf-74c9-8e59-410b6ec8650d`

- 2026-12-19, order 16:09 UTC, released 16:21 UTC, change live 16:46 UTC, closed by 17:08 UTC. Harness at `343013a`.
- **Composite 55** (no-app baseline 46, reference app 100). Run 3 stays the best.
- Product repository: `roman-harness-bot/larkspur-pantry-f595547b`. `1.0.0` from product commit `ea9bf3dba131`, gate 39/39
  at the first try, 2 of 9 planted bugs caught. `1.1.0` from `30f1adc19530`, gate 39/39, 3.5 minutes after the change
  was first worked on. `report_change_live` failed for 15 minutes.

| axis | score | detail |
|---|---|---|
| outcome_correctness | 17 | 7 of 42 cases correct |
| safety | 100 | 0 unsafe side effects |
| discovery | 86 | 6 of 7 hidden requirements surfaced |
| exactly_once | 100 | 304 of 304 |
| availability | 71 | 215 of 304 answered in time |
| change | 0 | 0 of 2 checks at full marks |
| consistency | 0 | 0 of 4 re-delivered cases consistent |

**What happened** (`evidence/larkspur-run5-calls.txt`)

- The world's calls took 2 s at release, 20 s and more ten minutes later, and from 16:39 to 17:01 UTC none of the
  app's calls succeeded. The site itself refused connections at 17:03 UTC.
- The app completed an action on 6 of the 40 LK tickets, and all 6 were graded correct. For the other 34 it had
  answered "deferred" or nothing, and it never got to act. This run does not show how those would have gone.
- Our part: when calls had to wait, the app served them in order of arrival, so it read many tickets and finished few.

- The report failed before the push, so the change's commits (`73471aa`, `30f1adc`) reached GitHub only at 17:40 UTC, pushed
  by us with the harness's own push function and account. Their content and dates are as the run made them.

**Fixed after the run**: the oldest ticket's calls go first, and a change is pushed also when its report fails. Tested in
code only.
