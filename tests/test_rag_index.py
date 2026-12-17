"""The index against real Postgres with a fake embedder (docs/specs/week-4.md, PR 19a): idempotent re-index,
partial failure, the cap, the lock, the deletion guard, model switches and the vector query."""

import asyncio
import hashlib
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from job_radar.db import make_engine, make_sessionmaker
from job_radar.llm import pricing
from job_radar.llm.ledger import CallTags, DailyCapReached, Ledger
from job_radar.llm.provider import Embeddings, LLMTimeoutError, LLMTransientError
from job_radar.models import RagEmbedding
from job_radar.rag import index as rag_index
from job_radar.rag.embed import Embedder
from job_radar.rag.index import IndexLocked, IndexReport, run_index
from job_radar.rag.search import vector_search
from job_radar.rag.sources import collect, load_config

FIXTURES = Path(__file__).parent / "fixtures" / "rag"
MODEL = "text-embedding-3-small"


@dataclass
class FakeEmbedProvider:
    """Deterministic vectors from the text's hash; can fail on a given call."""

    dim: int = 8
    fail_on_call: int | None = None
    fail_with: Exception = field(default_factory=lambda: LLMTransientError("429: slow down"))
    calls: int = 0
    texts: list[str] = field(default_factory=list)

    async def embed(self, *, model: str, texts: list[str]) -> Embeddings:
        self.calls += 1
        if self.fail_on_call == self.calls:
            raise self.fail_with
        self.texts += texts
        vectors = [[b / 255 for b in hashlib.sha256(t.encode()).digest()[: self.dim]] for t in texts]
        return Embeddings(vectors, input_tokens=1000 * len(texts), response_model=model, request_id="req")

    async def complete(self, **kwargs: Any) -> Any:
        raise AssertionError("not used")

    async def close(self) -> None:
        pass


def engine_for(url: str) -> AsyncEngine:
    return create_async_engine(url, poolclass=NullPool)


async def reset(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        await conn.execute(
            text("TRUNCATE rag_chunks, rag_documents, rag_embeddings, llm_calls RESTART IDENTITY")
        )


def check(url: str, scenario: Callable[[AsyncEngine], Awaitable[None]]) -> None:
    async def run() -> None:
        db = engine_for(url)
        try:
            await reset(db)
            await scenario(db)
        finally:
            await db.dispose()

    asyncio.run(run())


@pytest.fixture
def corpus(tmp_path: Path) -> Path:
    root = tmp_path / "corpus"
    shutil.copytree(FIXTURES, root)
    return root


def sources_file(tmp: Path, root: Path, globs: str = "['*.md', 'notes/*.md']", extra: str = "") -> Path:
    path = tmp / "sources.yml"
    path.write_text(f"roots:\n  fx: {{path: {root}, include: {globs}}}\n{extra}")
    return path


async def index(
    db: AsyncEngine,
    cfg_path: Path,
    provider: FakeEmbedProvider,
    *,
    model: str = MODEL,
    cap: float = 10.0,
    dry_run: bool = False,
    force: bool = False,
) -> IndexReport:
    sm = make_sessionmaker(db)
    cfg = load_config(cfg_path)
    embedder = Embedder(provider, Ledger(sm), model=model, cap_usd=cap)
    return await run_index(db, sm, collect(cfg), cfg, embedder, dry_run=dry_run, force=force)


async def scalar(db: AsyncEngine, sql: str, **params: Any) -> Any:
    async with db.connect() as conn:
        return await conn.scalar(text(sql), params)


async def chunk_ids(db: AsyncEngine, path: str) -> list[int]:
    async with db.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT c.id FROM rag_chunks c JOIN rag_documents d ON d.id = c.document_id WHERE d.path = :p"
            ),
            {"p": path},
        )
        return sorted(r.id for r in rows)


def test_a_second_run_changes_nothing_and_embeds_nothing(db_url: str, tmp_path: Path, corpus: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        cfg = sources_file(tmp_path, corpus)
        first = await index(db, cfg, FakeEmbedProvider())
        assert (first.added, first.changed, first.unchanged) == (2, 0, 0)
        assert first.chunks["fixed"] > 0 and first.chunks["structure"] > first.chunks["fixed"]
        assert first.embeddings_made > 0 and first.cost_usd > 0
        again = FakeEmbedProvider()
        second = await index(db, cfg, again)
        assert (second.added, second.changed, second.unchanged, second.removed) == (0, 0, 2, 0)
        assert again.calls == 0 and second.embeddings_made == 0

    check(db_url, scenario)


def test_editing_one_file_redoes_only_that_file(db_url: str, tmp_path: Path, corpus: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        cfg = sources_file(tmp_path, corpus)
        await index(db, cfg, FakeEmbedProvider())
        notes_before = await chunk_ids(db, "fx/notes/call-2026-10-01.md")
        profile_before = await chunk_ids(db, "fx/profile.md")
        path = corpus / "profile.md"
        path.write_text(path.read_text() + "\nA new closing line.\n")
        provider = FakeEmbedProvider()
        report = await index(db, cfg, provider)
        assert (report.changed, report.unchanged) == (1, 1)
        assert await chunk_ids(db, "fx/notes/call-2026-10-01.md") == notes_before
        profile_after = await chunk_ids(db, "fx/profile.md")
        assert not set(profile_after) & set(profile_before)  # ids never reused
        assert min(profile_after) > max(profile_before + notes_before)
        assert all("closing line" in t for t in provider.texts)  # only the new chunks were embedded

    check(db_url, scenario)


def test_a_new_index_version_redoes_every_file_and_reuses_embeddings(
    db_url: str, tmp_path: Path, corpus: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(db: AsyncEngine) -> None:
        cfg = sources_file(tmp_path, corpus)
        await index(db, cfg, FakeEmbedProvider())
        monkeypatch.setattr(rag_index, "INDEX_VERSION", "test-next-version")
        provider = FakeEmbedProvider()
        report = await index(db, cfg, provider)
        assert (report.changed, report.unchanged) == (2, 0)
        assert provider.calls == 0  # same embed texts: the cache answers
        assert await scalar(db, "SELECT count(DISTINCT index_version) FROM rag_documents") == 1

    check(db_url, scenario)


def test_switching_the_model_embeds_every_chunk_again_and_leaves_documents(
    db_url: str, tmp_path: Path, corpus: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(pricing.PRICES, "fake-embed-b", pricing.Price(input=0.01, cached_input=0.01))

    async def scenario(db: AsyncEngine) -> None:
        cfg = sources_file(tmp_path, corpus)
        await index(db, cfg, FakeEmbedProvider())
        docs_before = await scalar(
            db, "SELECT string_agg(sha256 || indexed_at::text, ',') FROM rag_documents"
        )
        provider = FakeEmbedProvider(dim=4)
        report = await index(db, cfg, provider, model="fake-embed-b")
        assert report.unchanged == 2 and report.changed == 0
        distinct = await scalar(db, "SELECT count(DISTINCT embed_sha) FROM rag_chunks")
        assert len(set(provider.texts)) == distinct
        assert await scalar(db, "SELECT string_agg(sha256 || indexed_at::text, ',') FROM rag_documents") == (
            docs_before
        )

    check(db_url, scenario)


def test_a_failure_half_way_keeps_documents_whole_and_the_next_run_completes(
    db_url: str, tmp_path: Path, corpus: Path
) -> None:
    async def scenario(db: AsyncEngine) -> None:
        cfg = sources_file(tmp_path, corpus)
        failing = FakeEmbedProvider(fail_on_call=2)
        report = await index(db, cfg, failing)
        assert report.stopped and "LLMTransientError" in report.stopped
        assert await scalar(db, "SELECT count(*) FROM rag_documents") == 1  # the first file only
        orphans = await scalar(
            db,
            "SELECT count(*) FROM rag_chunks c LEFT JOIN rag_embeddings e ON e.embed_sha = c.embed_sha"
            " WHERE e.embed_sha IS NULL",
        )
        assert orphans == 0
        assert await scalar(db, "SELECT count(*) FROM llm_calls WHERE outcome = 'transient_error'") == 1
        report = await index(db, cfg, FakeEmbedProvider())
        assert (report.added, report.unchanged, report.stopped) == (1, 1, None)

    check(db_url, scenario)


def test_the_cap_stops_the_run_before_any_call(db_url: str, tmp_path: Path, corpus: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        provider = FakeEmbedProvider()
        report = await index(db, sources_file(tmp_path, corpus), provider, cap=0.0)
        assert report.stopped and "daily cap" in report.stopped
        assert provider.calls == 0
        assert await scalar(db, "SELECT count(*) FROM llm_calls") == 0
        assert await scalar(db, "SELECT count(*) FROM rag_documents") == 0

    check(db_url, scenario)


def test_the_ledger_records_each_batch(db_url: str, tmp_path: Path, corpus: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        report = await index(db, sources_file(tmp_path, corpus), FakeEmbedProvider())
        rows = await scalar(
            db,
            "SELECT string_agg(DISTINCT purpose || ':' || outcome, ',') FROM llm_calls",
        )
        assert rows == "rag:embed:ok"
        total = float(await scalar(db, "SELECT sum(cost_usd) FROM llm_calls"))
        assert total == pytest.approx(report.cost_usd)
        assert total == pytest.approx(report.embeddings_made * 1000 * 0.02 / 1e6)  # $0.02 per M tokens

    check(db_url, scenario)


def test_two_on_demand_calls_at_the_cap_edge_cannot_both_pass(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        ledger = Ledger(make_sessionmaker(db))

        async def call() -> str:
            try:
                await ledger.start_on_demand(
                    CallTags("rag:embed"),
                    attempt=1,
                    model=MODEL,
                    prompt_version=None,
                    estimate_usd=0.6,
                    cap_usd=1.0,
                )
                return "ok"
            except DailyCapReached:
                return "refused"

        assert sorted(await asyncio.gather(call(), call())) == ["ok", "refused"]
        # The started row's estimate counts once: a third small call fits exactly.
        await ledger.start_on_demand(
            CallTags("rag:embed"), attempt=1, model=MODEL, prompt_version=None, estimate_usd=0.4, cap_usd=1.0
        )

    check(db_url, scenario)


def test_a_second_concurrent_run_exits_on_the_lock(db_url: str, tmp_path: Path, corpus: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        async with db.connect() as holder:
            await holder.execute(text("SELECT pg_advisory_lock(:k)"), {"k": rag_index.INDEX_LOCK_KEY})
            await holder.commit()
            with pytest.raises(IndexLocked):
                await index(db, sources_file(tmp_path, corpus), FakeEmbedProvider())
            await holder.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": rag_index.INDEX_LOCK_KEY})
            await holder.commit()
        report = await index(db, sources_file(tmp_path, corpus), FakeEmbedProvider())
        assert report.added == 2

    check(db_url, scenario)


def test_masked_values_never_reach_the_store(db_url: str, tmp_path: Path, corpus: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        provider = FakeEmbedProvider()
        report = await index(db, sources_file(tmp_path, corpus), provider)
        assert report.masked == {"email": 1, "phone": 1, "handle": 1, "url": 2}
        stored = await scalar(db, "SELECT string_agg(text || embed_text, ' ') FROM rag_chunks")
        for secret in ("jane.example@", "123 4567", "@jane_example_hr", "linkedin.com/in", "t.me/"):
            assert secret not in stored
            assert not any(secret in t for t in provider.texts)
        assert "€4 000" in stored and "3.52.0" in stored and "3.2\u00d7" in stored and "10:43" in stored

    check(db_url, scenario)


def test_a_dry_run_writes_nothing_and_calls_nothing(db_url: str, tmp_path: Path, corpus: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        sm = make_sessionmaker(db)
        cfg = load_config(sources_file(tmp_path, corpus))
        report = await run_index(db, sm, collect(cfg), cfg, None, dry_run=True)
        assert report.added == 2 and report.chunks["fixed"] > 0
        assert report.residual["at_sign"] == 0  # the decorator sits in a code block
        assert await scalar(db, "SELECT count(*) FROM rag_documents") == 0

    check(db_url, scenario)


async def two_files_indexed(db: AsyncEngine, tmp_path: Path, corpus: Path) -> Path:
    cfg = sources_file(tmp_path, corpus)
    await index(db, cfg, FakeEmbedProvider())
    return cfg


def test_a_missing_root_refuses_to_delete(db_url: str, tmp_path: Path, corpus: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await two_files_indexed(db, tmp_path, corpus)
        cfg = sources_file(tmp_path, tmp_path / "unmounted")
        report = await index(db, cfg, FakeEmbedProvider())
        assert report.deletion_refused and "missing roots" in report.deletion_refused
        assert await scalar(db, "SELECT count(*) FROM rag_documents") == 2

    check(db_url, scenario)


def test_an_empty_glob_refuses_to_delete_and_force_deletes(db_url: str, tmp_path: Path, corpus: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await two_files_indexed(db, tmp_path, corpus)
        cfg = sources_file(tmp_path, corpus, globs="['*.md', 'nothing/*.md']")
        report = await index(db, cfg, FakeEmbedProvider())
        assert report.deletion_refused and "no match" in report.deletion_refused
        assert await scalar(db, "SELECT count(*) FROM rag_documents") == 2
        report = await index(db, cfg, FakeEmbedProvider(), force=True)
        assert report.removed == 1 and await scalar(db, "SELECT count(*) FROM rag_documents") == 1
        assert (
            await scalar(
                db,
                "SELECT count(*) FROM rag_chunks c LEFT JOIN rag_documents d"
                " ON d.id = c.document_id WHERE d.id IS NULL",
            )
            == 0
        )

    check(db_url, scenario)


def test_removing_over_30_percent_refuses_and_under_it_deletes(
    db_url: str, tmp_path: Path, corpus: Path
) -> None:
    async def scenario(db: AsyncEngine) -> None:
        for i in range(8):
            (corpus / f"extra{i}.md").write_text(f"# Extra {i}\n\nline {i}\n")
        cfg = sources_file(tmp_path, corpus)
        await index(db, cfg, FakeEmbedProvider())
        assert await scalar(db, "SELECT count(*) FROM rag_documents") == 10
        for i in range(4):  # 40%
            (corpus / f"extra{i}.md").unlink()
        report = await index(db, cfg, FakeEmbedProvider())
        assert report.deletion_refused and "4 of 10" in report.deletion_refused
        (corpus / "extra0.md").write_text("# Extra 0\n\nline 0\n")
        (corpus / "extra1.md").write_text("# Extra 1\n\nline 1\n")  # now 20%
        report = await index(db, cfg, FakeEmbedProvider())
        assert report.deletion_refused is None and report.removed == 2

    check(db_url, scenario)


def test_the_vector_query_ignores_another_models_dimension(
    db_url: str, tmp_path: Path, corpus: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(pricing.PRICES, "fake-embed-b", pricing.Price(input=0.01, cached_input=0.01))

    async def scenario(db: AsyncEngine) -> None:
        cfg = sources_file(tmp_path, corpus)
        await index(db, cfg, FakeEmbedProvider(dim=8))
        await index(db, cfg, FakeEmbedProvider(dim=4), model="fake-embed-b")
        dims = await scalar(db, "SELECT count(DISTINCT vector_dims(embedding)) FROM rag_embeddings")
        assert dims == 2
        async with make_sessionmaker(db)() as session:
            for model, dim in ((MODEL, 8), ("fake-embed-b", 4)):
                hits = await vector_search(
                    session, model=model, strategy="structure", vector=[0.5] * dim, k=5
                )
                assert len(hits) == 5
                assert [h.distance for h in hits] == sorted(h.distance for h in hits)

    check(db_url, scenario)


def test_an_exact_vector_is_its_own_nearest(db_url: str, tmp_path: Path, corpus: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await index(db, sources_file(tmp_path, corpus), FakeEmbedProvider())
        async with db.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT id, embed_text FROM rag_chunks WHERE strategy = 'fixed' ORDER BY id LIMIT 1")
                )
            ).one()
        vec = (await FakeEmbedProvider().embed(model=MODEL, texts=[row.embed_text])).vectors[0]
        async with make_sessionmaker(db)() as session:
            hits = await vector_search(session, model=MODEL, strategy="fixed", vector=vec, k=1)
        assert hits[0].chunk_id == row.id and hits[0].distance == pytest.approx(0.0, abs=1e-6)

    check(db_url, scenario)


def test_a_stopped_run_deletes_nothing(db_url: str, tmp_path: Path, corpus: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        for i in range(8):
            (corpus / f"extra{i}.md").write_text(f"# Extra {i}\n\nline {i}\n")
        cfg = sources_file(tmp_path, corpus)
        await index(db, cfg, FakeEmbedProvider())
        (corpus / "extra0.md").unlink()  # 10%: the guard would allow it
        (corpus / "extra1.md").write_text("# Extra 1\n\na changed line\n")
        report = await index(db, cfg, FakeEmbedProvider(fail_on_call=1))
        assert report.stopped and report.deletion_refused is None
        assert report.removed == 0 and await scalar(db, "SELECT count(*) FROM rag_documents") == 10

    check(db_url, scenario)


def test_an_edit_that_masks_to_the_same_text_changes_nothing(
    db_url: str, tmp_path: Path, corpus: Path
) -> None:
    async def scenario(db: AsyncEngine) -> None:
        cfg = sources_file(tmp_path, corpus)
        await index(db, cfg, FakeEmbedProvider())
        path = corpus / "notes" / "call-2026-10-01.md"
        path.write_text(path.read_text().replace("+381 64 123 4567", "+381 65 765 4321"))
        report = await index(db, cfg, FakeEmbedProvider())
        assert (report.changed, report.unchanged) == (0, 2)

    check(db_url, scenario)


def test_a_file_skipped_now_keeps_its_document(db_url: str, tmp_path: Path, corpus: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        for i in range(8):  # 1 of 10 documents: under the guard's 30%, so only the skip rule keeps it
            (corpus / f"extra{i}.md").write_text(f"# Extra {i}\n\nline {i}\n")
        cfg = sources_file(tmp_path, corpus)
        await index(db, cfg, FakeEmbedProvider())
        (corpus / "profile.md").write_text("")  # truncated mid-save
        report = await index(db, cfg, FakeEmbedProvider())
        assert report.deletion_refused is None
        assert (report.removed, report.kept_skipped, report.skipped["empty"]) == (0, 1, 1)
        assert await scalar(db, "SELECT count(*) FROM rag_documents WHERE path = 'fx/profile.md'") == 1

    check(db_url, scenario)


def test_the_lock_is_released_on_a_pooled_engine(db_url: str, tmp_path: Path, corpus: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        pooled = make_engine(
            db_url
        )  # connections return to the pool: only the explicit unlock frees the lock
        try:
            sm = make_sessionmaker(pooled)
            cfg = load_config(sources_file(tmp_path, corpus))
            embedder = Embedder(FakeEmbedProvider(), Ledger(sm), model=MODEL, cap_usd=10.0)
            await run_index(pooled, sm, collect(cfg), cfg, embedder)
            held = await scalar(
                db,
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objid = :k",
                k=rag_index.INDEX_LOCK_KEY,
            )
            assert held == 0
        finally:
            await pooled.dispose()

    check(db_url, scenario)


def test_a_dry_run_shows_no_removal_when_the_guard_refuses(db_url: str, tmp_path: Path, corpus: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await index(db, sources_file(tmp_path, corpus), FakeEmbedProvider())
        sm = make_sessionmaker(db)
        cfg = load_config(sources_file(tmp_path, tmp_path / "unmounted"))
        report = await run_index(db, sm, collect(cfg), cfg, None, dry_run=True)
        assert report.deletion_refused and report.removed == 0

    check(db_url, scenario)


def test_vectors_read_back_as_floats(db_url: str, tmp_path: Path, corpus: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        provider = FakeEmbedProvider()
        await index(db, sources_file(tmp_path, corpus), provider)
        async with make_sessionmaker(db)() as session:
            row = (await session.execute(select(RagEmbedding).limit(1))).scalar_one()
        assert isinstance(row.embedding, list) and len(row.embedding) == 8
        texts = await scalar(
            db, "SELECT embed_text FROM rag_chunks WHERE embed_sha = :s LIMIT 1", s=row.embed_sha
        )
        expected = (await FakeEmbedProvider().embed(model=MODEL, texts=[texts])).vectors[0]
        assert row.embedding == pytest.approx(expected, abs=1e-6)

    check(db_url, scenario)


def test_a_timed_out_batch_is_billed_its_estimate(db_url: str, tmp_path: Path, corpus: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        provider = FakeEmbedProvider(fail_on_call=1, fail_with=LLMTimeoutError("no answer"))
        report = await index(db, sources_file(tmp_path, corpus), provider)
        assert report.stopped and "LLMTimeoutError" in report.stopped
        outcome, cost = (await scalar(db, "SELECT outcome || ' ' || cost_usd::text FROM llm_calls")).split()
        assert outcome == "transient_error" and float(cost) > 0

    check(db_url, scenario)
