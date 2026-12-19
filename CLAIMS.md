# Claims

Each claim names the file that backs it. Scores come from Sim Hours' debrief pages, saved as text in `evidence/debriefs/`
(all runs with a score except Halden attempts 1 and 2, whose scores are in RELEASES.md without a file behind them). Figures from `ledger/` and `deliveries/` can be recomputed with `scripts/results.py`.

## What the harness does

| # | claim | evidence |
|---|---|---|
| 1 | It builds a client's product from the order: the code that decides (`logic.py`) is written by an agent, on a runtime the harness provides. | `transcripts/larkspur-pantry-f595547b/model-calls-implement-1797697160.stream.jsonl`; `harness/factory/pipeline.py`; runtime in `harness/factory/template/server.py` |
| 2 | It creates each product's repository, issues and commits under its own identity, not ours. | `harness/factory/repo.py`; [8e087369](https://github.com/roman-harness-bot/larkspur-pantry-8e087369), [62566a91](https://github.com/roman-harness-bot/larkspur-pantry-62566a91), [9237f05d](https://github.com/roman-harness-bot/larkspur-pantry-9237f05d), [f595547b](https://github.com/roman-harness-bot/larkspur-pantry-f595547b) |
| 3 | It asks the client's people before building: 58 questions in Larkspur run 3, 57 in run 4, 58 in run 5. In run 1 no question reached them (gap 11). | `conversations/larkspur-pantry-62566a91.jsonl` (58 lines), `conversations/larkspur-pantry-9237f05d.jsonl` (57 lines), `conversations/larkspur-pantry-f595547b.jsonl` (58 lines); one answer followed to the code: `docs/discovery.md` |
| 4 | Every rule in a mold names its source, and the ones nobody stated are marked DEFAULT. | `molds/larkspur-pantry-f595547b/mold.md`, `molds/larkspur-pantry-9237f05d/mold.md`, `molds/larkspur-pantry-62566a91/mold.md`, `molds/larkspur-pantry-8e087369/mold.md` |
| 5 | The checks come from another model than the builder: opus writes the checks, sonnet the code. | `examine` and `implement` lines in `ledger/larkspur-pantry-8e087369.jsonl`, `ledger/larkspur-pantry-62566a91.jsonl`, `ledger/larkspur-pantry-9237f05d.jsonl`, `ledger/larkspur-pantry-f595547b.jsonl`; `harness/factory/models.py` |
| 6 | The builder did not see the checks: in all audited builder runs, no transcript mentions their path. | `builder_audit` in `gates/larkspur-pantry-8e087369.jsonl`, `gates/larkspur-pantry-62566a91.jsonl`, `gates/larkspur-pantry-9237f05d.jsonl`, `gates/larkspur-pantry-f595547b.jsonl` (`mentions` is empty in each) |
| 7 | The gate stops and repairs: it failed run 1's first build on C18 and run 4's on C24, and both passed after one repair. | `gates/larkspur-pantry-8e087369.jsonl`, `gates/larkspur-pantry-9237f05d.jsonl` |
| 8 | It shipped a change to a live, agent-built product: Larkspur run 1 went from 1.0.0 to 1.1.0 in 4 minutes for $1.41, and served 29 deliveries with the first and 149 with the second. | `ledger/larkspur-pantry-8e087369.jsonl`, `deliveries/01a28baa-a451-71c1-a4e6-a35ec962fb16.jsonl`, RESULTS.md |
| 9 | Nothing acted twice: "exactly once" is 100 in all scored Larkspur runs (311, 312, 301 and 304 cases), and safety is 100. Safety was 50 in the second contract check (RELEASES.md). | `evidence/debriefs/larkspur-run1-01a28baa.txt`, `evidence/debriefs/larkspur-run3-01a28cf2.txt`, `evidence/debriefs/larkspur-run4-01a28de2.txt`, `evidence/debriefs/larkspur-run5-01a28f10.txt`; keys in `harness/world.py`; `tests/test_factory.py`, `tests/test_front_door.py` |
| 10 | Routing is measured: reading messages with a small model instead of keywords took the same two products from 25 to 38 and from 27 to 38 of 38 holdout checks. | `evidence/reader-effect.txt`, `docs/routing-changes.md` |
| 11 | On run 3's own tickets, a newly built product gave 39 of 40 graded tickets the outcome we expect. | `evidence/rehearsals/replay-of-run3.txt` and `evidence/rehearsals/replay-of-run3-result.json`; what we expect: `EXPECT` in `scripts/rehearse_replay.py` |
| 12 | A commit can be traced to its issue, run, model and repository identity. | [docs/trace.md](docs/trace.md) |

## Best scores

| client | product | best composite | where |
|---|---|---|---|
| Larkspur Pantry (Friday) | built by the factory | 70 (run 3) | `evidence/debriefs/larkspur-run3-01a28cf2.txt` |
| Halden Trail (Wednesday) | **hand-written**, not built by the factory | 93 (run 3) | `evidence/debriefs/halden-run3-01a27eab.txt`, `apps/refund_desk/` |

## What does not work, or is not shown

1. **Our checks share the builder's blind spot.** Both come from the same mold. In Larkspur run 3 the gate passed 40 of 40
   and Sim Hours graded 9 of 42 cases correct, because the mold misread where an order holds its prices. In run 1 the
   gate also passed, on rules nobody had confirmed.
2. **The checks miss planted bugs:** 3 of 7, 6 of 10, 4 of 9 and 2 of 9 were caught (`mutation/larkspur-pantry-8e087369.jsonl`, `mutation/larkspur-pantry-62566a91.jsonl`, `mutation/larkspur-pantry-9237f05d.jsonl`, `mutation/larkspur-pantry-f595547b.jsonl`).
   Every rule is named by at least one check (`checks/larkspur-pantry-f595547b/COVERAGE.md` and the same file of the other products), but that only shows it was touched, not tested fully.
3. **The gate can release with failing checks.** The default is `HARNESS_GATE_ON_FAIL=release`: after two repairs it
   releases and writes down which checks fail, because a late product serves nobody. No graded Larkspur run has needed it so far; two rehearsals and the replay did
   (`evidence/rehearsals/replay-of-run3-gate.jsonl`, `evidence/rehearsals/shift-1-gate.jsonl`, `evidence/rehearsals/shift-2-gate.jsonl`, `evidence/rehearsals/shift-3-gate.jsonl`).
   `stop` refuses instead.
4. **A change goes live before its own new checks have run.** By default the old checks gate the switch, and the new ones run
   on the live version minutes later (`HARNESS_CHANGE_GATE=fast`).
5. **Only one of five Larkspur runs shipped a change that served tickets.** Run 2 built nothing, run 3's change failed on a
   usage limit that our own rehearsal had helped to reach, and run 4's change order never arrived. Run 5's change went
   live, but the world was down: `report_change_live` failed and the change scored 0.
6. **The later runs are not first attempts.** From run 4 on, the factory is shown record shapes and ticket texts left by earlier runs of
   the same client, and we wrote general rules after reading the debriefs. A new client would not have that help.
7. **Rehearsal results are ours.** In `scripts/rehearse_replay.py` 39 of 40 graded tickets came out as we expect, but
   we wrote the expected outcomes ourselves, from the people's answers and the debrief.
8. **Run 4's 11 of 11 and run 5's 6 of 6** cover only tickets the app could finish while the world was responsive. Run 5
   scored 7 of 42 in all (`evidence/larkspur-run5-calls.txt`). For run 4 it does not show
   how the other 31 cases would have gone.
9. **Costs leave something out.** They are the CLI's list prices; the products' message reader is billed separately and is not in the ledger.
10. **Customer text leaves the machine** for the message reader (OpenRouter). Without its key a product reads by
    keywords, and reads worse (claim 10).
11. **Run 1 was built without asking anybody.** None of its questions reached the client's people, so its mold has 22 defaults
    and no rule from a person (`molds/larkspur-pantry-8e087369/mold.md`), and it found 0 of 7 hidden requirements.
    It has no file in `conversations/`. `docs/discovery.md` compares the runs.
12. **The world's own files are not in this repository.** `data/` is kept out of git because it holds access tokens. What
    claims rest on was copied from it into `evidence/`, `checks/` and `molds/`.

## Note to the client

**Do not let this box desk work on its own yet.** In graded shifts it got at most 11 of 42 cases right (run 4), and 9 of 42
in the run with our best score of 70. In run 3 it asked customers which meal they meant when the order already showed the
price. In runs 4 and 5 your systems were slow or down, and most cases were never finished.

Our own tests did not warn us: they passed 40 of 40 in run 3. They come from the same list of rules as the software, so a
rule we misunderstood is wrong in both. They cannot tell you that we understood you correctly; only your team can.

What did hold in every graded shift: no unsafe action was recorded, and nothing was paid twice. Start with a person
confirming each refund, and compare its decisions with your team's for some days.

The box desk refunds missing items, credits spoiled ones that come with a photo, asks for approval where your team said to, and gives anything it
may not decide to a person. Please read the rules marked DEFAULT in the mold before you rely on it: we chose those
because nobody told us otherwise. An example is that a meal delivered against a declared allergy is refunded at its
price.
