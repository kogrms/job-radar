---
status: todo
found: 2026-12-17, the first live retrieval eval (PR 19b)
week: 5
---

# Near-duplicate chunks fill the top k, so a multi-fact question gets one fact five times

The private sources restate the same facts in dozens of application folders (prepared answers, form fields,
notes), in English and Russian. On the first live eval the top 5 for several questions held three or more
chunks saying the same thing from different folders, while a second fact of the same question (for example,
"how it was measured" next to "what the speed-up was") fell below the cut. For the letter agent this means less
distinct evidence per search.

Likely fix: diversify the results after ranking, for example maximal marginal relevance over the candidate
vectors, or collapse chunks whose texts are near-identical. Measure it with the fact recall the eval already
reports (a diversity step should raise recall@5 on multi-fact questions without lowering it elsewhere).
