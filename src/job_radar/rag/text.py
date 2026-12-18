"""Text normalization and masking before anything is stored (docs/specs/week-4.md, "Privacy").

Every source goes through `normalize` and then `mask`; chunk offsets, gold quotes and citations all live in
the masked text, so one coordinate system serves the index and the eval. Masked values never reach the
embedding API, a prompt or a letter. People's names are not masked (owner's answer 4).

`fence_spans` is the one markdown code-fence parser: the masker and the `structure` chunker both use it, so a
stray or unclosed fence is read the same way everywhere.
"""

import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

MASKER_VERSION = "m2"  # bump on any change below: every document is then redone

# \w is Unicode: Cyrillic and accented addresses, punycode domains (xn--...) included.
_EMAIL = re.compile(r"(?<![\w.+-])\w[\w.%+-]*@[\w-]+(?:\.[\w-]+)*\.[\w-]{2,}")
# Personal profile links: LinkedIn profiles, Telegram links (all its domains and the app scheme), a GitHub
# user page (not a repository).
_URL = re.compile(
    r"(?:https?://)?(?:www\.)?"
    r"(?:linkedin\.com/in/[\w%.-]+/?"
    r"|(?:t|telegram)\.(?:me|dog)/[\w+]+/?"
    r"|github\.com/[A-Za-z0-9-]+(?![A-Za-z0-9-]|/[\w.-]))"
    r"|tg://resolve\?domain=\w+",
    re.IGNORECASE,
)
# Telegram usernames are 5-32 characters: "@app" stays.
_HANDLE = re.compile(r"(?<![\w.@/\[])@([A-Za-z][A-Za-z0-9_]{4,31})\b")
# A phone candidate: digits with spaces (also no-break and thin), dots, dashes (also en dash and the
# no-break hyphen), slashes, parentheses or one line break (a number wrapped in a CV). `_phone_end` picks the
# longest valid phone at its start.
_SEP = " \t\u00a0\u2009\u202f().\\-\u2010\u2011\u2013/"
_PHONE = re.compile(rf"(?<![\w+/.-])\+?\(?\d[\d{_SEP}\n]{{7,24}}\d(?![\w/:-]|\.\d)")
_MONTH_YEAR = re.compile(r"(?<!\d)\d{1,2}[./](?:19|20)\d{2}(?!\d)")  # "03.2020-07.2021"
_DATE_START = re.compile(r"^\d{4}[-./]\d{1,2}[-./]\d{1,2}|^\d{1,2}[-./]\d{1,2}[-./]\d{2,4}")
_DECIMAL = re.compile(r"(?<![\d.])\d+\.\d+(?![\d.])")
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_DECORATOR = re.compile(r"^\s*@[A-Za-z_][\w.]*(?:\(.*\))?\s*$")


def normalize(text: str) -> str:
    """NFC with LF line endings: the form every offset is taken in."""
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))


def fence_spans(lines: list[str]) -> list[tuple[int, int]]:
    """Closed code fences as (opening line, closing line) indices, CommonMark style: the closer is the same
    character repeated at least as often, with nothing after it, so "```py" never closes a fence and a "````"
    fence may hold "```" lines. An opening line with no closer is not a fence: it stays prose, so a stray
    fence can neither swallow the headings after it nor hide what follows it from the masker."""
    spans: list[tuple[int, int]] = []
    i = 0
    while i < len(lines):
        m = _FENCE_OPEN.match(lines[i])
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            marker = m.group(1)
            closer = re.compile(rf"^ {{0,3}}{re.escape(marker[0])}{{{len(marker)},}}\s*$")
            end = next((j for j in range(i + 1, len(lines)) if closer.match(lines[j])), None)
            if end is not None:
                spans.append((i, end))
                i = end + 1
                continue
        i += 1
    return spans


def _decorator_ranges(text: str) -> list[tuple[int, int]]:
    """Character ranges of decorator-shaped lines inside closed fences. Only there is `@name` left alone:
    repo docs are sources, and a Python decorator is not a person."""
    lines = text.split("\n")
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line) + 1)
    out = []
    for a, b in fence_spans(lines):
        for j in range(a + 1, b):
            if _DECORATOR.match(lines[j]):
                out.append((starts[j], starts[j] + len(lines[j])))
    return out


def _canon(value: str) -> str:
    v = value.lower().strip().rstrip("/")
    v = re.sub(r"^https?://", "", v)
    v = re.sub(r"^www\.", "", v)
    return v.lstrip("@")


def _phone_end(candidate: str, before: str) -> int | None:
    """End of the longest phone at the start of `candidate`, or None. A greedy candidate may run on into the
    next number ("+381 64 123 4567 2026"); its prefixes ending at a digit group are tried, longest first."""
    ends = [m.end() for m in re.finditer(r"\d+", candidate)]
    for end in reversed(ends):
        if _is_phone(candidate[:end], before):
            return end
    return None


def _is_phone(candidate: str, before: str) -> bool:
    # One line break is allowed only inside an international number ("+381 64" / "1234567").
    if "\n" in candidate and (not candidate.startswith("+") or candidate.count("\n") > 1):
        return False
    groups = re.findall(r"\d+", candidate)
    digits = sum(len(g) for g in groups)
    if not 9 <= digits <= 15:
        return False
    plus = candidate.startswith("+")
    # A bare run of digits without "+" is an id (a job posting, a VAT number), not a phone.
    if not plus and len(groups) == 1:
        return False
    if "isbn" in before.lower():
        return False
    if _DATE_START.match(candidate.lstrip("+(")) or _MONTH_YEAR.search(candidate):
        return False
    # Runs of years ("2019-2021-2023") are not phones.
    if all(len(g) == 4 and g[:2] in ("19", "20") for g in groups):
        return False
    # Decimals: "3.14159", "0.912 0.854 0.771", "1.5 2.5 3.5".
    decimals = _DECIMAL.findall(candidate)
    if len(groups) == 2 and len(decimals) == 1 and not plus:
        return False
    if len(decimals) >= 2 or re.search(r"(?<!\d)0\.\d", candidate):
        return False
    # Thousands: "1 234 567 890", "120 000 - 150 000" (groups of three after a short first one).
    return plus or not (len(groups[0]) <= 3 and all(len(g) == 3 for g in groups[1:]))


@dataclass(frozen=True)
class Masked:
    text: str
    counts: Counter[str]


Keep = Callable[[re.Match[str]], bool]


def mask(text: str, owner_handles: tuple[str, ...] = ()) -> Masked:
    """Replace emails, personal profile links, handles and phone numbers. The owner's own handles and
    profile URLs (from the sources file) stay. Order matters: emails before handles, so an address is never
    half-masked as a handle."""
    own = {_canon(h) for h in owner_handles}
    counts: Counter[str] = Counter()

    def keep_own(m: re.Match[str]) -> bool:
        return _canon(m.group(0)) in own

    def sub(kind: str, token: str, pattern: re.Pattern[str], value: str, keep: Keep) -> str:
        def repl(m: re.Match[str]) -> str:
            if keep(m):
                return m.group(0)
            counts[kind] += 1
            return token

        return pattern.sub(repl, value)

    def phone(m: re.Match[str]) -> str:
        cand = m.group(0)
        end = _phone_end(cand, m.string[max(0, m.start() - 8) : m.start()])
        if end is None:
            return cand
        counts["phone"] += 1
        return "[phone]" + cand[end:]

    out = sub("email", "[email]", _EMAIL, text, keep_own)
    out = sub("url", "[url]", _URL, out, keep_own)
    protected = _decorator_ranges(out)

    def keep_handle(m: re.Match[str]) -> bool:
        return keep_own(m) or any(a <= m.start() < b for a, b in protected)

    out = sub("handle", "[handle]", _HANDLE, out, keep_handle)
    out = _PHONE.sub(phone, out)
    return Masked(out, counts)


def contacts(text: str) -> list[str]:
    """The emails and phone numbers `mask` would replace, as they appear in `text` (the letter checks use it
    to tell a vacancy's own contact from a leaked one)."""
    found = [m.group(0) for m in _EMAIL.finditer(text)]
    for m in _PHONE.finditer(text):
        end = _phone_end(m.group(0), text[max(0, m.start() - 8) : m.start()])
        if end is not None:
            found.append(m.group(0)[:end])
    return found


def residual_counts(masked: str, owner_handles: tuple[str, ...] = ()) -> Counter[str]:
    """What the masker may have missed, as counts only (never the matches): `@` before a word character
    (decorator lines in code fences excepted), runs of 9+ digits, and Telegram / LinkedIn links other than
    the owner's."""
    own = {_canon(h) for h in owner_handles}
    protected = _decorator_ranges(masked)
    counts: Counter[str] = Counter()
    counts["at_sign"] = sum(
        1 for m in re.finditer(r"@\w", masked) if not any(a <= m.start() < b for a, b in protected)
    )
    counts["digit_runs"] = len(re.findall(r"\d{9,}", masked))
    links = r"(?:t\.me|telegram\.(?:me|dog)|linkedin\.com/in)/[\w%.+-]*"
    for m in re.finditer(links, masked, re.IGNORECASE):
        if _canon(m.group(0)) not in own:
            counts["profile_links"] += 1
    return counts
