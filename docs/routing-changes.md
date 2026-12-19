# Routing changes

## Reading customer messages: from keywords to a small model (2026-12-19)

**Change.** A product used to recognise what a customer wants with keyword patterns the builder wrote. It now asks
`anthropic/claude-haiku-5.5` through OpenRouter (`ctx.read`), with `anthropic/claude-haiku-4.5` as a backup. The
keyword reader stays as the fallback. Amounts, approvals, dates and rules are still decided by code.

**Reason.** In shift rehearsal 1 the gate still failed 10 of 39 checks after two repairs
(`evidence/rehearsals/shift-1-gate.jsonl`), most of them on indirect wording ("wish to terminate the arrangement", "there was only the Beef Stew in there").

**Measured effect.** The same two built products, run on their own version 1 holdout checks, with and without the reader:

| product built in | with the reader | keywords only |
|---|---|---|
| shift rehearsal 2 | 38 of 38 | 25 of 38 |
| shift rehearsal 3 | 38 of 38 | 27 of 38 |

Output: `evidence/reader-effect.txt` (`scripts/reader_effect.py`, second measurement). The first one, whose output was not
kept, gave the same except 37 of 38 for rehearsal 3 with the reader: a model does not answer the same way every time.

**Which model.** `scripts/read_check.py` (59 messages, each with a known request): haiku 5.5, haiku 4.5 and sonnet 5.5
all read 59 of 59 (`evidence/read-check.txt`). Haiku 5.5 was kept because it is a small, cheap model and read as well
as the larger one.

**Limits.** The keyword readers were written as a backup, so a builder told to rely on keywords alone might do better
than the right-hand column. The clients and messages here are made up.
