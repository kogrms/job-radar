"""The owner's blind check of the judge (docs/specs/week-4.md, PR 19b, "Judged relevance").

`rag judge-check` samples pairs (question, passage) the judge labelled and the gold quotes do not decide: half
it said state a fact, half it said state none. A stronger model judges the same pairs, and the owner gets a
sheet with the question, the facts and the passage, and no label. `rag judge-check --score SHEET` then
compares both judges with the owner's answers. The sheet holds private text: it is written next to the eval
set, never into the repo.
"""

import json
import random
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from job_radar.llm.client import MAX_ATTEMPTS
from job_radar.rag.evalset import Question
from job_radar.rag.evaluate import STOPS, Judge, StaleIndex, stale_documents
from job_radar.rag.judge import BATCH, Judgments, fact_wordings, passage_key, question_key
from job_radar.rag.metrics import Span, quote_facts


class SheetError(ValueError):
    pass


@dataclass(frozen=True)
class Pair:
    question: Question
    qkey: str
    pkey: str
    chunk_id: int
    passage: str
    label: frozenset[int]  # the judge's


async def candidate_pairs(
    sessionmaker: async_sessionmaker[AsyncSession],
    questions: list[Question],
    docs: dict[str, str],
    judgments: Judgments,
) -> list[Pair]:
    """Pairs of the current eval set the judge labelled, on chunks the index still holds unchanged, that hit
    no gold quote (the eval already checks the judge on those). Refuses a stale index, whose offsets would
    misplace the gold quotes."""
    by_qkey = {question_key(q, fact_wordings(q, docs)): q for q in questions}
    keys = [k for k in judgments.labels if k[0] in by_qkey]
    ids = sorted({judgments.chunk_ids[k] for k in keys})
    paths = {q.path for question in questions for fact in question.facts for q in fact.quotes}
    async with sessionmaker() as session:
        if stale := await stale_documents(session, docs, paths):
            raise StaleIndex(
                f"{len(stale)} documents of the eval set are not current in the index: run `rag index`"
            )
        rows = await session.execute(
            text(
                "SELECT c.id, d.path, c.embed_text, c.char_start, c.char_end FROM rag_chunks c"
                " JOIN rag_documents d ON d.id = c.document_id WHERE c.id = ANY(:ids)"
            ),
            {"ids": ids},
        )
        chunks = {int(r.id): r for r in rows}
    pairs = []
    for qkey, pkey in sorted(keys):
        chunk = chunks.get(judgments.chunk_ids[(qkey, pkey)])
        if chunk is None or passage_key(chunk.embed_text) != pkey:
            continue  # re-indexed since: the passage the label was made on is gone
        question = by_qkey[qkey]
        if quote_facts(question, Span(chunk.path, chunk.char_start, chunk.char_end)):
            continue
        pairs.append(
            Pair(question, qkey, pkey, int(chunk.id), chunk.embed_text, judgments.labels[(qkey, pkey)])
        )
    return pairs


def sample(pairs: list[Pair], size: int, seed: int = 0) -> list[Pair]:
    """Half the judge called stating a fact, half not (the rarer side is topped up by the other), shuffled so
    the order gives nothing away."""
    rng = random.Random(seed)
    positive = [p for p in pairs if p.label]
    negative = [p for p in pairs if not p.label]
    picked = rng.sample(positive, min(size // 2, len(positive)))
    picked += rng.sample(negative, min(size - len(picked), len(negative)))
    if len(picked) < size:
        rest = [p for p in positive if p not in picked]
        picked += rng.sample(rest, min(size - len(picked), len(rest)))
    rng.shuffle(picked)
    return picked


async def judge_sample(
    picked: list[Pair], docs: dict[str, str], judge: Judge, judgments: Judgments, budget_usd: float
) -> str | None:
    """The check judge labels the sampled pairs it has not labelled yet; returns why it stopped, if it did."""
    by_question: dict[str, list[Pair]] = {}
    for p in picked:
        if judgments.get(p.qkey, p.pkey) is None:
            by_question.setdefault(p.qkey, []).append(p)
    for group in by_question.values():
        question = group[0].question
        facts = fact_wordings(question, docs)
        for start in range(0, len(group), BATCH):
            batch = group[start : start + BATCH]
            passages = [p.passage for p in batch]
            if judge.cost_usd + judge.call_usd(question.text, facts, passages) * MAX_ATTEMPTS > budget_usd:
                return f"budget ${budget_usd:.2f} reached"
            try:
                labels = await judge.judge(question.text, facts, passages)
            except STOPS as exc:
                return f"{type(exc).__name__}: {exc}"
            for p, label in zip(batch, labels, strict=True):
                judgments.put(p.qkey, p.pkey, label, question_id=question.id, chunk_id=p.chunk_id)
    return None


SHEET_RULES = """For each passage, write after `answer:` the numbers of the facts it states (for example `1`
or `1, 3`), or `-` when it states none. A passage states a fact when a reader of that passage alone learns the
fact: other words or another language count; the same topic without the information does not, and neither
does a guess from related details. When a fact has several parts, the passage states it if it gives the part
that answers the question. Judge each passage on its own, without looking anything up."""


def _one_line(value: str) -> str:
    return " ".join(value.split())


def render_sheet(picked: list[Pair], docs: dict[str, str]) -> str:
    parts = ["# Judge check", "", SHEET_RULES, ""]
    for n, p in enumerate(picked, 1):
        parts += [f"## P{n:02d}", "", f"**Question:** {_one_line(p.question.text)}", "", "**Facts:**", ""]
        for i, wordings in enumerate(fact_wordings(p.question, docs), 1):
            parts.append(f"{i}. " + " / ".join(_one_line(w) for w in wordings))
        parts += ["", "**Passage:**", ""]
        # The parser splits on every line boundary `str.splitlines` knows (\x0b, \x1c, \u2028, ...), so
        # the passage is split the same way: each of its lines is quoted and none can pose as an answer.
        parts += [f"> {line}" if line.strip() else ">" for line in p.passage.splitlines()]
        parts += ["", "answer:", ""]
    return "\n".join(parts)


def sheet_key(picked: list[Pair], judge: Judgments, check: Judgments) -> dict[str, Any]:
    return {
        "judge": {"model": judge.model, "prompt": judge.prompt_version},
        "check": {"model": check.model, "prompt": check.prompt_version},
        "pairs": [
            {
                "number": n,
                "question": p.question.id,
                "qkey": p.qkey,
                "pkey": p.pkey,
                "facts": len(p.question.facts),
            }
            for n, p in enumerate(picked, 1)
        ],
    }


_SECTION = re.compile(r"^## P(\d+)\s*$")
_ANSWER = re.compile(r"^answer:(.*)$")


def parse_answers(sheet: str, facts: dict[int, int]) -> dict[int, frozenset[int]]:
    """Answers by pair number; an empty answer is left out. `facts` maps a pair to its number of facts."""
    answers: dict[int, frozenset[int]] = {}
    seen: set[int] = set()
    current: int | None = None
    for line in sheet.splitlines():
        if m := _SECTION.match(line):
            current = int(m.group(1))
            continue
        m = _ANSWER.match(line)
        if m is None or current is None:
            continue
        value = m.group(1).strip()
        if current not in facts:
            raise SheetError(f"P{current:02d} is not in the sheet's key")
        if current in seen:
            raise SheetError(f"P{current:02d} has two answer lines")
        seen.add(current)
        if not value:
            continue
        if value == "-":
            answers[current] = frozenset()
            continue
        try:
            numbers = frozenset(int(x) for x in value.replace(",", " ").split())
        except ValueError:
            raise SheetError(f"P{current:02d}: write fact numbers or -") from None
        if any(not 1 <= x <= facts[current] for x in numbers):
            raise SheetError(f"P{current:02d}: fact numbers are 1..{facts[current]}")
        answers[current] = numbers
    return answers


@dataclass(frozen=True)
class Agreement:
    pairs: int
    exact: int  # pairs where the judge's set equals the owner's
    decisions: int  # (pair, fact) decisions
    agreed: int
    kappa: float | None  # Cohen's kappa on the (pair, fact) decisions; None when undefined


def agreement(owner: list[frozenset[int]], judge: list[frozenset[int]], facts: list[int]) -> Agreement:
    """Owner versus judge on the same pairs, per fact: does the passage state it?"""
    decisions = [
        (f in o, f in j) for o, j, n in zip(owner, judge, facts, strict=True) for f in range(1, n + 1)
    ]
    total = len(decisions)
    agreed = sum(1 for a, b in decisions if a == b)
    kappa = None
    if total:
        observed = agreed / total
        yes_owner = sum(1 for a, _ in decisions if a) / total
        yes_judge = sum(1 for _, b in decisions if b) / total
        expected = yes_owner * yes_judge + (1 - yes_owner) * (1 - yes_judge)
        if expected < 1:
            kappa = (observed - expected) / (1 - expected)
    exact = sum(1 for o, j in zip(owner, judge, strict=True) if o == j)
    return Agreement(len(owner), exact, total, agreed, kappa)


def score_lines(sheet: str, key: dict[str, Any], judge: Judgments, check: Judgments) -> list[str]:
    facts = {int(p["number"]): int(p["facts"]) for p in key["pairs"]}
    answers = parse_answers(sheet, facts)
    lines = [f"{len(answers)} of {len(facts)} pairs answered"]
    for judgments in (judge, check):
        owner, labels, counts = [], [], []
        missing = 0
        for p in key["pairs"]:
            n = int(p["number"])
            label = judgments.get(p["qkey"], p["pkey"])
            if n not in answers:
                continue
            if label is None:
                missing += 1
                continue
            owner.append(answers[n])
            labels.append(label)
            counts.append(facts[n])
        a = agreement(owner, labels, counts)
        kappa = "n/a" if a.kappa is None else f"{a.kappa:.2f}"
        share = a.agreed / a.decisions if a.decisions else 0.0
        line = (
            f"{judgments.model}: same facts on {a.exact} of {a.pairs} pairs; per fact {a.agreed} of"
            f" {a.decisions} ({share:.0%}), kappa {kappa}"
        )
        if missing:
            line += f"; {missing} answered pairs have no label of this judge"
        lines.append(line)
    return lines


def load_key(path: Path) -> dict[str, Any]:
    try:
        key: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        _ = [(p["number"], p["qkey"], p["pkey"], p["facts"]) for p in key["pairs"]]
        _ = (key["judge"]["model"], key["judge"]["prompt"], key["check"]["model"], key["check"]["prompt"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SheetError(f"{path}: not a judge-check key ({type(exc).__name__})") from exc
    return key
