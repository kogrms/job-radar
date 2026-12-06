---
status: todo
found: 2026-12-04, PR 8 review (finding 13c)
week: 2
---

# A vacancy whose `eligibility_llm` failed has no decision, so nothing would show it to the owner

The chain is linear: a `failed` eligibility_llm run (two invalid answers, a permanent provider error, the
attempt cap) stops the vacancy there; no later step runs for it.

Resolution planned in PR 9 (docs/specs/week-2.md, draft 9): notifications are enqueued from decisions by a cron,
not by a step after the decision. Failed decisions are not messaged one by one (an LLM outage would turn every new
vacancy into a "no decision" message); they are counted by cause (failed, held pending, step absent, failed rules) in `/status` and in one
daily summary notification with the `retry-failed` commands for both steps. After a successful retry the vacancy is
enqueued like any other. Close this card with PR 9.
