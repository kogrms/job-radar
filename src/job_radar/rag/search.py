"""Search over the index (docs/specs/week-4.md, PR 19b): four methods over one chunking strategy.

- `vector`: cosine distance to the query's embedding;
- `fts`: the query's content words OR-ed into a `simple` tsquery, ranked by `ts_rank_cd` (OR, because an AND
  of every word of a natural question matches almost nothing; `simple`, because the corpus mixes Russian
  and English and one stemmer would break the other language);
- `hybrid`: reciprocal rank fusion over the top `CANDIDATES` of both;
- `hybrid+rerank`: an LLM scores the top `RERANK_TOP` of `hybrid` 0-3; it only reorders them.

A strategy whose chunks lack a vector for the current model (an index run stopped mid-way) is refused, so a
search never silently misses chunks.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from job_radar.models import RAG_STRATEGIES, Vector

METHODS = ("vector", "fts", "hybrid", "hybrid+rerank")
RRF_K0 = 60
CANDIDATES = 50
RERANK_TOP = 20
# Function words of English and Russian that a natural question carries and a chunk would match by accident.
STOP_WORDS = frozenset(
    """
    the and for are was were with what which who whom whose how why when where that this these those from have
    has had you your yours did does doing done can could would should will about into over than then them they
    their there here been being any all some our ours not but its also just very much many more most tell
    describe give
    что как где когда почему зачем какой какая какое какие каких это этот эта эти тот там тут для при или
    если уже еще ещё был была было были есть нет так все всё ваш ваша ваше ваши твой твоя твоё твои мой моя
    моё мои его её них чем кто кого кому сколько который которая которые
    """.split()
)

_to_text = Vector().bind_processor(None)


class IndexIncomplete(RuntimeError):
    """Some chunks of the strategy have no vector for the current model: run `job-radar rag index`."""


@dataclass(frozen=True)
class Hit:
    chunk_id: int
    distance: float


@dataclass(frozen=True)
class Found:
    chunk_id: int
    path: str
    heading_path: str
    text: str
    embed_text: str
    char_start: int
    char_end: int


class Embeds(Protocol):
    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class Scores(Protocol):
    async def scores(self, question: str, passages: list[str]) -> list[int]:
        """One score 0-3 per passage, in passage order."""
        ...


def fts_query(question: str) -> str | None:
    """The question's content words OR-ed for `to_tsquery('simple', ...)`; None when nothing is left."""
    words: list[str] = []
    for word in re.findall(r"\w+", question.lower()):
        if len(word) >= 3 and word not in STOP_WORDS and word not in words:
            words.append(word)
    return " | ".join(words) or None


def rrf(lists: Sequence[Sequence[int]], k0: int = RRF_K0) -> list[int]:
    """Reciprocal rank fusion: sum of 1 / (k0 + rank), rank from 1. Ties go to the better best rank, then the
    lower id, so the order is deterministic."""
    score: dict[int, float] = {}
    best: dict[int, int] = {}
    for ranked in lists:
        for rank, chunk_id in enumerate(ranked, 1):
            score[chunk_id] = score.get(chunk_id, 0.0) + 1.0 / (k0 + rank)
            best[chunk_id] = min(best.get(chunk_id, rank), rank)
    return sorted(score, key=lambda c: (-score[c], best[c], c))


_PATHS = "(CAST(:prefixes AS text[]) IS NULL OR d.path ^@ ANY(CAST(:prefixes AS text[])))"


def _list(paths: Sequence[str] | None) -> list[str] | None:
    return list(paths) if paths else None


async def missing_vectors(session: AsyncSession, *, model: str, strategy: str) -> int:
    return int(
        await session.scalar(
            text(
                "SELECT count(*) FROM rag_chunks c LEFT JOIN rag_embeddings e"
                " ON e.embed_sha = c.embed_sha AND e.model = :model"
                " WHERE c.strategy = :strategy AND e.embed_sha IS NULL"
            ),
            {"model": model, "strategy": strategy},
        )
        or 0
    )


async def vector_search(
    session: AsyncSession,
    *,
    model: str,
    strategy: str,
    vector: list[float],
    k: int,
    paths: Sequence[str] | None = None,
) -> list[Hit]:
    """Nearest chunks by cosine distance. The join keeps only the current model's vectors, so a table that
    also holds another model's vectors (another dimension) never meets the distance operator."""
    rows = await session.execute(
        text(
            "SELECT c.id, e.embedding <=> CAST(CAST(:q AS text) AS vector) AS dist"
            " FROM rag_chunks c JOIN rag_embeddings e ON e.embed_sha = c.embed_sha AND e.model = :model"
            f" JOIN rag_documents d ON d.id = c.document_id WHERE c.strategy = :strategy AND {_PATHS}"
            " ORDER BY dist, c.id LIMIT :k"
        ),
        {"q": _to_text(vector), "model": model, "strategy": strategy, "k": k, "prefixes": _list(paths)},
    )
    return [Hit(int(r.id), float(r.dist)) for r in rows]


async def fts_search(
    session: AsyncSession, *, strategy: str, question: str, k: int, paths: Sequence[str] | None = None
) -> list[int]:
    query = fts_query(question)
    if query is None:
        return []
    rows = await session.execute(
        text(
            "SELECT c.id FROM rag_chunks c JOIN rag_documents d ON d.id = c.document_id,"
            " to_tsquery('simple', :q) AS q"
            f" WHERE c.strategy = :strategy AND c.tsv @@ q AND {_PATHS}"
            " ORDER BY ts_rank_cd(c.tsv, q) DESC, c.id LIMIT :k"
        ),
        {"q": query, "strategy": strategy, "k": k, "prefixes": _list(paths)},
    )
    return [int(r.id) for r in rows]


async def fetch(session: AsyncSession, ids: Sequence[int]) -> dict[int, Found]:
    if not ids:
        return {}
    rows = await session.execute(
        text(
            "SELECT c.id, d.path, c.heading_path, c.text, c.embed_text, c.char_start, c.char_end"
            " FROM rag_chunks c JOIN rag_documents d ON d.id = c.document_id WHERE c.id = ANY(:ids)"
        ),
        {"ids": list(ids)},
    )
    return {
        int(r.id): Found(int(r.id), r.path, r.heading_path, r.text, r.embed_text, r.char_start, r.char_end)
        for r in rows
    }


@dataclass
class Retriever:
    """One search configuration: the embedding model, the strategy, the method, and the reranker if any."""

    sessionmaker: async_sessionmaker[AsyncSession]
    embedder: Embeds
    model: str
    strategy: str
    method: str
    reranker: Scores | None = None

    def __post_init__(self) -> None:
        if self.strategy not in RAG_STRATEGIES:
            raise ValueError(f"unknown strategy {self.strategy!r}")
        if self.method not in METHODS:
            raise ValueError(f"unknown method {self.method!r}")
        if self.method == "hybrid+rerank" and self.reranker is None:
            raise ValueError("hybrid+rerank needs a reranker")

    async def check_complete(self) -> None:
        """Refuse a strategy with chunks that have no vector for the current model. `fts` needs none."""
        if self.method == "fts":
            return
        async with self.sessionmaker() as session:
            missing = await missing_vectors(session, model=self.model, strategy=self.strategy)
        if missing:
            raise IndexIncomplete(
                f"{missing} {self.strategy} chunks have no {self.model} vector: run `job-radar rag index`"
            )

    async def search(
        self,
        question: str,
        k: int,
        *,
        paths: Sequence[str] | None = None,
        vector: list[float] | None = None,
    ) -> list[Found]:
        """The top k chunks. `vector` is the question's embedding when the caller already has it (the eval
        embeds all questions in one call)."""
        await self.check_complete()
        if self.method != "fts" and vector is None:
            vector = (await self.embedder.embed([question]))[0]
        async with self.sessionmaker() as session:
            if self.method == "fts":
                ids = await fts_search(session, strategy=self.strategy, question=question, k=k, paths=paths)
            else:
                assert vector is not None
                hits = await vector_search(
                    session,
                    model=self.model,
                    strategy=self.strategy,
                    vector=vector,
                    k=k if self.method == "vector" else CANDIDATES,
                    paths=paths,
                )
                ids = [h.chunk_id for h in hits]
                if self.method != "vector":
                    lexical = await fts_search(
                        session, strategy=self.strategy, question=question, k=CANDIDATES, paths=paths
                    )
                    ids = rrf([ids, lexical])[: RERANK_TOP if self.method == "hybrid+rerank" else k]
            found = await fetch(session, ids)
        ordered = [found[i] for i in ids if i in found]
        if self.method == "hybrid+rerank" and ordered:
            assert self.reranker is not None
            scores = await self.reranker.scores(question, [f.embed_text for f in ordered])
            # Sort by score only: the sort is stable, so ties keep the fused order.
            ordered = [f for _, f in sorted(zip(scores, ordered, strict=True), key=lambda p: -p[0])]
        return ordered[:k]
