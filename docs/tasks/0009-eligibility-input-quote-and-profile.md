---
status: todo
found: 2026-12-04, PR 8 step wiring (spec asked for it; the frozen prompt was measured without it)
week: later
---

# The eligibility LLM sees only the ATS location field, not what the posting text says about location

Many ATS location fields say only "Remote" (→ `unclear`) while the posting text says "Remote within the EU" or
"we hire in Serbia". Extract already produces a verbatim `location_quote`. The spec's input was
`location_raw` + that quote + the owner profile from `$PRIVATE_DIR/profile.md`; PR 8 shipped `location_raw`
only, with the profile inline, because that is what the frozen prompt was scored on.

To do: chain `eligibility_rules → extract → eligibility_llm` (or pass the quote another way), a prompt version
that takes both texts and reads the profile from the private dir, and a new fresh labeled batch with the
posting quote for the honest number. Expect the human load from bare-"Remote" fields to drop.
