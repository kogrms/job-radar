"""The letter agent (docs/specs/week-4.md, PR 19c): `job-radar letter VACANCY_ID`.

One run: the model searches the owner's evidence (at most MAX_SEARCHES calls, one per turn), then writes a
letter whose fact lines cite the chunks they rely on. Code checks the letter (letters/checks.py); a failed
letter gets one repair turn without tools, and a second failure stores the run as `invalid`.

Every turn, query embedding and rerank is an on-demand call carrying the run's id, so the run's cost is the
sum of its ledger rows. The run stores what its searches returned (ids, hashes and texts), so a later re-index
cannot change what a reader of the run sees. Heartbeats are written at the start of every turn and search;
terminal writes are conditional on `status = 'running'`, so a late result never overwrites the sweep.
"""

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from job_radar.letters import prompt
from job_radar.letters.checks import check, parse, strip_markers
from job_radar.llm.client import LLM, AgentTurn, TruncatedError, item_text
from job_radar.llm.ledger import CallTags, DailyCapReached, LedgerError
from job_radar.llm.pricing import estimate_tokens
from job_radar.llm.provider import (
    FunctionCall,
    FunctionOutput,
    Item,
    LLMPermanentError,
    LLMTransientError,
    Message,
    OutOfCreditsError,
)
from job_radar.models import LetterRun, LLMCall, RagChunk, Vacancy
from job_radar.rag.embed import Embedder
from job_radar.rag.rerank import LLMReranker
from job_radar.rag.search import Found, IndexIncomplete, Retriever

log = logging.getLogger(__name__)

STALE_AFTER = timedelta(minutes=10)
PURPOSE = "letter"
K = 5  # passages per search
NO_SEARCHES_LEFT = "error: no searches left; write the letter now"


class LetterRefused(RuntimeError):
    """Refused before any call: no such vacancy, no vacancy text, or an empty or partial index."""


class RunLost(RuntimeError):
    """The sweep failed this run while it was still running: stop, and write nothing more."""


@dataclass(frozen=True)
class LetterResult:
    run_id: int
    status: str
    text: str | None
    stripped_text: str | None
    citations: list[int]
    errors: list[str]  # the checks' messages of the stored text, if it failed them
    error_class: str | None
    error: str | None
    cost_usd: float
    searches: int


def retrieval_config(strategy: str, method: str, k: int = K) -> dict[str, Any]:
    return {"strategy": strategy, "method": method, "k": k}


async def sweep(sessionmaker: async_sessionmaker[AsyncSession]) -> int:
    """Fail runs with no heartbeat for STALE_AFTER (a killed process). Run at the start of every `letter`
    and `letter eval` command; returns how many it failed."""
    async with sessionmaker() as session, session.begin():
        result = await session.execute(
            update(LetterRun)
            .where(
                LetterRun.status == "running",
                LetterRun.heartbeat_at
                < func.now() - text(f"interval '{int(STALE_AFTER.total_seconds())} seconds'"),
            )
            .values(
                status="failed",
                error_class="interrupted",
                error=f"no heartbeat for {int(STALE_AFTER.total_seconds() // 60)} minutes",
                finished_at=func.now(),
            )
        )
    return int(getattr(result, "rowcount", 0) or 0)


async def run_cost(sessionmaker: async_sessionmaker[AsyncSession], run_id: int) -> float:
    async with sessionmaker() as session:
        value = await session.scalar(
            select(func.coalesce(func.sum(LLMCall.cost_usd), 0)).where(LLMCall.letter_run_id == run_id)
        )
    return float(value or 0)


@dataclass
class LetterAgent:
    sessionmaker: async_sessionmaker[AsyncSession]
    llm: LLM
    model: str
    embed_model: str
    strategy: str
    method: str
    rerank_model: str
    cap_usd: float
    rules: str = ""
    timeout_seconds: float = 180
    reasoning_effort: str | None = "medium"
    max_output_tokens: int = 4000
    k: int = K
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    # Ledger purposes; the letter eval tags its runs `eval:` (PR 19d).
    purpose: str = PURPOSE
    embed_purpose: str = "rag:embed"
    rerank_purpose: str = "rag:rerank"
    # per run
    run_id: int = field(default=0, init=False)  # set once the run row exists (0 before)
    _searches: int = field(default=0, init=False)

    async def run(self, vacancy_id: int) -> LetterResult:
        """One letter for the vacancy. Raises LetterRefused before any call; CancelledError (Ctrl-C) after
        marking the run `cancelled`."""
        vacancy = await self._vacancy(vacancy_id)
        await self.check_index()
        instructions = prompt.instructions_with(self.rules)
        version = prompt.prompt_version(self.rules)
        run_id = await self._start(vacancy_id, version)
        self.run_id, self._searches = run_id, 0
        try:
            outcome = await self._loop(run_id, vacancy, instructions, version)
        except asyncio.CancelledError:
            await asyncio.shield(self._finish(run_id, status="cancelled", error="cancelled by the user"))
            raise
        except RunLost:
            log.warning("letter run %s was failed by the sweep while running; its result is dropped", run_id)
            outcome = None
        except Exception as exc:
            # A bug or a database error: the run is marked, not left `running` for the sweep, and the
            # error still surfaces. If the database is what failed, the mark may fail too: the sweep is the
            # backstop.
            try:
                await self._finish(run_id, status="failed", error_class="internal", error=repr(exc)[:2000])
            except Exception:
                log.exception("letter run %s: could not record the failure", run_id)
            raise
        return await self._result(run_id, outcome)

    async def _vacancy(self, vacancy_id: int) -> Vacancy:
        async with self.sessionmaker() as session:
            vacancy = await session.get(Vacancy, vacancy_id)
        if vacancy is None:
            raise LetterRefused(f"no vacancy {vacancy_id}")
        if not (vacancy.raw_text or "").strip():
            raise LetterRefused(f"vacancy {vacancy_id} has no text")
        return vacancy

    @property
    def retrieval(self) -> dict[str, Any]:
        """What the run row stores as its retrieval: the letter eval matches its slots on it."""
        return retrieval_config(self.strategy, self.method, self.k)

    async def check_index(self) -> None:
        """Raises LetterRefused when the index has no chunks of the strategy or a chunk lacks a vector."""
        async with self.sessionmaker() as session:
            chunks = await session.scalar(
                select(func.count()).select_from(RagChunk).where(RagChunk.strategy == self.strategy)
            )
        if not chunks:
            raise LetterRefused(f"the index has no {self.strategy} chunks: run `job-radar rag index`")
        retriever = Retriever(
            self.sessionmaker, self._embedder(None), self.embed_model, self.strategy, "vector"
        )
        try:
            await retriever.check_complete()
        except IndexIncomplete as exc:
            raise LetterRefused(str(exc)) from exc

    async def _start(self, vacancy_id: int, version: str) -> int:
        async with self.sessionmaker() as session, session.begin():
            run = LetterRun(
                vacancy_id=vacancy_id,
                status="running",
                model=self.model,
                prompt_version=version,
                retrieval=self.retrieval,
            )
            session.add(run)
            await session.flush()
            return run.id

    def _embedder(self, run_id: int | None) -> Embedder:
        return Embedder(
            self.llm.provider,
            self.llm.ledger,
            model=self.embed_model,
            cap_usd=self.cap_usd,
            letter_run_id=run_id,
            purpose=self.embed_purpose,
        )

    async def _heartbeat(self, run_id: int) -> None:
        async with self.sessionmaker() as session, session.begin():
            result = await session.execute(
                update(LetterRun)
                .where(LetterRun.id == run_id, LetterRun.status == "running")
                .values(heartbeat_at=func.now())
            )
        if not getattr(result, "rowcount", 0):
            raise RunLost(str(run_id))

    async def _finish(self, run_id: int, *, status: str, **values: Any) -> bool:
        """The terminal write; False when the run was no longer running (the result is dropped)."""
        async with self.sessionmaker() as session, session.begin():
            result = await session.execute(
                update(LetterRun)
                .where(LetterRun.id == run_id, LetterRun.status == "running")
                .values(status=status, finished_at=func.now(), **values)
            )
        done = bool(getattr(result, "rowcount", 0))
        if not done:
            log.warning("letter run %s was no longer running; the %s result is dropped", run_id, status)
        return done

    async def _loop(
        self, run_id: int, vacancy: Vacancy, instructions: str, version: str
    ) -> tuple[str, list[str]] | None:
        """Returns the stored text and its check errors (empty when it passed); None when the run failed."""
        tags = CallTags(self.purpose, vacancy_id=vacancy.id, letter_run_id=run_id)
        embedder = self._embedder(run_id)
        reranker = LLMReranker(
            self.llm,
            model=self.rerank_model,
            cap_usd=self.cap_usd,
            letter_run_id=run_id,
            purpose=self.rerank_purpose,
        )
        retriever = Retriever(
            self.sessionmaker,
            embedder,
            self.embed_model,
            self.strategy,
            self.method,
            reranker if self.method == "hybrid+rerank" else None,
        )
        fallback = Retriever(self.sessionmaker, embedder, self.embed_model, self.strategy, "hybrid")
        evidence: dict[int, str] = {}  # chunk id -> the text the model saw
        vacancy_all = f"{vacancy.title}\n{vacancy.company}\n{prompt.vacancy_text(vacancy.raw_text)}"
        items: list[Item] = [
            Message("user", prompt.vacancy_prompt(vacancy.title, vacancy.company, vacancy.raw_text))
        ]
        known = 0  # input tokens of the items the previous turn reported (its input + its output)
        new_text = instructions + "".join(item_text(i) for i in items)

        async def heartbeat() -> None:
            await self._heartbeat(run_id)

        async def turn(tool_choice: str) -> AgentTurn:
            nonlocal known, new_text
            result = await self.llm.agent_turn(
                tags=tags,
                model=self.model,
                prompt_version=version,
                instructions=instructions,
                items=items,
                tools=[prompt.SEARCH_TOOL],
                tool_choice="none" if tool_choice == "none" else "auto",
                input_tokens=known + estimate_tokens(new_text),
                reasoning_effort=self.reasoning_effort,
                max_output_tokens=self.max_output_tokens,
                timeout_seconds=self.timeout_seconds,
                cap_usd=self.cap_usd,
                sleep=self.sleep,
                before_attempt=heartbeat,  # every attempt, so a turn retrying for minutes is not swept
            )
            items.extend(result.output)
            if result.usage:
                known = result.usage.input_tokens + result.usage.output_tokens
                new_text = ""
            else:
                new_text += "".join(item_text(i) for i in result.output)
            return result

        def add(item: Item) -> None:
            nonlocal new_text
            items.append(item)
            new_text += item_text(item)

        try:
            final: str | None = None
            while final is None:
                no_tools = self._searches >= prompt.MAX_SEARCHES
                if no_tools and not any(
                    isinstance(i, Message) and i.content == prompt.FINAL_NOTE for i in items
                ):
                    add(Message("user", prompt.FINAL_NOTE))
                result = await turn("none" if no_tools else "auto")
                if result.refusal:
                    await self._finish(
                        run_id, status="failed", error_class="refusal", error=result.refusal[:2000]
                    )
                    return None
                # Every call gets an output, even one not run: an unanswered call breaks the next turn.
                for call in result.tool_calls:
                    output = (
                        NO_SEARCHES_LEFT
                        if no_tools
                        else await self._tool(run_id, call, retriever, fallback, evidence)
                    )
                    add(FunctionOutput(call.call_id, output))
                if result.tool_calls and not no_tools:
                    continue
                final = result.text
            first = final
            errors = check(final, allowed=evidence, chunk_texts=evidence, vacancy_text=vacancy_all)
            if errors:
                add(Message("user", prompt.repair_prompt(errors, sorted(evidence))))
                repaired = await turn("none")  # the last turn: a call it makes anyway is never answered
                if repaired.refusal:
                    await self._finish(
                        run_id, status="failed", error_class="refusal", error=repaired.refusal[:2000]
                    )
                    return None
                final = repaired.text
                errors = check(final, allowed=evidence, chunk_texts=evidence, vacancy_text=vacancy_all)
            lines = parse(final)
            citations = sorted({m for line in lines for m in line.markers if m in evidence})
            await self._finish(
                run_id,
                status="invalid" if errors else "done",
                first_text=first,
                text=final,
                stripped_text="\n".join(strip_markers(line.text).strip() for line in lines),
                citations=citations,
                error="; ".join(errors)[:4000] if errors else None,
            )
            return final, errors
        except DailyCapReached as exc:
            await self._finish(run_id, status="failed", error_class="daily_cap", error=str(exc))
        except OutOfCreditsError as exc:
            await self._finish(run_id, status="failed", error_class="out_of_credits", error=str(exc))
        except TruncatedError as exc:
            await self._finish(run_id, status="failed", error_class="truncated", error=str(exc))
        except LLMTransientError as exc:
            await self._finish(run_id, status="failed", error_class="retries_exhausted", error=str(exc))
        except LLMPermanentError as exc:
            await self._finish(run_id, status="failed", error_class="provider_error", error=str(exc))
        except LedgerError as exc:
            await self._finish(run_id, status="failed", error_class="ledger", error=str(exc))
        return None

    async def _tool(
        self,
        run_id: int,
        call: FunctionCall,
        retriever: Retriever,
        fallback: Retriever,
        evidence: dict[int, str],
    ) -> str:
        """One search. Counts against the budget whatever happens. A rerank failure falls back to the fused
        order; cap and credit errors end the run (raised); other search errors go back to the model."""
        self._searches += 1
        if call.name != prompt.SEARCH_TOOL.name:
            return f"error: unknown tool {call.name!r}"
        if self._searches > prompt.MAX_SEARCHES:
            return NO_SEARCHES_LEFT
        try:
            query = prompt.search_args(call.arguments)["query"].strip()
        except ValueError as exc:
            return f"error: {exc}"
        await self._heartbeat(run_id)
        note = None
        try:
            vector = (await retriever.embedder.embed([query]))[0]
        except (DailyCapReached, OutOfCreditsError):
            raise
        except (LLMTransientError, LLMPermanentError) as exc:
            await self._record(run_id, query, [], f"search failed: {exc}")
            return "error: the search failed; you may try again"
        try:
            found = await retriever.search(query, self.k, vector=vector)
        except (DailyCapReached, OutOfCreditsError):
            raise
        except (LLMTransientError, LLMPermanentError) as exc:
            note = f"rerank failed, fused order used: {exc}"
            found = await fallback.search(query, self.k, vector=vector)
        for f in found:
            evidence[f.chunk_id] = f.embed_text
        await self._record(run_id, query, found, note)
        return prompt.results(query, found)

    async def _record(self, run_id: int, query: str, found: list[Found], note: str | None) -> None:
        entry: dict[str, Any] = {
            "query": query,
            "chunks": [
                {
                    "id": f.chunk_id,
                    "embed_sha": hashlib.sha256(f.embed_text.encode()).hexdigest(),
                    "path": f.path,
                    "text": f.embed_text,
                }
                for f in found
            ],
        }
        if note:
            entry["note"] = note
        async with self.sessionmaker() as session, session.begin():
            result = await session.execute(
                update(LetterRun)
                .where(LetterRun.id == run_id, LetterRun.status == "running")
                .values(
                    searches=LetterRun.searches.op("||")(
                        text(":entry ::jsonb").bindparams(entry=json.dumps([entry]))
                    )
                )
            )
        if not getattr(result, "rowcount", 0):
            raise RunLost(str(run_id))

    async def _result(self, run_id: int, outcome: tuple[str, list[str]] | None) -> LetterResult:
        async with self.sessionmaker() as session:
            run = await session.get(LetterRun, run_id)
        assert run is not None
        return LetterResult(
            run_id=run_id,
            status=run.status,
            text=run.text,
            stripped_text=run.stripped_text,
            citations=list(run.citations or []),
            errors=outcome[1] if outcome else [],
            error_class=run.error_class,
            error=run.error,
            cost_usd=await run_cost(self.sessionmaker, run_id),
            searches=self._searches,
        )
