"""The hard checks on a letter, in code rather than the model (docs/specs/week-4.md, PR 19c, "Hard checks").

A letter is plain text, one sentence per line, 4-6 lines. A line that states a fact about the owner ends,
after its final punctuation, with one or more markers `[c:123]`: chunks this run's searches returned. Numbers
must come from the line's cited chunks or from the vacancy. No masked token, and no email or phone number
other than the vacancy's own.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass

from job_radar.rag.text import contacts

MIN_LINES, MAX_LINES = 4, 6
MIN_CITED_LINES = 2

_MARKER = re.compile(r"\[c:(\d+)\]")
_STRIP = re.compile(r"\s*\[c:\d+\]")
_TRAILING = re.compile(r"(?:\s*\[c:\d+\])+\s*$")
_MASKED = re.compile(r"\[(?:email|phone|handle|url)\]")
# A sentence end: punctuation, any closing quotes or brackets, whitespace, then a capital letter.
_SENTENCE_END = re.compile(r"([.!?…])[\"'»”’)\]]*\s+(?=[A-ZА-ЯЁ])")
# Words that end in a period without ending a sentence (lower-cased; single letters are initials).
ABBREVIATIONS = frozenset(
    {"node.js", "e.g.", "i.e.", "vs.", "dr.", "mr.", "ms.", "sr.", "jr.", "inc.", "ltd.", "т.е.", "т.д."}
)
# A number: digits with thousands groups (`1,000,000`) or an optional decimal part (`2.5`, `2,5`), then an
# optional suffix: ×/x, %, or a magnitude (K, M, B, тыс, млн, млрд), so `2.5K` never matches `2.5M`.
_NUMBER = re.compile(
    r"(?<![\d.,])(\d{1,3}(?:,\d{3})+(?![\d,])|\d+(?:\.\d+|,\d{1,2}(?!\d))?)"
    r"(?:\s?([×%]|x(?![A-Za-z]))|([kKMB])(?![A-Za-z])|\s?(тыс|млн|млрд)(?![а-я]))?"
)


@dataclass(frozen=True)
class Line:
    text: str  # as written, markers included
    stripped: str  # markers removed, with the space before them
    markers: tuple[int, ...]


@dataclass(frozen=True)
class Number:
    value: str  # "2.5"
    suffix: str  # "", "×" or "%"


def strip_markers(text: str) -> str:
    return _STRIP.sub("", text)


def parse(text: str) -> list[Line]:
    """Non-empty lines, each with its markers."""
    out = []
    for raw in text.strip().split("\n"):
        line = raw.strip()
        if line:
            out.append(Line(line, strip_markers(line).strip(), tuple(int(m) for m in _MARKER.findall(line))))
    return out


def numbers(text: str) -> set[Number]:
    """Number tokens, normalized: `2,5` is `2.5`, `1,000` is `1000`, `x` is `×`, `k` is `K`. `2021–2026` is
    two numbers."""
    out = set()
    for m in _NUMBER.finditer(text):
        digits = m.group(1)
        value = (
            digits.replace(",", "")
            if re.fullmatch(r"\d{1,3}(?:,\d{3})+", digits)
            else digits.replace(",", ".")
        )
        suffix = m.group(2) or m.group(3) or m.group(4) or ""
        suffix = {"x": "×", "k": "K"}.get(suffix, suffix)
        out.add(Number(value, suffix))
    return out


def found_in(number: Number, pool: set[Number]) -> bool:
    """A whole-token match. A number written without a suffix also matches the same number with one ("6.5
    times" against "6.5×"); with a suffix, the suffix must match too."""
    if number in pool:
        return True
    return not number.suffix and any(n.value == number.value for n in pool)


def sentence_breaks(line: str) -> list[str]:
    """Places where a second sentence starts, as the word before the break; decimals, initials and the
    abbreviations do not count."""
    breaks = []
    for m in _SENTENCE_END.finditer(line):
        if m.group(1) == ".":
            word = line[: m.start() + 1].split()[-1] if line[: m.start() + 1].split() else ""
            bare = word.lstrip("\"'«“‘([")
            if bare.lower() in ABBREVIATIONS or (len(bare) == 2 and bare[0].isalpha()):
                continue
        breaks.append(line[max(0, m.start() - 20) : m.end()])
    return breaks


def check(text: str, *, allowed: Iterable[int], chunk_texts: dict[int, str], vacancy_text: str) -> list[str]:
    """Every problem with the letter, as messages for the repair turn (they quote the letter, never a
    chunk). `allowed`: chunk ids this run's searches returned; `chunk_texts`: their texts."""
    lines = parse(text)
    if not lines:
        return ["the letter is empty"]
    allowed_ids = set(allowed)
    vacancy_numbers = numbers(vacancy_text)
    vacancy_contacts = set(contacts(vacancy_text))
    errors = []
    if not MIN_LINES <= len(lines) <= MAX_LINES:
        errors.append(
            f"the letter has {len(lines)} lines; it needs {MIN_LINES}-{MAX_LINES}, one sentence each"
        )
    cited = [line for line in lines if line.markers]
    if len(cited) < MIN_CITED_LINES:
        errors.append(f"{len(cited)} lines cite a chunk; at least {MIN_CITED_LINES} must")
    for n, line in enumerate(lines, 1):
        unknown = sorted({m for m in line.markers if m not in allowed_ids})
        if unknown:
            cited_ids = ", ".join(f"[c:{u}]" for u in unknown)
            errors.append(
                f"line {n} cites {cited_ids}, which no search of this run returned: remove the marker or cite"
                " a chunk you retrieved"
            )
        if line.markers and _MARKER.search(_TRAILING.sub("", line.text)):
            errors.append(f"line {n}: markers go at the end of the line, after its final punctuation")
        for brk in sentence_breaks(line.stripped):
            errors.append(f"line {n} holds more than one sentence (at {brk!r}): one sentence per line")
        sources = set(vacancy_numbers)
        for m in line.markers:
            if m in chunk_texts:
                sources |= numbers(chunk_texts[m])
        for number in sorted(numbers(line.stripped), key=lambda x: (x.value, x.suffix)):
            if found_in(number, sources):
                continue
            shown = number.value + number.suffix
            if line.markers:
                errors.append(f"line {n}: {shown} is not in the chunks it cites or in the vacancy")
            else:
                errors.append(f"line {n}: {shown} has no citation and is not in the vacancy")
    stripped = strip_markers(text)
    if _MASKED.search(stripped):
        errors.append("the letter holds a masked token ([email], [phone], [handle] or [url]): leave it out")
    for contact in contacts(stripped):
        if contact not in vacancy_contacts:
            errors.append("the letter holds an email address or a phone number: leave it out")
            break
    return errors
