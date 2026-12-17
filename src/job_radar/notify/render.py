"""Message texts (docs/specs/week-2.md, PR 9, "Message").

Plain text, no parse mode. A vacancy message carries no decision, verdict, reason, sample mark or quote: the
renderer gets a `Card` built from the vacancy alone, so a sampled `no` is shaped exactly like a `yes`.

Title, company and location come from job boards and are untrusted: they are cut to fixed lengths, stripped of
control and format characters (bidi overrides, zero-width), and every character Telegram builds a link,
mention, command, hashtag, cashtag or phone number from is followed by a word joiner, so Telegram links
nothing in them. The only link is the vacancy URL, shown only when it is https, after its real host.
"""

import unicodedata
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

WORD_JOINER = "\u2060"
LINK_CHARS = frozenset(".@/:#$+")
TITLE_CHARS = 200
COMPANY_CHARS = 120
LOCATION_CHARS = 300
URL_CHARS = 2000
# Room is left for the reference and PR 10's decision line under Telegram's 4096.
TEXT_CHARS = 3800
HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp"})


@dataclass(frozen=True)
class Card:
    title: str
    company: str
    location: str
    source: str
    first_seen_at: datetime
    url: str


def defang(value: str, limit: int) -> str:
    """Untrusted text made inert: one line, no hidden characters, nothing Telegram would make an entity of.
    NFKC first, so fullwidth or compatibility forms of the link characters (U+FF20 for `@`, ...) are caught
    too."""
    value = unicodedata.normalize("NFKC", value)
    visible = "".join(
        " " if ch.isspace() else ch
        for ch in value
        if ch.isspace() or unicodedata.category(ch) not in HIDDEN_CATEGORIES
    )
    cut = " ".join(visible.split())[:limit]
    return "".join(ch + WORD_JOINER if ch in LINK_CHARS else ch for ch in cut)


def safe_link(url: str) -> tuple[str, str] | None:
    """(host, url) when the URL may be shown as the message's one link, else None.

    Refused: anything but https, whitespace or hidden characters, a backslash (browsers read it as `/`,
    Python's urlsplit as part of the userinfo, so the shown host could differ from the real one), and any
    userinfo (`user@host`: job links never need it, and it is the classic way to fake a host)."""
    if len(url) > URL_CHARS or "\\" in url:
        return None
    if any(ch.isspace() or unicodedata.category(ch) in HIDDEN_CATEGORIES for ch in url):
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme != "https" or not host or "@" in parts.netloc:
        return None
    return host, url


def reference(send_id: int) -> str:
    """The send id in base 36: short, and no `#` (that would be a hashtag)."""
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    n = send_id
    while True:
        n, r = divmod(n, 36)
        out = digits[r] + out
        if n == 0:
            return out


def _finish(body: str, send_id: int) -> str:
    return f"{body[:TEXT_CHARS]}\nref {reference(send_id)}"


def render_vacancy(card: Card, send_id: int) -> str:
    link = safe_link(card.url)
    lines = [
        defang(card.title, TITLE_CHARS),
        defang(card.company, COMPANY_CHARS),
        defang(card.location, LOCATION_CHARS),
        f"{card.source}, first seen {card.first_seen_at:%Y-%m-%d}",
        f"{defang(link[0], 255)}: {link[1]}" if link else "(no link)",
    ]
    return _finish("\n".join(lines), send_id)


UNDECIDED_CAUSES = {
    "llm_failed": "eligibility_llm failed",
    "held_pending": "pending for over an hour (budget cap, credits?)",
    "absent": "no eligibility_llm run",
    "rules_failed": "eligibility_rules failed",
    # The fit gate (docs/specs/week-3.md, PR 18b): shown by eligibility, waiting for a usable fit.
    "fit_failed": "fit failed",
    "extract_failed": "extract failed (fit has no input)",
    "fit_held": "no fit an hour after the eligibility decision (budget cap, profile re-run?)",
    "no_fit_step": "no fit step: the profile is missing or empty, nothing is sent",
}
RETRY_STEPS = ("eligibility_rules", "eligibility_llm", "extract", "fit")


def render_summary(counts: dict[str, int], send_id: int) -> str:
    total = sum(counts.values())
    lines = [f"Daily summary: {total} vacancies are waiting for a decision."]
    lines += [f"- {UNDECIDED_CAUSES.get(k, k)}: {n}" for k, n in counts.items() if n]
    if counts.get("no_fit_step"):
        lines.append("Mount PROFILE_FILE (PROFILE_FILE_HOST in .env) and restart the worker.")
    lines.append("Retry after fixing the cause:")
    lines += [f"job-radar steps retry-failed --step {step}" for step in RETRY_STEPS]
    return _finish("\n".join(lines), send_id)
