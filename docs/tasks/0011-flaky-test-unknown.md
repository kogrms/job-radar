---
status: todo
found: 2026-12-06, orchestrating session (a full pytest run before committing c4d6255)
week: 2
---

# One test fails intermittently; which one is unknown

A full local `pytest -q` run on branch `w2-bot-spec` (docs-only change on top of main) ended with one failed
test. The output was cut to its last line by `| tail -1`, so the test's name was lost (see `agent-log.md`,
2026-12-06). Six later full runs and CI passed.

To find it: run the full suite 20 times with `uv run pytest -q -rf`, saving each run's output to its own file,
then collect the `FAILED` lines.

Suspects: tests that share the one local Postgres or Redis with the running worker container (the stack is up
during development), time-dependent tests, budget/ledger tests that read today's spend.

Fix the cause (isolation, injected clock), not the symptom (retries).
