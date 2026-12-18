"""Embedding batches through the ledger and the on-demand cap check (docs/specs/week-4.md, "Spending")."""

import asyncio
import time
from dataclasses import dataclass

from job_radar.llm.ledger import CallTags, Ledger
from job_radar.llm.pricing import estimate_tokens, estimate_usd, price_of
from job_radar.llm.provider import (
    LLMPermanentError,
    LLMTimeoutError,
    LLMTransientError,
    OutOfCreditsError,
    Provider,
    Usage,
)

BATCH = 96  # chunks are at most ~1,400 characters with their prefix: a batch stays far under the API limits


@dataclass
class Embedder:
    provider: Provider
    ledger: Ledger
    model: str
    cap_usd: float
    purpose: str = "rag:embed"
    letter_run_id: int | None = None  # a letter run's searches carry the run
    made: int = 0
    cost_usd: float = 0.0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Vectors in input order. Raises DailyCapReached before a batch that would pass the cap, and the
        provider's errors as they come: the index resumes from what was stored."""
        price_of(self.model)  # an unknown model fails before any call
        out: list[list[float]] = []
        for i in range(0, len(texts), BATCH):
            batch = texts[i : i + BATCH]
            estimate = estimate_usd(
                self.model, input_tokens=sum(estimate_tokens(t) for t in batch), output_tokens=0
            )
            call_id = await self.ledger.start_on_demand(
                CallTags(self.purpose, letter_run_id=self.letter_run_id),
                attempt=1,
                model=self.model,
                prompt_version=None,
                estimate_usd=estimate,
                cap_usd=self.cap_usd,
            )
            started = time.monotonic()
            try:
                result = await self.provider.embed(model=self.model, texts=batch)
            except asyncio.CancelledError:
                self.cost_usd += estimate
                await self.ledger.finish(
                    call_id,
                    outcome="cancelled",
                    cost_usd=estimate,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    error_message="cancelled",
                )
                raise
            except (LLMTransientError, LLMPermanentError) as exc:
                outcome = (
                    "out_of_credits"
                    if isinstance(exc, OutOfCreditsError)
                    else "transient_error"
                    if isinstance(exc, LLMTransientError)
                    else "permanent_error"
                )
                billed = estimate if isinstance(exc, LLMTimeoutError) else 0.0
                self.cost_usd += billed
                await self.ledger.finish(
                    call_id,
                    outcome=outcome,
                    cost_usd=billed,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    error_message=str(exc),
                )
                raise
            cost = result.input_tokens * price_of(self.model).input / 1e6
            self.cost_usd += cost
            self.made += len(batch)
            await self.ledger.finish(
                call_id,
                outcome="ok",
                cost_usd=cost,
                usage=Usage(result.input_tokens, 0, 0, 0),
                latency_ms=int((time.monotonic() - started) * 1000),
                response_model=result.response_model,
                request_id=result.request_id,
            )
            out += result.vectors
        return out
