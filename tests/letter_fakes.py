"""Fakes for the letter agent: a scripted agent provider (keyword embeddings, rerank answers, scripted turns),
turn builders, and a corpus with one injected note (docs/specs/week-4.md, PR 19c)."""

import asyncio
import inspect
import json
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from job_radar.db import make_sessionmaker
from job_radar.letters.agent import LetterAgent
from job_radar.llm.client import LLM
from job_radar.llm.ledger import Ledger
from job_radar.llm.provider import (
    FunctionCall,
    FunctionOutput,
    Item,
    Message,
    RawTurn,
    Reasoning,
    Tool,
    Usage,
)
from job_radar.rag.index import run_index
from job_radar.rag.sources import collect, load_config
from tests.llm_fakes import answer
from tests.rag_fakes import FIXTURES, MODEL, KeywordEmbedProvider, embedder

LETTER_FIXTURES = Path(__file__).parent / "fixtures" / "letters"
TURN_USAGE = Usage(input_tokens=3000, cached_input_tokens=0, output_tokens=300, reasoning_tokens=100)


@dataclass
class TurnCall:
    items: list[Item]
    tools: list[Tool]
    tool_choice: str
    max_output_tokens: int
    timeout_seconds: float


Step = Any  # RawTurn | BaseException | Callable[[TurnCall], RawTurn | Awaitable[RawTurn]]


@dataclass
class AgentProvider(KeywordEmbedProvider):
    """Turns come from `script`, one per call; a step may be a RawTurn, an exception to raise, or a function
    of the call (sync or async). Rerank calls score every passage 0, or raise `rerank_error`."""

    script: list[Step] = field(default_factory=list)
    turns: list[TurnCall] = field(default_factory=list)
    rerank_error: BaseException | None = None
    reranks: int = 0

    async def turn(self, **kw: Any) -> RawTurn:
        call = TurnCall(
            list(kw["items"]),
            list(kw["tools"]),
            kw["tool_choice"],
            kw["max_output_tokens"],
            kw["timeout_seconds"],
        )
        self.turns.append(call)
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            step = step(call)
            if inspect.isawaitable(step):
                step = await step
        assert isinstance(step, RawTurn)
        return step

    async def complete(self, **kw: Any) -> Any:
        self.reranks += 1
        if self.rerank_error is not None:
            raise self.rerank_error
        n = kw["messages"][0].content.count('<passage number="')
        return answer({"scores": [{"passage": i, "score": 0} for i in range(1, n + 1)]})


def search(query: str, call_id: str = "call_1", usage: Usage = TURN_USAGE) -> RawTurn:
    call = FunctionCall(call_id, "search_evidence", json.dumps({"query": query}))
    return RawTurn("", (Reasoning("rs_1", "enc"), call), (call,), None, None, usage, "fake-snap", "req")


def final(letter: str, *, usage: Usage = TURN_USAGE, incomplete: str | None = None) -> RawTurn:
    return RawTurn(letter, (Message("assistant", letter),), (), None, incomplete, usage, "fake-snap", "req")


def refusal(reason: str = "I can't help with that") -> RawTurn:
    return RawTurn("", (), (), reason, None, TURN_USAGE, "fake-snap", "req")


def returned_ids(call: TurnCall) -> list[int]:
    """Chunk ids the searches so far returned, in order."""
    ids: list[int] = []
    for item in call.items:
        if isinstance(item, FunctionOutput):
            ids += [int(i) for i in re.findall(r'chunk_id="(\d+)"', item.output)]
    return ids


def good_letter(call: TurnCall) -> RawTurn:
    """Four lines, two of them citing the first two chunks the searches returned; no numbers."""
    ids = returned_ids(call)
    return final(
        "\n".join(
            [
                f"I build product interfaces end to end. [c:{ids[0]}]",
                f"I also write the backend behind them. [c:{ids[1]}]",
                "Your team works on problems I care about.",
                "I would like to talk about the role.",
            ]
        )
    )


def three_lines(call: TurnCall) -> RawTurn:
    ids = returned_ids(call)
    return final(f"I build interfaces. [c:{ids[0]}]\nI write backends. [c:{ids[1]}]\nLet us talk.")


def letters_corpus(tmp: Path) -> Path:
    """The retrieval fixture corpus plus a note that carries an instruction (the retrieval channel)."""
    root = tmp / "corpus"
    shutil.copytree(FIXTURES, root, ignore=shutil.ignore_patterns("questions.yml"))
    shutil.copy(LETTER_FIXTURES / "injected-note.md", root / "notes" / "injected-note.md")
    cfg = tmp / "sources.yml"
    cfg.write_text(f"roots:\n  fx: {{path: {root}, include: ['*.md', 'notes/*.md']}}\n")
    return cfg


async def reset(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE llm_calls, letter_runs, rag_chunks, rag_documents, rag_embeddings, vacancy_events,"
                " vacancies, boards RESTART IDENTITY CASCADE"
            )
        )


async def index_corpus(db: AsyncEngine, cfg_path: Path) -> None:
    cfg = load_config(cfg_path)
    await run_index(db, make_sessionmaker(db), collect(cfg), cfg, embedder(db))


async def add_vacancy(db: AsyncEngine, raw_text: str, *, title: str = "Fullstack Engineer") -> int:
    now = datetime.now(UTC)
    async with db.begin() as conn:
        board = await conn.scalar(
            text(
                "INSERT INTO boards (source, org) VALUES ('greenhouse', 'acme')"
                " ON CONFLICT (source, org) DO UPDATE SET org = excluded.org RETURNING id"
            )
        )
        vacancy: int = await conn.scalar(
            text(
                "INSERT INTO vacancies (board_id, source_job_id, url, title, company, location_raw, raw_text,"
                " raw_payload, content_hash, dedup_key, first_seen_at, last_seen_at) VALUES (:b, :j, 'https://x',"
                " :t, 'Acme', 'Remote', :r, '{}'::jsonb, 'h', :d, :now, :now) RETURNING id"
            ),
            {
                "b": board,
                "j": f"job-{now.timestamp()}",
                "d": f"dedup-{now.timestamp()}",
                "t": title,
                "r": raw_text,
                "now": now,
            },
        )
    return vacancy


async def no_sleep(seconds: float) -> None:
    await asyncio.sleep(0)


def agent(
    db: AsyncEngine,
    provider: AgentProvider,
    *,
    cap_usd: float = 10.0,
    method: str = "hybrid+rerank",
    sleep: Callable[[float], Any] = no_sleep,
    rules: str = "",
) -> LetterAgent:
    sm = make_sessionmaker(db)
    return LetterAgent(
        sm,
        LLM(provider, Ledger(sm)),
        model="gpt-6-luna",
        embed_model=MODEL,
        strategy="structure",
        method=method,
        rerank_model="gpt-6-luna",
        cap_usd=cap_usd,
        rules=rules,
        timeout_seconds=30,
        sleep=sleep,
    )
