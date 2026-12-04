---
status: todo
found: 2026-12-04, PR 8 review (finding 13c)
week: 2
---

# A vacancy whose `eligibility_llm` failed has no decision and no later row for PR 9 to hang a message on

The chain is linear: a `failed` eligibility_llm run (two invalid answers, a permanent provider error, the
attempt cap) stops the vacancy there; extract and the future `notify` row are never created. The same holds
one step later: an extract failure stops `notify`, so the digest still waits on extract even though the
decision no longer does.

PR 9 must decide: `notify` depends on `eligibility_llm` only (not extract), and a vacancy whose
eligibility_llm is `failed` goes to the digest as `unclear` with the error shown, so nothing silently drops
out. Test it with a fake provider that answers invalidly twice.
