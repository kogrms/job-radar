"""Search methods over the fixture index (docs/specs/week-4.md, PR 19b): the OR tsquery, vector ranking, RRF,
the reranker that only reorders, the path filter, and the refusal of a partial index."""

from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from job_radar.db import make_sessionmaker
from job_radar.rag.search import (
    CANDIDATES,
    RERANK_TOP,
    IndexIncomplete,
    Retriever,
    fts_query,
    fts_search,
    rrf,
    vector_search,
)
from tests.rag_fakes import MODEL, FakeReranker, copy_corpus, embedder, index_fixture
from tests.test_rag_index import check


def retriever(db: AsyncEngine, strategy: str, method: str, reranker: FakeReranker | None = None) -> Retriever:
    return Retriever(make_sessionmaker(db), embedder(db), MODEL, strategy, method, reranker)


def test_the_fts_query_drops_short_and_stop_words_and_ors_the_rest() -> None:
    assert fts_query("What was the speed-up in report generation?") == "speed | report | generation"
    assert fts_query("Что спросили про зарплатные ожидания?") == "спросили | про | зарплатные | ожидания"
    assert fts_query("What is it?") is None
    assert fts_query("report report Report") == "report"


def test_rrf_on_hand_built_lists() -> None:
    # a: 1/61 + 1/62; b: 1/62 + 1/61 (a tie, broken by best rank 1 for both, then the id); c: 1/63
    assert rrf([[1, 2, 3], [2, 1]]) == [1, 2, 3]
    assert rrf([[5], [], [7, 5]]) == [5, 7]
    scores = {1: 1 / 61 + 1 / 62, 3: 1 / 63}
    assert scores[1] > scores[3]
    assert rrf([[9, 8], [8]], k0=0) == [8, 9]  # 1/2 + 1/1 beats 1/1
    # The default k0 is 60: a chunk in both lists beats one that is first in one list only.
    assert rrf([[1, 2], [3, 4, 5, 2]]) == [2, 1, 3, 4, 5]
    # Equal scores: the better best rank first, then the id.
    assert rrf([[9], [1, 5], [2, 5]], k0=0) == [1, 2, 9, 5]


def test_or_finds_a_natural_question_that_and_would_miss(db_url: str, tmp_path: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await index_fixture(db, copy_corpus(tmp_path))
        question = "What sped up report generation?"
        async with db.connect() as conn:
            anded = await conn.scalar(
                text("SELECT count(*) FROM rag_chunks WHERE tsv @@ websearch_to_tsquery('simple', :q)"),
                {"q": question},
            )
        assert anded == 0  # "sped" is in no chunk
        async with make_sessionmaker(db)() as session:
            ids = await fts_search(session, strategy="structure", question=question, k=3)
            top = (
                await session.execute(text("SELECT text FROM rag_chunks WHERE id = :i"), {"i": ids[0]})
            ).scalar()
        assert "report generation" in top

    check(db_url, scenario)


def test_a_question_of_stop_words_finds_nothing_lexically(db_url: str, tmp_path: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await index_fixture(db, copy_corpus(tmp_path))
        assert await retriever(db, "structure", "fts").search("What is it?", 5) == []

    check(db_url, scenario)


def test_each_method_ranks_the_expected_chunk_first(db_url: str, tmp_path: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await index_fixture(db, copy_corpus(tmp_path))
        for method in ("vector", "fts", "hybrid"):
            for strategy in ("fixed", "structure"):
                found = await retriever(db, strategy, method).search("react dashboard support agents", 3)
                assert "React dashboard" in found[0].text, (method, strategy)
        ru = await retriever(db, "structure", "fts").search("зарплатные ожидания", 1)
        assert "зарплатные ожидания" in ru[0].text

    check(db_url, scenario)


def test_hybrid_is_the_rrf_of_both_candidate_lists(db_url: str, tmp_path: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await index_fixture(db, copy_corpus(tmp_path))
        question = "python sdk caching report"
        emb = embedder(db)
        vector = (await emb.embed([question]))[0]
        async with make_sessionmaker(db)() as session:
            vec = await vector_search(session, model=MODEL, strategy="fixed", vector=vector, k=CANDIDATES)
            lex = await fts_search(session, strategy="fixed", question=question, k=CANDIDATES)
        expected = rrf([[h.chunk_id for h in vec], lex])[:4]
        found = await retriever(db, "fixed", "hybrid").search(question, 4, vector=vector)
        assert [f.chunk_id for f in found] == expected

    check(db_url, scenario)


def test_rerank_only_reorders_the_hybrid_top(db_url: str, tmp_path: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await index_fixture(db, copy_corpus(tmp_path))
        question = "react python report tailwind"
        hybrid = await retriever(db, "structure", "hybrid").search(question, RERANK_TOP)
        flat = FakeReranker()  # every score 0: the fused order stays
        same = await retriever(db, "structure", "hybrid+rerank", flat).search(question, 5)
        assert [f.chunk_id for f in same] == [f.chunk_id for f in hybrid[:5]]
        assert flat.seen[0] == [f.embed_text for f in hybrid]  # it saw exactly the hybrid top 20, in order
        tailwind = FakeReranker(favour="Tailwind")
        moved = await retriever(db, "structure", "hybrid+rerank", tailwind).search(question, 5)
        assert "Tailwind" in moved[0].embed_text
        assert {f.chunk_id for f in moved} <= {f.chunk_id for f in hybrid}

    check(db_url, scenario)


def test_paths_limit_the_search(db_url: str, tmp_path: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await index_fixture(db, copy_corpus(tmp_path))
        for method in ("vector", "fts", "hybrid"):
            found = await retriever(db, "structure", method).search(
                "react go chat salary", 10, paths=["fx/notes/"]
            )
            assert found and all(f.path.startswith("fx/notes/") for f in found), method

    check(db_url, scenario)


def test_a_partial_index_is_refused_except_by_fts(db_url: str, tmp_path: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await index_fixture(db, copy_corpus(tmp_path))
        async with db.begin() as conn:
            await conn.execute(
                text(
                    "DELETE FROM rag_embeddings WHERE embed_sha ="
                    " (SELECT embed_sha FROM rag_chunks WHERE strategy = 'fixed' ORDER BY id LIMIT 1)"
                )
            )
        for method in ("vector", "hybrid"):
            with pytest.raises(IndexIncomplete, match="fixed chunks have no"):
                await retriever(db, "fixed", method).search("react", 3)
        assert await retriever(db, "fixed", "fts").search("react", 3)

    check(db_url, scenario)


def test_a_bad_configuration_is_refused(db_url: str) -> None:
    async def scenario(db: AsyncEngine) -> None:
        with pytest.raises(ValueError, match="strategy"):
            retriever(db, "words", "vector")
        with pytest.raises(ValueError, match="method"):
            retriever(db, "fixed", "bm25")
        with pytest.raises(ValueError, match="reranker"):
            retriever(db, "fixed", "hybrid+rerank")

    check(db_url, scenario)


def test_the_spec_constants() -> None:
    from job_radar.rag.search import RRF_K0

    assert (RRF_K0, CANDIDATES, RERANK_TOP) == (60, 50, 20)


def test_a_vector_of_another_model_does_not_count_as_complete(db_url: str, tmp_path: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await index_fixture(db, copy_corpus(tmp_path))
        other = Retriever(make_sessionmaker(db), embedder(db), "text-embedding-3-large", "fixed", "vector")
        with pytest.raises(IndexIncomplete):
            await other.check_complete()

    check(db_url, scenario)


def test_a_gap_in_one_strategy_leaves_the_other_usable(db_url: str, tmp_path: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        await index_fixture(db, copy_corpus(tmp_path))
        async with db.begin() as conn:
            await conn.execute(
                text(
                    "DELETE FROM rag_embeddings WHERE embed_sha = (SELECT embed_sha FROM rag_chunks"
                    " WHERE strategy = 'fixed' AND embed_sha NOT IN"
                    " (SELECT embed_sha FROM rag_chunks WHERE strategy = 'structure') LIMIT 1)"
                )
            )
        with pytest.raises(IndexIncomplete):
            await retriever(db, "fixed", "vector").search("react", 3)
        assert await retriever(db, "structure", "vector").search("react", 3)

    check(db_url, scenario)


def test_fts_ranks_by_relevance_not_by_id(db_url: str, tmp_path: Path) -> None:
    async def scenario(db: AsyncEngine) -> None:
        cfg = copy_corpus(tmp_path)
        root = tmp_path / "corpus"
        (root / "a-once.md").write_text("# A\n\nOne mention of kubernetes here among other words.\n")
        (root / "z-many.md").write_text("# Z\n\nkubernetes kubernetes kubernetes cluster kubernetes.\n")
        await index_fixture(db, cfg)
        found = await retriever(db, "structure", "fts").search("kubernetes", 2)
        assert found[0].path == "fx/z-many.md" and found[0].chunk_id > found[1].chunk_id

    check(db_url, scenario)
