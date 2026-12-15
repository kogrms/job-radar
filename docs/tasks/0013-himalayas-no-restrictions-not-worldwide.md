---
status: todo
found: 2026-12-08, owner, while applying to a posting job-radar had rated eligible
week: 3
---

# Himalayas "No location restrictions listed" is read as worldwide, but the apply form can still restrict location

The eligibility prompt has a rule from the owner's ruling (decisions.md, eligibility LLM entry): Himalayas' "No
location restrictions listed" means the job is open worldwide, so the answer is `yes`. The first counterexample has
now been seen. A full-stack posting showed an empty `locationRestrictions` and every time zone on Himalayas, and
both `eligibility_llm` and `fit` passed it (the LLM's reason: "Rule 6 says no location restrictions means the job is
open worldwide"). On the company's own ATS, though, the application form has a required Locations field that lists
only seven countries, none of them Serbia, so the owner cannot apply. This is the costly direction: a posting he
cannot apply to is shown as eligible and costs a review.

Scale: on 2026-12-08, 155 open Himalayas postings had an empty `locationRestrictions`, and all 155 are `yes`,
decided by this rule alone. Two of them reached the bot. Neither was skipped with the reason `location`, so the
recall report cannot see this miss: a posting that looks eligible but is not is a false positive, found only at
apply time.

How to check: in the DB, open Himalayas postings with `jsonb_array_length(raw_payload->'locationRestrictions') = 0`
and their `eligibility_llm` results. Other ways to find false positives: the owner's "location" skips, and
tracker rows that were Excluded because of the apply form.

Options:
- Downgrade to `unclear` when the posting text says nothing about location and the only location evidence is
  Himalayas' empty restriction list. The cost is up to 155 more postings shown as "unclear".
- Follow the posting to the employer's ATS (the Himalayas page links out) and read the form's location field or
  the ATS posting's location. This is a collector change, and per-ATS parsing (Teamtailor here).
- Keep the rule, but count apply-time exclusions as a measured false-positive rate, and revisit it once there
  are several.

**Owner's decision (2026-12-08): option 3.** Keep the rule. Count postings that were excluded at apply time because
the employer's form or page restricts location, though Himalayas listed none: 1 so far. At 2–3 cases, switch to
option 1.
