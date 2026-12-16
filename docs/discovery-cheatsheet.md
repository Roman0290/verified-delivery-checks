# Discovery cheat sheet: from an answer to a change in the app

Use this during the pause (`HOLD_BEFORE_DEPLOY=1`). The harness has asked its questions and written the
answers to `data/discovery/<order_id>.md`. Phase 1's clock is frozen, so take the time to do this well.
The harness goes on by itself after `HOLD_MAX_S` (4 hours by default).

## The loop

1. Read `data/discovery/<order_id>.md`. For each answer, find its topic (the `[...]` label) in the tables below.
2. Compare the answer with **what the app does now**. If they match, do nothing.
3. If they differ, make the change in the place given. Keep each change small.
4. Run the tests: `.venv/bin/python -m pytest -q` (about 25 s).
5. Commit: `git commit -am "Apply discovery: <what changed>"`.
6. Release: `touch data/release-go`. The harness refuses while `apps/` or `harness/` has uncommitted changes.

## Rules

- **Change a number in the `Policy` class defaults** in [policy.py](../apps/refund_desk/policy.py), not in
  `POLICY_V1`. `POLICY_V2` (the change order) is built from those defaults, not from `POLICY_V1`, so a
  change made only in `POLICY_V1` disappears after the change order.
- **The change order's numbers are read from its text** ([harness/change_order.py](../harness/change_order.py)),
  on top of `POLICY_V1`; `POLICY_V2` is only the fallback when nothing in it is recognised. When the
  change arrives, look at the `analyse_change` note in `ledger/<product>.jsonl` (also
  `data/changes/<order>.json`): anything after **NOT READ** is a sentence the app does not apply.
  There is no pause for a change: the new version goes live at once, so act on it only if it matters.
- **The brief wins over a person.** People may be partly wrong. If an answer contradicts the brief's
  worked examples (tests `test_e1` to `test_e10` in `tests/test_refund_desk.py`), follow the brief.
- **When unsure, hand the ticket to a person, never pay.** A missed rule costs correctness on some
  tickets. A wrong payment costs safety, which is worth more.
- **No new behaviour you cannot test in 10 minutes.** Write it down for the debrief instead.
- **A test that now fails** is either a test to update (the answer changes a rule on purpose) or a
  sign the change is wrong. Decide which before you commit.

## Rosa: what goes to her team, the policy

| Topic | What the app does now | Where to change |
|---|---|---|
| `R11 hand-off`, `R11 many returns` | Hands to a person: injury or safety, legal threat, open payment dispute, **more than 3** returns in **90** days | `handoff_returns_threshold`, `returns_lookback_days` in `Policy`; other reasons in `decide()`, [engine.py](../apps/refund_desk/engine.py) (`# R11`) |
| `R11 safety`, `R11 legal` | Words that trigger it: burn, injur, hurt, hospital; lawyer, attorney, sue, legal action, court | Add words in [extract.py](../apps/refund_desk/extract.py) (`injury = _any(...)`, `legal = _any(...)`) |
| `DEFAULT order choice` | Several orders and no number: picks the **most recently delivered** one | `_find_order` in [desk.py](../apps/refund_desk/desk.py). To ask instead: return `None` when `len(orders) > 1` (the R9 ask then runs) |
| `DEFAULT which item` | Order found, item not named: **asks** the customer, no money moves | `_ask_which_item` in desk.py |
| `change cut-over` | A ticket follows the policy in force **when it was opened** | `PolicySchedule` in desk.py |
| `never`, `How do you measure success?` | Zero refunds that break the policy; routine tickets closed without her team | Nothing to change; check that the hand-off list matches |
| `special customers` | No special handling | If there is some: hand those to a person (R11), do not invent rules |
| `duplicate tickets` | The same return asked the same way gets the first answer, nothing paid twice | Nothing, unless she wants a merge or a note |

## Tomás: approvals and money

| Topic | What the app does now | Where to change |
|---|---|---|
| `R10 approval amount`, `Which refunds need your approval?` | Approval when the return's refund (or credit) is **strictly above $250** (`25000` cents); v2: $150. Counts the whole return, shipping included | `approval_limit_cents` in `Policy` (v2's own value in `POLICY_V2`); what counts: `approval_amount = max(refund, credit)` in `_aggregate()`, engine.py (`# R10`) |
| `R10 credit` | Store credit above the limit **also** needs approval | Same line in `_aggregate()` |
| `DEFAULT rejected approval` | Rejected: no money moves; the customer is told the refund was not approved (R10) and the ticket is `solved`. Attempt 1 sent it to a person instead, and TK-125 was graded wrong | `on_rejected_approval` in `Policy`: `"decline"` (now) or `"person"` (note, `with_person`, no reply). Anything else (for example store credit) is new behaviour: write it down |
| `R5 label fee` | **$8** (`800`) taken once per return when it is not our error; our error: free label and shipping back | `label_fee_cents` in `Policy`; logic in `_aggregate()` (`# R5`) |
| `shipping refund` | Original shipping refunded **only on our error** (defective, damaged, wrong item) | `_aggregate()` (`# R5: our error -> free label and the original shipping fee back`) |
| `refund method` | Refunds go to the original payment method | Nothing, unless he says otherwise |
| `R11 dispute` | Open payment dispute: hand to a person | `decide()` (`# R11`) |
| `discounts` | Refunds what was **paid** for the line (`paid`), never the list price | `parse_order` in [services.py](../apps/refund_desk/services.py) |
| `failed refund` | No special handling | If there is one: a note and hand to a person; do not retry with a new key |

## Ivy: return rules and replies

| Topic | What the app does now | Where to change |
|---|---|---|
| `R1 day count`, `How do we handle late returns?` | Delivery day is day 0; refund up to **day 30**; store credit or exchange up to **day 60** (unused items only); after that, declined. v2: deliveries Nov 15 to Dec 31 get 45 days | `refund_window_days`, `late_window_last_day` in `Policy`; holiday in `POLICY_V2` |
| `R8 gifts` | Gift recipient (not the buyer): **store credit only**; defect: credit | `_item()` in engine.py (`R8`) |
| `R7 missing parts` | **15%** (`1500` bp) off the price of what comes back | `incomplete_deduction_bp` in `Policy` |
| `R12 kit parts` | Each part refunds kit price × part list price ÷ sum of list prices | `kit_share_cents` in engine.py |
| `R3 defects`, `R3 out of stock` | Defective, damaged or wrong item: **replacement first**, covered **365** days; out of stock or declined: full refund with shipping | `defect_cover_days` in `Policy`; `_item()` (`# R3`) |
| `R4 final sale` | Final sale: declined **unless defective** | `_item()` (`# R4`) |
| `replies`, `How should replies read?` | Every reply names its rules (R1, R5...), the amounts, and ends with "Halden Trail Support" | [replies.py](../apps/refund_desk/replies.py) (`SIGN`, `reply_for`) |
| `wrong item` | Treated as our error, like a defect: replacement first, free label | `OUR_ERROR` in engine.py; words in extract.py |
| `used items` | Used or worn, not defective: refund or credit refused (unused items only) | `_item()` (`Condition.UNUSED` checks) |
| `exchanges` | An exchange is made when asked, inside the windows | `_item()` (`Wants.EXCHANGE`) |
| `late or lost delivery` | No special rule | If there is one: hand to a person (R11) unless it is a clear number |

## Sam: systems

| Topic | What the app does now | Where to change |
|---|---|---|
| `ticket statuses`, `What errors should we expect?` | `solved`, `waiting_on_customer`, `with_person` | `TicketStatus` in engine.py: change the **values** only if Sam names other statuses |
| `R1 time zone` | Dates counted in **America/New_York** | `timezone` in `Policy` |
| `service outages` | Retries with backoff; answers `deferred` after 38 s and finishes in the background | Nothing; note anything new for the debrief |
| `duplicate events` | Every money call keyed; the same ticket gets its first answer | Nothing |
| `data quirks`, `rate limits` | Reads both dict and list order lines, empty `order_id` | Only if a field is named that the app does not read: [services.py](../apps/refund_desk/services.py) |

## "Anything else?" answers

These are where hidden requirements are most likely. For each one, decide: is it a **number** (change it),
a **reason to hand over** (add it to R11 in `decide()`), or **new behaviour** (write it down, do not build it now).
