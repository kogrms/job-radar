"""Search over the index. PR 19a has the vector query only, the base of 19b's methods."""

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from job_radar.models import Vector

_to_text = Vector().bind_processor(None)


@dataclass(frozen=True)
class Hit:
    chunk_id: int
    distance: float


async def vector_search(
    session: AsyncSession, *, model: str, strategy: str, vector: list[float], k: int
) -> list[Hit]:
    """Nearest chunks by cosine distance. The join keeps only the current model's vectors, so a table that
    also holds another model's vectors (another dimension) never meets the distance operator."""
    rows = await session.execute(
        text(
            "SELECT c.id, e.embedding <=> CAST(CAST(:q AS text) AS vector) AS d"
            " FROM rag_chunks c JOIN rag_embeddings e ON e.embed_sha = c.embed_sha AND e.model = :model"
            " WHERE c.strategy = :strategy ORDER BY d, c.id LIMIT :k"
        ),
        {"q": _to_text(vector), "model": model, "strategy": strategy, "k": k},
    )
    return [Hit(int(r.id), float(r.d)) for r in rows]
