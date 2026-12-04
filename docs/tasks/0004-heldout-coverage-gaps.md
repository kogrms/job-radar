---
status: done
closed_by: PR 8 (fresh batch eligibility_heldout2, 2026-11-23)
found: 2026-11-16, reading the sampled held-out set
week: 2
---

# Held-out set has no Himalayas rows without Serbia and no "No location restrictions listed"

`scripts/sample_heldout.py` (seed 20261112) drew 15 Himalayas wordings at random; all 15 name Serbia. Two groups
present in the live data are therefore not measured: Himalayas country lists without Serbia, and the
"No location restrictions listed | Time zones: ..." wording, which a large share of Himalayas postings carry.
Fix: after the current held-out set is evaluated, sample a small second batch stratified on these groups, label it
before running the rules, and report it separately.

**Resolution (2026-11-23):** the fresh PR 8 batch takes both "No location restrictions listed" wordings (2
distinct strings covering 258 open postings). The other group turned out not to exist: every collected
Himalayas wording names Serbia, because the collector searches Himalayas with `country=RS`. Details in
`docs/decisions.md`, 2026-11-23.
