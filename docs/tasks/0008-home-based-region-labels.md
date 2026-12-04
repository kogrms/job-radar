---
status: todo
found: 2026-12-04, held-out scoring of the eligibility LLM (PR 8)
week: later
---

# Home-based-region wordings are labeled `no` in both held-out sets, `unclear` by the labeling rules

Greenhouse "home based" wordings that name EMEA next to other regions or an office elsewhere are labeled `no`
in the held-out 60 (two rows) and the fresh 80 (one row). The labeling rules say a region alone → `unclear`.
The LLM answered `unclear` on all three: they are its only misses on the 80 besides one "Remote (PST)" row.
Safe direction (a human sees them), so nothing is lost.

Owner decides whether "home based - EMEA" next to other regions means a specific entity list (→ `no`, a
new labeling rule) or stays `unclear`. Do not relabel the held-out rows to match the model; if the rule
changes, it is measured on the next fresh batch.
