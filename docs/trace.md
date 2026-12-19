# One commit, traced

The change order of Larkspur run 1, from the client's words to the live version.

| step | what | where to see it |
|---|---|---|
| Run | `01a28baa-a451-71c1-a4e6-a35ec962fb16` | `evidence/debriefs/larkspur-run1-01a28baa.txt` |
| Order | `larkspur-change-1`, 2026-12-19 00:47:55 UTC | `ledger/larkspur-pantry-8e087369.jsonl` |
| Repository | `roman-harness-bot/larkspur-pantry-8e087369`, created by the harness with the bot account's token | `harness/factory/repo.py` |
| Issue | [#4 Change order larkspur-change-1](https://github.com/roman-harness-bot/larkspur-pantry-8e087369/issues/4), opened by the harness | same |
| Mold and policy v2 | commit `724e0a9`, stage `analyse_change`, model sonnet | `molds/larkspur-pantry-8e087369/policy/v2.json` |
| **Code** | commit **`1871067`**, "Implement the change (#4)" | [commit](https://github.com/roman-harness-bot/larkspur-pantry-8e087369/commit/1871067760f49a12c20b697d8e692bdf7bcc363c) |
| Author | `verified-delivery-harness[bot]`, not a person | the commit; `IDENTITY_NAME` in `harness/factory/repo.py` |
| Routing | stage `implement_change`, Claude Code, sonnet: 134.8 s, 0.6051 USD | `ledger/larkspur-pantry-8e087369.jsonl`, RESULTS.md |
| Gate | 39 of 39 checks | `gates/larkspur-pantry-8e087369.jsonl` |
| Live | version 1.1.0 at 00:51:25 UTC, 3.5 minutes after the order; it served 149 deliveries | `deliveries/01a28baa-a451-71c1-a4e6-a35ec962fb16.jsonl` |

The body of every commit names its issue, run and stage. The builder's whole transcript is in
`transcripts/larkspur-pantry-8e087369/model-calls-implement-1797641468.stream.jsonl`.

**Why sonnet writes and opus checks.** Writing the code takes many turns (518,096 input tokens here), so the cheaper model does
it. The checks decide what is released, so a different and stronger model writes them, once. In this run the
first build cost 0.6955 USD to write and 0.8132 USD to check.

This run scored 41: the change was applied as ordered, but to rules that no person had confirmed (RELEASES.md).
