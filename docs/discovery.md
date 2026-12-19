# One answer from the client, traced to the code

Larkspur run 5 (`01a28f10-c6bf-74c9-8e59-410b6ec8650d`, product `larkspur-pantry-f595547b`).

| step | what | file |
|---|---|---|
| Question | The harness asked Aoife: "If an approval is rejected or stays unanswered, what happens to the ticket and what is the customer told, and after how long do we chase?" | `conversations/larkspur-pantry-f595547b.jsonl`, line 11 |
| Answer | "Refunds of €300.00 or more need my approval in #accounts before money moves." | same line |
| Rule | **R19**, source `person:aoife`, with those words as its evidence | `molds/larkspur-pantry-f595547b/mold.md` |
| Value | `refund_approval_threshold` = 30000 cents | `molds/larkspur-pantry-f595547b/policy/v1.json` |
| Checks | C08: 299.99 is paid without approval. C09: exactly 300.00 waits for it. | `checks/larkspur-pantry-f595547b/checks.json` |
| Code | `logic.py` compares the refund with that policy value | [commit e2be312](https://github.com/roman-harness-bot/larkspur-pantry-f595547b/commit/e2be312) |

**Why that question.** People answer by topic, one fact at a time. In run 4 every question about approvals also said
"refund" and got the refund rule, so the 300 euro approval was missed. The factory now asks again the questions that
got different answers in earlier runs of the same client (`asked_before` in `harness/factory/explore.py`).

**A default in the same mold.** Aoife never said what happens after a rejection. R23 is therefore marked **DEFAULT**:
no money moves, the customer is told, and a person follows up.

## What each Larkspur run learned from people

| run | product | questions answered | rules sourced from a person | rules marked default | hidden requirements found |
|---|---|---|---|---|---|
| 1 | `larkspur-pantry-8e087369` | **0: no question reached the people** | 0 | 22 | 0 of 7 |
| 2 | `larkspur-pantry-36596764` | 0: nothing was built | none | none | none |
| 3 | `larkspur-pantry-62566a91` | 58 | 10 | 15 | 6 of 7 |
| 4 | `larkspur-pantry-9237f05d` | 57 | 10 | 19 | 5 of 7 |
| 5 | `larkspur-pantry-f595547b` | 58 | 9 | 17 | 6 of 7 |

Run 1 has no conversation file, and its mold says so: its rules are 22 defaults and 2 from the change order. The
requirement still missing in runs 3 and 5 is not named by the debrief. The other rules of a mold come from the order or the change order.
