---
status: todo
found: 2026-12-07, PR 9a review (finding 9)
week: later
---

# A systematic 400 from Telegram fails every queued notification in one pass

Per the spec, any 400 other than "chat not found" means Telegram refused this one message, so the notification
is `failed` at once and the sender moves on with no pause. If the cause is not the message but something common
to all of them (a renderer bug producing an invalid text, an unlisted global 400 such as an invalid peer), every
queued notification fails, about 25 a minute (the reviewer's probe: 20 rows `failed` in one pass).

Nothing is lost — `job-radar notifications resend --failed` queues them again after the fix — but the owner
learns of it only from `/status`. Options: pause (doubling) after N consecutive `failed` in a row; or treat a
second identical 400 description in a row as global. Decide when PR 9b's `/status` shows how often 400s occur.
