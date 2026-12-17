---
status: todo
found: 2026-12-17, the owner's blind check of the retrieval judge (PR 19b)
week: 5
---

# The eval judge is more lenient than the owner

On 40 blind pairs, `gpt-6-luna` agreed with the owner on 45 of 55 fact decisions (kappa 0.61), better than
`gpt-6.1-sol` (0.52), so it stays the judge. But both lean lenient: of luna's 21 "states the fact" decisions
the owner accepted 15 (precision 0.71), and it missed 4 of the owner's 19. Most disagreements are shared by
both models and sit on one threshold: the owner counts a fact only when the passage gives the part that
answers the question (a leaving date without the reason does not answer "why did you leave"); the models
count any part of the fact. So the absolute recall in the eval is optimistic; the comparison between methods
showed no sign of it (none of luna's wrong "yes" pairs was in the chosen rerank row's top 5).

To do: tighten the judge instructions on that threshold and check the new prompt on a fresh blind sample, not
on these 40 pairs (they would no longer be independent). A new prompt version re-judges the pool (~$0.05).
