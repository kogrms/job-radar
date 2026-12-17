"""Fakes for retrieval tests: a keyword embedder (cosine over a small vocabulary, so vector search behaves
like meaning, deterministically), a scripted reranker and a scripted judge."""

import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine

from job_radar.db import make_sessionmaker
from job_radar.llm.ledger import Ledger
from job_radar.llm.provider import Embeddings
from job_radar.rag.embed import Embedder
from job_radar.rag.index import run_index
from job_radar.rag.sources import collect, load_config
from job_radar.rag.text import mask, normalize

FIXTURES = Path(__file__).parent / "fixtures" / "rag"
MODEL = "text-embedding-3-small"
VOCAB = (
    "react dashboard tailwind python sdk report caching image pipeline backend frontend docker go chat "
    "salary зарплатные support agents recruiter"
).split()


@dataclass
class KeywordEmbedProvider:
    calls: int = 0

    async def embed(self, *, model: str, texts: list[str]) -> Embeddings:
        self.calls += 1
        vectors = []
        for t in texts:
            words = re.findall(r"\w+", t.lower())
            vectors.append([float(words.count(w)) for w in VOCAB] + [0.01])
        return Embeddings(vectors, input_tokens=1000 * len(texts), response_model=model, request_id="req")

    async def complete(self, **kwargs: Any) -> Any:
        raise AssertionError("not used")

    async def close(self) -> None:
        pass


@dataclass
class FakeReranker:
    """Scores 3 for passages holding `favour`, else 0; records what it saw. Costs `cost_per_call`."""

    favour: str = ""
    model: str = "gpt-6-luna"
    max_output_tokens: int = 2000
    cost_per_call: float = 0.001
    cost_usd: float = 0.0
    calls: int = 0
    seen: list[list[str]] = field(default_factory=list)

    reverse_after: int | None = None  # from this call on, score the passages in reverse fused order

    async def scores(self, question: str, passages: list[str]) -> list[int]:
        self.calls += 1
        self.cost_usd += self.cost_per_call
        self.seen.append(list(passages))
        if self.reverse_after is not None and self.calls > self.reverse_after:
            return list(range(len(passages)))  # the last passage gets the highest score
        return [3 if self.favour and self.favour.lower() in p.lower() else 0 for p in passages]


@dataclass
class FakeJudge:
    """Says a passage states fact 1 when it holds `marks`, for any question; records every call. Each call
    costs `cost_per_call` and is budgeted at `estimate` an attempt."""

    marks: str = ""
    model: str = "fake-judge"
    prompt_version: str = "p1"
    max_output_tokens: int = 2000
    cost_per_call: float = 0.001
    estimate: float = 0.001
    cost_usd: float = 0.0
    calls: int = 0
    seen: list[tuple[str, list[str]]] = field(default_factory=list)

    def call_usd(self, question: str, facts: list[list[str]], passages: list[str]) -> float:
        return self.estimate

    async def judge(self, question: str, facts: list[list[str]], passages: list[str]) -> list[frozenset[int]]:
        self.calls += 1
        self.cost_usd += self.cost_per_call
        self.seen.append((question, list(passages)))
        marked = frozenset({1})
        return [marked if self.marks and self.marks.lower() in p.lower() else frozenset() for p in passages]


def copy_corpus(tmp: Path) -> Path:
    root = tmp / "corpus"
    shutil.copytree(FIXTURES, root, ignore=shutil.ignore_patterns("questions.yml"))
    cfg = tmp / "sources.yml"
    cfg.write_text(f"roots:\n  fx: {{path: {root}, include: ['*.md', 'notes/*.md']}}\n")
    return cfg


def fixture_docs(cfg_path: Path) -> dict[str, str]:
    cfg = load_config(cfg_path)
    return {f.key: mask(normalize(f.text), cfg.owner_handles).text for f in collect(cfg).files}


def embedder(db: AsyncEngine, purpose: str = "rag:embed") -> Embedder:
    return Embedder(
        KeywordEmbedProvider(), Ledger(make_sessionmaker(db)), model=MODEL, cap_usd=10.0, purpose=purpose
    )


async def index_fixture(db: AsyncEngine, cfg_path: Path) -> None:
    sm = make_sessionmaker(db)
    cfg = load_config(cfg_path)
    await run_index(db, sm, collect(cfg), cfg, embedder(db))
