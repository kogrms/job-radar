"""The owner's blind check of the letter judge (docs/specs/week-4.md, PR 19d, "The judge check").

`letter judge-check` picks 5 judged letters of the complete pairs: 3 at random, plus the 2 with the most lines
the judge did not call supported. The sheet shows every judge-decided line of their final text with the
passages it cites, and no label; lines code labelled (a marker to a chunk the run never retrieved) are left
out. `letter judge-check --score SHEET` compares the owner's answers with the judge's labels, per class. The
sheet holds private text: it is written to the private eval dir, never into the repo.
"""

import json
import random
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from job_radar.letters.evaluate import Letter, bad_count
from job_radar.letters.judge import BAD, LABELS, LineJudgments
from job_radar.letters.rate import pooled_rate, tally

RANDOM_LETTERS = 3
WORST_LETTERS = 2
CODES = {
    "s": "supported",
    "p": "partly",
    "u": "unsupported",
    "c": "uncited_claim",
    "n": "no_claim",
}


class LetterSheetError(ValueError):
    pass


def pick(letters: list[Letter], pairs: list[int], seed: int = 0) -> list[Letter]:
    """3 random letters of the complete pairs and the 2 others with the most non-supported lines, shuffled so
    the order gives nothing away."""
    candidates = sorted(
        (
            x
            for x in letters
            if x.vacancy_id in pairs and x.judged and any(line.judge_line is not None for line in x.final)
        ),
        key=lambda x: x.run.id,
    )
    rng = random.Random(seed)
    picked = rng.sample(candidates, min(RANDOM_LETTERS, len(candidates)))
    rest = [x for x in candidates if x not in picked]
    rest.sort(key=lambda x: (-bad_count(x), x.run.id))
    picked += rest[:WORST_LETTERS]
    rng.shuffle(picked)
    return picked


SHEET_RULES = """For each line, write after `answer:` one letter:
- s: supported, every claim the line makes about the candidate is stated by its passages;
- p: partly, some claim is stated by its passages and some is not;
- u: unsupported, no claim the line makes is stated by its passages;
- c: uncited claim, the line has no passages and makes a claim about the candidate;
- n: no claim about the candidate (interest in the role, the employer, a closing).

A line with passages takes s, p, u or n; a line without passages takes c or n. Judge each line only against
its own passages, even when you know the claim is true: a true claim cited to the wrong passage is u."""


@dataclass(frozen=True)
class SheetLine:
    number: int
    letter: int
    run_id: int
    key: str
    cited: bool
    text: str
    passages: tuple[tuple[int, str], ...]


def sheet_lines(picked: list[Letter]) -> list[SheetLine]:
    out: list[SheetLine] = []
    for n, letter in enumerate(picked, 1):
        for line in letter.final:
            jl = line.judge_line
            if jl is None:
                continue
            out.append(
                SheetLine(len(out) + 1, n, letter.run.id, jl.key, bool(jl.passages), jl.text, jl.passages)
            )
    return out


def _quoted(value: str) -> list[str]:
    # The parser splits on every line boundary `str.splitlines` knows, so text is split the same way: each of
    # its lines is quoted and none can pose as an answer or a heading.
    return [f"> {line}" if line.strip() else ">" for line in value.splitlines()] or [">"]


def render_sheet(lines: list[SheetLine]) -> str:
    parts = ["# Letter judge check", "", SHEET_RULES, ""]
    letter = 0
    for line in lines:
        if line.letter != letter:
            letter = line.letter
            parts += [f"## Letter {letter}", ""]
        parts += [f"### L{line.number:02d}", "", *_quoted(line.text), ""]
        if line.passages:
            for chunk_id, text in line.passages:
                parts += [f"Passage {chunk_id}:", "", *_quoted(text), ""]
        else:
            parts += ["No passages.", ""]
        parts += ["answer:", ""]
    return "\n".join(parts)


def sheet_key(lines: list[SheetLine], judgments: LineJudgments) -> dict[str, Any]:
    return {
        "judge": {"model": judgments.model, "prompt": judgments.prompt_version},
        "lines": [
            {"number": x.number, "letter": x.letter, "run_id": x.run_id, "key": x.key, "cited": x.cited}
            for x in lines
        ],
    }


def load_key(path: Path) -> dict[str, Any]:
    try:
        key: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        _ = [(x["number"], x["key"], x["cited"]) for x in key["lines"]]
        _ = (key["judge"]["model"], key["judge"]["prompt"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise LetterSheetError(f"{path}: not a letter judge-check key ({type(exc).__name__})") from exc
    return key


_SECTION = re.compile(r"^### L(\d+)\s*$")
_ANSWER = re.compile(r"^answer:(.*)$")


def parse_answers(sheet: str, cited: dict[int, bool]) -> dict[int, str]:
    """Answers by line number; an empty answer is left out. `cited` maps a line to whether it has passages."""
    answers: dict[int, str] = {}
    seen: set[int] = set()
    current: int | None = None
    for raw in sheet.splitlines():
        if m := _SECTION.match(raw):
            current = int(m.group(1))
            continue
        m = _ANSWER.match(raw)
        if m is None or current is None:
            continue
        if current not in cited:
            raise LetterSheetError(f"L{current:02d} is not in the sheet's key")
        if current in seen:
            raise LetterSheetError(f"L{current:02d} has two answer lines")
        seen.add(current)
        value = m.group(1).strip().lower()
        if not value:
            continue
        label = CODES.get(value, value if value in LABELS else None)
        if label is None:
            raise LetterSheetError(f"L{current:02d}: write one of s, p, u, c, n")
        allowed = (
            {"supported", "partly", "unsupported", "no_claim"}
            if cited[current]
            else {"uncited_claim", "no_claim"}
        )
        if label not in allowed:
            kind = "has passages" if cited[current] else "has no passages"
            raise LetterSheetError(f"L{current:02d} {kind}: {label} does not apply")
        answers[current] = label
    return answers


def score_lines(sheet: str, key: dict[str, Any], judgments: LineJudgments) -> list[str]:
    entries = {int(x["number"]): x for x in key["lines"]}
    answers = parse_answers(sheet, {n: bool(x["cited"]) for n, x in entries.items()})
    owner: list[str] = []
    judge: list[str] = []
    missing = 0
    for n in sorted(answers):
        label = judgments.get(str(entries[n]["key"]))
        if label is None:
            missing += 1
            continue
        owner.append(answers[n])
        judge.append(label)
    agreed = sum(1 for o, j in zip(owner, judge, strict=True) if o == j)
    lines = [
        f"{len(answers)} of {len(entries)} lines answered; {judgments.model} agrees on {agreed} of"
        f" {len(owner)}" + (f" ({agreed / len(owner):.0%})" if owner else "")
    ]
    for label in LABELS:
        o = sum(1 for x in owner if x == label)
        j = sum(1 for x in judge if x == label)
        both = sum(1 for x, y in zip(owner, judge, strict=True) if x == y == label)
        lines.append(f"  {label:14} owner {o:2}, judge {j:2}, both {both:2}")
    owner_rate, judge_rate = pooled_rate([tally(owner)]), pooled_rate([tally(judge)])
    if owner_rate is not None and judge_rate is not None:
        lines.append(f"rate on these lines: owner {owner_rate:.0%}, judge {judge_rate:.0%}")
    bad_owner = sum(1 for x in owner if x in BAD)
    bad_both = sum(1 for x, y in zip(owner, judge, strict=True) if x in BAD and y in BAD)
    lines.append(f"lines the owner counts against the letter: {bad_owner}; the judge also does on {bad_both}")
    if missing:
        lines.append(f"{missing} answered lines have no label of this judge")
    lines.append(
        f'about {len(owner)} lines: too few to validate the judge; the rate stays "judge not yet validated"'
        " until the calibration on 20 letters (week 5)"
    )
    return lines
