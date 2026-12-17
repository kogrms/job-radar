"""Two chunking strategies over a normalized, masked text (docs/specs/week-4.md, PR 19a).

Both return chunks whose `text` is exactly `masked[start:end]`, so offsets serve the hit rule and citations.
`embed_text` adds context the embedding sees but the source does not hold (the heading path, a table row's
header). Both respect a hard cap of `CAP` characters per chunk.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass

from job_radar.rag.text import fence_spans

CHUNKER_VERSION = "c1"  # bump on any change below: every document is then redone
TARGET = 800
CAP = 1200
OVERLAP = 120  # 15% of TARGET, for `fixed`
SEP = " \u203a "  # single right-pointing angle quote, the spec's heading-path separator

_WS = re.compile(r"\s")
_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t#]*$")
_TABLE_ROW = re.compile(r"^[ \t]*\|")
_TABLE_SEP = re.compile(r"^[ \t]*\|?[ \t]*:?-{3,}:?[ \t]*(\|[ \t]*:?-{3,}:?[ \t]*)*\|?[ \t]*$")
_LIST_ITEM = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]+")
_SENTENCE_END = re.compile(r"[.!?…](?=\s)")


@dataclass(frozen=True)
class Chunk:
    ord: int
    heading_path: str
    text: str
    start: int
    end: int
    embed_text: str


def _trim(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def _cut(text: str, start: int, end_limit: int, target: int) -> int:
    """Where a piece starting at `start` should end: at a sentence end, else whitespace, in the last 40% of
    `target`; else the first whitespace before `CAP`; else at `CAP`."""
    n = len(text)
    if start + target >= end_limit:
        return end_limit
    lo, hi = start + int(target * 0.6), start + target
    window = text[lo:hi]
    sentence = [m.end() for m in _SENTENCE_END.finditer(window)]
    if sentence:
        return lo + sentence[-1]
    spaces = [m.start() for m in _WS.finditer(window)]
    if spaces:
        return lo + spaces[-1]
    m = _WS.search(text, hi, min(start + CAP, end_limit, n))
    return m.start() if m else min(start + CAP, end_limit)


def _pieces(text: str, start: int, end: int) -> Iterator[tuple[int, int]]:
    """Split [start, end) into trimmed pieces of about TARGET characters, none over CAP."""
    pos = start
    while pos < end:
        stop = _cut(text, pos, end, TARGET)
        s, e = _trim(text, pos, stop)
        if e > s:
            yield s, e
        pos = max(stop, pos + 1)


def chunk_fixed(text: str, name: str) -> list[Chunk]:
    """Windows of ~TARGET characters with OVERLAP, cut at whitespace. The heading path is the file name."""
    chunks: list[Chunk] = []
    n = len(text)
    start, _ = _trim(text, 0, n)
    while start < n:
        stop = _cut(text, start, n, TARGET)
        s, e = _trim(text, start, stop)
        if e > s:
            body = text[s:e]
            chunks.append(Chunk(len(chunks), name, body, s, e, f"{name}\n{body}"))
        if stop >= n:
            break
        nxt = max(stop - OVERLAP, start + 1)
        m = _WS.search(text, nxt, stop)  # start the overlap at a word boundary
        nxt = m.end() if m else stop
        start, _ = _trim(text, nxt, n)
    return chunks


@dataclass
class _Unit:
    start: int
    end: int
    path: str
    header: str | None  # a table row's header row; None for other units
    section: int = 0  # counts headings, so two sections with the same heading text never merge


def _units(text: str, name: str) -> Iterator[_Unit]:
    """Paragraphs, list items, code blocks and table rows, each with its heading path. Headings themselves
    are not units: their text is in the path. Code blocks come from `fence_spans`, the masker's parser: an
    unclosed fence is prose, so it cannot swallow the headings after it."""
    lines = text.split("\n")
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line) + 1)
    fences = dict(fence_spans(lines))
    headings: list[tuple[int, str]] = []
    path = name
    section = 0
    cur: _Unit | None = None
    header: str | None = None  # the current table's header row
    in_table = False
    i = 0
    while i < len(lines):
        line, start = lines[i], starts[i]
        end = start + len(line)
        if i in fences:  # a whole closed code block is one unit
            if cur:
                yield cur
            close = fences[i]
            yield _Unit(start, starts[close] + len(lines[close]), path, None, section)
            cur, in_table, i = None, False, close + 1
            continue
        i += 1
        if m := _HEADING.match(line):
            if cur:
                yield cur
            cur, in_table = None, False
            level = len(m.group(1))
            headings = [h for h in headings if h[0] < level] + [(level, m.group(2).strip())]
            path = SEP.join([name, *(h[1] for h in headings)])
            section += 1
            continue
        if _TABLE_ROW.match(line):
            if cur:
                yield cur
                cur = None
            if not in_table:
                in_table, header = True, line.strip()
            elif not _TABLE_SEP.match(line):
                yield _Unit(start, end, path, header, section)
            continue
        in_table = False
        if not line.strip():
            if cur:
                yield cur
            cur = None
            continue
        if _LIST_ITEM.match(line) or cur is None:
            if cur:
                yield cur
            cur = _Unit(start, end, path, None, section)
        else:
            cur.end = end
    if cur:
        yield cur


def chunk_structure(text: str, name: str) -> list[Chunk]:
    """Markdown-aware: never crosses a heading; a table row is its own chunk (its header goes to
    `embed_text`, not `text`); paragraphs and list items are grouped up to TARGET; longer ones are split."""
    chunks: list[Chunk] = []

    def emit(s: int, e: int, path: str, header: str | None) -> None:
        s, e = _trim(text, s, e)
        for ps, pe in _pieces(text, s, e) if e - s > CAP else [(s, e)]:
            body = text[ps:pe]
            lead = f"{path}\n{header}\n" if header else f"{path}\n"
            chunks.append(Chunk(len(chunks), path, body, ps, pe, lead + body))

    group: _Unit | None = None
    for unit in _units(text, name):
        if unit.header is not None:  # a table row stands alone
            if group:
                emit(group.start, group.end, group.path, None)
                group = None
            emit(unit.start, unit.end, unit.path, unit.header)
            continue
        if group and group.section == unit.section and unit.end - group.start <= TARGET:
            group.end = unit.end
            continue
        if group:
            emit(group.start, group.end, group.path, None)
        group = _Unit(unit.start, unit.end, unit.path, None, unit.section)
    if group:
        emit(group.start, group.end, group.path, None)
    return chunks


STRATEGIES = {"fixed": chunk_fixed, "structure": chunk_structure}
