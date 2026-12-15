# Releases

One entry per Sim Hours run. Each names the run, the commit that ran, the versions that went live,
the score, and what was learned. Runs that did not count are said so; none is claimed that did not happen.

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

**Not yet explained**: TK-127 (safety, "against rule") and TK-130 (wrong outcome, declined under R4).
The ticket text was not logged and the ended run no longer serves it.
