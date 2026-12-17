"""Build and refresh the index (docs/specs/week-4.md, PR 19a).

One run: collect the files, normalize and mask them, redo every document whose masked text or
`INDEX_VERSION` changed (embeddings first, then chunks and the document row in one transaction), embed any
chunk that lacks a vector for the current model, and remove documents whose files are gone unless the
deletion guard refuses. A second run over unchanged files writes nothing and embeds nothing.
"""

import hashlib
from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy import bindparam, delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from job_radar.llm.ledger import DailyCapReached, LedgerError
from job_radar.llm.provider import LLMPermanentError, LLMTransientError
from job_radar.models import RagChunk, RagDocument, RagEmbedding
from job_radar.rag.chunkers import CHUNKER_VERSION, STRATEGIES, Chunk
from job_radar.rag.embed import Embedder
from job_radar.rag.sources import Collected, SourcesConfig
from job_radar.rag.text import MASKER_VERSION, mask, normalize, residual_counts

INDEX_VERSION = f"{CHUNKER_VERSION}.{MASKER_VERSION}"
INDEX_LOCK_KEY = 0x6A72_7261  # pg_try_advisory_lock key of `rag index`; any constant unique to this app
REMOVAL_SHARE_LIMIT = 0.30


class IndexLocked(RuntimeError):
    """Another `rag index` holds the lock."""


@dataclass(frozen=True)
class Prepared:
    key: str
    masked: str
    sha256: str
    chunks: dict[str, list[Chunk]]


@dataclass
class IndexReport:
    added: int = 0
    changed: int = 0
    removed: int = 0
    unchanged: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    masked: Counter[str] = field(default_factory=Counter)
    residual: Counter[str] = field(default_factory=Counter)
    chunks: dict[str, int] = field(default_factory=dict)
    mean_chunk_chars: dict[str, float] = field(default_factory=dict)
    embeddings_made: int = 0
    cost_usd: float = 0.0
    kept_skipped: int = 0  # indexed earlier, skipped now (empty, too large...): kept as they were
    deletion_refused: str | None = None
    stopped: str | None = None  # why the run stopped early (cap, provider error); the next run resumes
    dry_run: bool = False


def prepare(key: str, raw: str, cfg: SourcesConfig) -> tuple[Prepared, Counter[str], Counter[str]]:
    masked = mask(normalize(raw), cfg.owner_handles)
    chunks = {name: fn(masked.text, key) for name, fn in STRATEGIES.items()}
    sha = hashlib.sha256(masked.text.encode()).hexdigest()
    return (
        Prepared(key, masked.text, sha, chunks),
        masked.counts,
        residual_counts(masked.text, cfg.owner_handles),
    )


def embed_sha(chunk: Chunk) -> str:
    return hashlib.sha256(chunk.embed_text.encode()).hexdigest()


async def _missing(session: AsyncSession, model: str, shas: list[str]) -> set[str]:
    if not shas:
        return set()
    have = await session.scalars(
        select(RagEmbedding.embed_sha).where(RagEmbedding.model == model, RagEmbedding.embed_sha.in_(shas))
    )
    return set(shas) - set(have)


async def _embed_and_store(
    sessionmaker: async_sessionmaker[AsyncSession], embedder: Embedder, pairs: dict[str, str]
) -> None:
    """Embed `embed_sha -> embed_text` pairs and store each batch as it comes, so a stop keeps the work."""
    items = sorted(pairs.items())
    step = 96
    for i in range(0, len(items), step):
        batch = items[i : i + step]
        vectors = await embedder.embed([t for _, t in batch])
        async with sessionmaker() as session, session.begin():
            await session.execute(
                insert(RagEmbedding)
                .values(
                    [
                        {"model": embedder.model, "embed_sha": sha, "embedding": vec}
                        for (sha, _), vec in zip(batch, vectors, strict=True)
                    ]
                )
                .on_conflict_do_nothing()
            )


async def _write_document(session: AsyncSession, doc: Prepared) -> None:
    doc_id = await session.scalar(
        insert(RagDocument)
        .values(path=doc.key, sha256=doc.sha256, index_version=INDEX_VERSION)
        .on_conflict_do_update(
            index_elements=["path"],
            set_={"sha256": doc.sha256, "index_version": INDEX_VERSION, "indexed_at": func.now()},
        )
        .returning(RagDocument.id)
    )
    await session.execute(delete(RagChunk).where(RagChunk.document_id == doc_id))
    rows = [
        {
            "document_id": doc_id,
            "strategy": strategy,
            "ord": c.ord,
            "heading_path": c.heading_path,
            "text": c.text,
            "char_start": c.start,
            "char_end": c.end,
            "embed_text": c.embed_text,
            "embed_sha": embed_sha(c),
        }
        for strategy, chunks in doc.chunks.items()
        for c in chunks
    ]
    for i in range(0, len(rows), 2000):  # asyncpg's bind-parameter limit
        await session.execute(insert(RagChunk).values(rows[i : i + 2000]))


async def run_index(
    engine: AsyncEngine,
    sessionmaker: async_sessionmaker[AsyncSession],
    collected: Collected,
    cfg: SourcesConfig,
    embedder: Embedder | None,
    *,
    dry_run: bool = False,
    force: bool = False,
) -> IndexReport:
    report = IndexReport(skipped=collected.skipped.copy(), dry_run=dry_run)
    prepared = []
    for f in collected.files:
        doc, masked, residual = prepare(f.key, f.text, cfg)
        prepared.append(doc)
        report.masked += masked
        report.residual += residual

    if dry_run:
        _, gone = await _plan(sessionmaker, prepared, collected, report, force)
        report.removed = 0 if report.deletion_refused else len(gone)
        for name in STRATEGIES:
            lengths = [len(c.text) for d in prepared for c in d.chunks[name]]
            report.chunks[name] = len(lengths)
            report.mean_chunk_chars[name] = sum(lengths) / len(lengths) if lengths else 0.0
        return report
    assert embedder is not None, "a real run needs an embedder"

    async with engine.connect() as lock:
        if not await lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": INDEX_LOCK_KEY}):
            raise IndexLocked("another `rag index` is running")
        await lock.commit()
        try:
            # The index is read only under the lock: a run that follows another one sees its result.
            todo, gone = await _plan(sessionmaker, prepared, collected, report, force)
            await _apply(sessionmaker, embedder, todo, gone, report)
        finally:
            await lock.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": INDEX_LOCK_KEY})
            await lock.commit()

    async with sessionmaker() as session:
        for name in STRATEGIES:
            n, mean = (
                await session.execute(
                    select(func.count(), func.coalesce(func.avg(func.length(RagChunk.text)), 0)).where(
                        RagChunk.strategy == name
                    )
                )
            ).one()
            report.chunks[name] = int(n)
            report.mean_chunk_chars[name] = float(mean)
    report.embeddings_made = embedder.made
    report.cost_usd = embedder.cost_usd
    return report


async def _plan(
    sessionmaker: async_sessionmaker[AsyncSession],
    prepared: list[Prepared],
    collected: Collected,
    report: IndexReport,
    force: bool,
) -> tuple[list[Prepared], list[str]]:
    """Which documents to redo and which to remove, from the index as it is now. A file that matched but was
    skipped (empty, too large, not UTF-8) keeps its document: it is not gone."""
    async with sessionmaker() as session:
        rows = await session.execute(select(RagDocument.path, RagDocument.sha256, RagDocument.index_version))
        existing = {row.path: (row.sha256, row.index_version) for row in rows}
    todo = []
    for doc in prepared:
        before = existing.get(doc.key)
        if before is None:
            report.added += 1
            todo.append(doc)
        elif before != (doc.sha256, INDEX_VERSION):
            report.changed += 1
            todo.append(doc)
        else:
            report.unchanged += 1
    report.kept_skipped = len(set(existing) & collected.skipped_keys)
    gone = sorted(set(existing) - {d.key for d in prepared} - collected.skipped_keys)
    reasons = []
    if collected.missing_roots:
        reasons.append(f"missing roots: {', '.join(collected.missing_roots)}")
    if collected.empty_globs:
        reasons.append(f"globs with no match: {len(collected.empty_globs)}")
    if existing and len(gone) / len(existing) > REMOVAL_SHARE_LIMIT:
        reasons.append(f"{len(gone)} of {len(existing)} documents would go")
    if gone and reasons and not force:
        report.deletion_refused = "; ".join(reasons) + " (use --force to delete)"
    return todo, gone


async def _apply(
    sessionmaker: async_sessionmaker[AsyncSession],
    embedder: Embedder,
    todo: list[Prepared],
    gone: list[str],
    report: IndexReport,
) -> None:
    try:
        for doc in todo:
            pairs = {embed_sha(c): c.embed_text for chunks in doc.chunks.values() for c in chunks}
            async with sessionmaker() as session:
                missing = await _missing(session, embedder.model, list(pairs))
            await _embed_and_store(sessionmaker, embedder, {s: pairs[s] for s in missing})
            async with sessionmaker() as session, session.begin():
                await _write_document(session, doc)
        # A model switch, or an earlier run stopped mid-way: every chunk gets a vector for the current model.
        async with sessionmaker() as session:
            rows = await session.execute(
                text(
                    "SELECT DISTINCT c.embed_sha, c.embed_text FROM rag_chunks c LEFT JOIN rag_embeddings e"
                    " ON e.embed_sha = c.embed_sha AND e.model = :m WHERE e.embed_sha IS NULL"
                ),
                {"m": embedder.model},
            )
            unfilled = {r.embed_sha: r.embed_text for r in rows}
        await _embed_and_store(sessionmaker, embedder, unfilled)
    except (DailyCapReached, LLMTransientError, LLMPermanentError, LedgerError) as exc:
        report.stopped = f"{type(exc).__name__}: {exc}"
        return  # no deletions after a stop: the next run decides with a full picture
    if gone and not report.deletion_refused:
        async with sessionmaker() as session, session.begin():
            await session.execute(
                delete(RagDocument).where(RagDocument.path.in_(bindparam("paths", expanding=True))),
                {"paths": gone},
            )
        report.removed = len(gone)


def index_lines(r: IndexReport) -> list[str]:
    """The CLI's report: counts only, never file contents or masked matches."""
    head = "dry run, nothing written" if r.dry_run else "index"
    lines = [
        f"{head}: files added {r.added}, changed {r.changed}, removed {r.removed}, unchanged {r.unchanged}",
        "skipped: "
        + (", ".join(f"{k} {v}" for k, v in sorted(r.skipped.items())) or "none")
        + (f" (kept from earlier runs: {r.kept_skipped})" if r.kept_skipped else ""),
        "masked: " + (", ".join(f"{k} {v}" for k, v in sorted(r.masked.items())) or "none"),
        "residual scan (counts): " + ", ".join(f"{k} {r.residual.get(k, 0)}" for k in RESIDUAL_KINDS),
    ]
    for name in STRATEGIES:
        lines.append(
            f"chunks {name}: {r.chunks.get(name, 0)}, mean {r.mean_chunk_chars.get(name, 0.0):.0f} characters"
        )
    if not r.dry_run:
        lines.append(f"embeddings made: {r.embeddings_made}, cost ${r.cost_usd:.4f}")
    if r.deletion_refused:
        lines.append(f"deletion refused: {r.deletion_refused}")
    if r.stopped:
        lines.append(f"stopped early, run again to resume: {r.stopped}")
    return lines


RESIDUAL_KINDS = ("at_sign", "digit_runs", "profile_links")
