---
status: todo
found: 2026-12-04, prompt session (task 0006) on the dev split of the 191 set
week: later
---

# The 191 set contradicts its own labeling rules on "fully remote"

Several rows that say "fully remote" with no geography are labeled `yes`, while the labeling rules say bare
remote → `unclear`; two near-identical rows (66 and 114) carry different labels. The LLM follows the rules,
so these rows count as its errors on the in-sample numbers (most of the validation-split misses).

Owner decides: either "fully remote" with no geography is `yes` (then the rules and the prompt change, and
both are re-measured on a fresh batch), or the rows are relabeled `unclear`. In-sample only: no held-out
number depends on it.
