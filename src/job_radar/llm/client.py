"""`LLM.structured`: one structured answer, validated, with at most one corrective retry.

Flow per attempt: ledger row (estimate) → provider request → Pydantic validation + the caller's check →
ledger row (real cost, outcome) → trace. An invalid answer (schema, refusal, truncation, failed check) gets
one retry with the problem attached; a second invalid answer is permanent. Provider errors propagate with
the cost already spent in this call sequence attached, so a failed run still records its spend.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, TypeVar

from pydantic import BaseModel, ValidationError

from job_radar.llm.ledger import CallTags, Ledger, LedgerError
from job_radar.llm.pricing import cost_usd, estimate_tokens, estimate_usd
from job_radar.llm.provider import (
    FunctionCall,
    FunctionOutput,
    Item,
    LLMPermanentError,
    LLMTimeoutError,
    LLMTransientError,
    Message,
    OutOfCreditsError,
    Provider,
    RawCompletion,
    Tool,
    Usage,
)
from job_radar.llm.tracing import NullTracer, Tracer

T = TypeVar("T", bound=BaseModel)
MAX_ATTEMPTS = 2  # the first answer plus one retry with the validation error attached


@dataclass(frozen=True)
class Structured[S: BaseModel]:
    value: S
    model: str
    calls: int
    invalid_outputs: int
    cost_usd: float


class InvalidOutputError(LLMPermanentError):
    """Two answers in a row failed validation."""


# Agent turns (docs/specs/week-4.md, PR 19c, "The LLM layer"). No engine requeues an on-demand run, so a turn
# retries transient errors itself: three attempts, waiting 2 s and then 8 s, or longer when the provider's
# Retry-After asks (up to 60 s).
TURN_ATTEMPTS = 3
TURN_BACKOFF_SECONDS = (2.0, 8.0)
MAX_RETRY_AFTER_SECONDS = 60.0


class TruncatedError(LLMPermanentError):
    """A turn was cut off at max_output_tokens twice, the second time at double the limit."""


@dataclass(frozen=True)
class AgentTurn:
    text: str
    output: tuple[Item, ...]  # every output item in order, to send back next turn
    tool_calls: tuple[FunctionCall, ...]
    refusal: str | None
    usage: Usage | None  # of the attempt that answered
    cost_usd: float  # every attempt of the turn
    attempts: int


def item_text(item: Item) -> str:
    """What an item adds to a prompt, for estimates and traces; encrypted reasoning counts as nothing (the
    previous turn's reported usage already holds it)."""
    if isinstance(item, Message):
        return item.content
    if isinstance(item, FunctionCall):
        return item.name + item.arguments
    if isinstance(item, FunctionOutput):
        return item.output
    return ""


def _describe(exc: ValidationError) -> str:
    parts = [f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}" for e in exc.errors()[:10]]
    return "; ".join(parts)


class LLM:
    def __init__(self, provider: Provider, ledger: Ledger, tracer: Tracer | None = None) -> None:
        self.provider = provider
        self.ledger = ledger
        self.tracer = tracer or NullTracer()

    async def close(self) -> None:
        self.tracer.flush()
        await self.provider.close()

    async def structured(
        self,
        *,
        tags: CallTags,
        model: str,
        prompt_version: str,
        instructions: str,
        user_input: str,
        schema: type[T],
        check: Callable[[T], str | None] | None = None,
        reasoning_effort: str | None = None,
        max_output_tokens: int = 4000,
        cap_usd: float | None = None,
    ) -> Structured[T]:
        """`cap_usd` marks an on-demand call (no engine claim gates it): each attempt then checks the daily
        cap and writes its ledger row atomically (`Ledger.start_on_demand`), or raises DailyCapReached."""
        messages = [Message("user", user_input)]
        spent = 0.0
        problem = ""
        try:
            for attempt in range(1, MAX_ATTEMPTS + 1):
                estimate = estimate_usd(
                    model,
                    input_tokens=estimate_tokens(instructions + "".join(m.content for m in messages)),
                    output_tokens=max_output_tokens,
                )
                # If this task is cancelled (hard timeout) or killed mid-request, the row keeps the estimate.
                if cap_usd is None:
                    call_id = await self.ledger.start(
                        tags,
                        attempt=attempt,
                        model=model,
                        prompt_version=prompt_version,
                        estimate_usd=estimate,
                    )
                else:
                    call_id = await self.ledger.start_on_demand(
                        tags,
                        attempt=attempt,
                        model=model,
                        prompt_version=prompt_version,
                        estimate_usd=estimate,
                        cap_usd=cap_usd,
                    )
                gen = self.tracer.generation(
                    name=f"{tags.purpose}:{tags.role}",
                    model=model,
                    input={"instructions": instructions, "messages": [m.__dict__ for m in messages]},
                    metadata={
                        "step_run_id": tags.step_run_id,
                        "vacancy_id": tags.vacancy_id,
                        "attempt": attempt,
                        "prompt_version": prompt_version,
                    },
                    parameters={
                        "reasoning_effort": reasoning_effort or "default",
                        "max_output_tokens": max_output_tokens,
                    },
                )
                started = time.monotonic()
                try:
                    raw = await self.provider.complete(
                        model=model,
                        instructions=instructions,
                        messages=messages,
                        schema=schema,
                        reasoning_effort=reasoning_effort,
                        max_output_tokens=max_output_tokens,
                    )
                except asyncio.CancelledError:
                    # The request may have been billed: the row keeps its estimate, marked as cancelled.
                    await self.ledger.finish(
                        call_id,
                        outcome="cancelled",
                        cost_usd=estimate,
                        latency_ms=int((time.monotonic() - started) * 1000),
                        error_message="cancelled",
                    )
                    gen.finish(output=None, usage=None, cost_usd=estimate, error="cancelled", scores={})
                    raise
                except (LLMTransientError, LLMPermanentError) as exc:
                    outcome = (
                        "out_of_credits"
                        if isinstance(exc, OutOfCreditsError)
                        else "transient_error"
                        if isinstance(exc, LLMTransientError)
                        else "permanent_error"
                    )
                    latency = int((time.monotonic() - started) * 1000)
                    billed = estimate if isinstance(exc, LLMTimeoutError) else 0.0
                    spent += billed
                    await self.ledger.finish(
                        call_id, outcome=outcome, cost_usd=billed, latency_ms=latency, error_message=str(exc)
                    )
                    gen.finish(output=None, usage=None, cost_usd=billed, error=str(exc), scores={})
                    exc.cost_usd = spent
                    raise
                latency = int((time.monotonic() - started) * 1000)
                cost = cost_usd(model, raw.usage) if raw.usage else estimate
                spent += cost

                value, problem = self._validate(raw, schema, check)
                outcome = "ok" if value is not None else ("refusal" if raw.refusal else "invalid")
                await self.ledger.finish(
                    call_id,
                    outcome=outcome,
                    cost_usd=cost,
                    usage=raw.usage,
                    latency_ms=latency,
                    response_model=raw.response_model,
                    request_id=raw.request_id,
                    error_message=problem or None,
                )
                gen.finish(
                    output=raw.refusal or raw.text,
                    usage=raw.usage,
                    cost_usd=cost,
                    error=problem or None,
                    scores={"invalid_output": 0.0 if value is not None else 1.0, "retry": float(attempt > 1)},
                )
                if value is not None:
                    return Structured(
                        value=value, model=model, calls=attempt, invalid_outputs=attempt - 1, cost_usd=spent
                    )
                messages += [
                    Message("assistant", raw.text or f"(refused: {raw.refusal})"),
                    Message(
                        "user",
                        f"Your previous answer was rejected: {problem}. Answer again with JSON that fits the "
                        "schema and follows every rule in the instructions.",
                    ),
                ]
        except LedgerError as exc:
            # The ledger write failed; whatever this sequence already spent is still spent.
            exc.cost_usd = spent
            raise
        raise InvalidOutputError(f"invalid output after {MAX_ATTEMPTS} attempts: {problem}", cost_usd=spent)

    async def agent_turn(
        self,
        *,
        tags: CallTags,
        model: str,
        prompt_version: str,
        instructions: str,
        items: list[Item],
        tools: list[Tool],
        tool_choice: Literal["auto", "none"],
        input_tokens: int,
        reasoning_effort: str | None,
        max_output_tokens: int,
        timeout_seconds: float,
        cap_usd: float,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        before_attempt: Callable[[], Awaitable[None]] | None = None,
    ) -> AgentTurn:
        """One agent turn. Every attempt is one ledger row, written by the on-demand cap check (or
        DailyCapReached). `input_tokens` is the caller's estimate of this turn's input.

        - Transient errors (429, 5xx, timeouts) are retried, up to TURN_ATTEMPTS attempts; a timed-out attempt
          bills its estimate. Out of credits is not retried.
        - A turn cut off at max_output_tokens is retried once at double the limit (its row is `incomplete`);
          a second cut raises TruncatedError.
        - A refusal comes back in `refusal`, for the caller to decide.
        - Cancelled mid-request (Ctrl-C), the attempt's row becomes `cancelled` and keeps its estimate.

        `before_attempt` runs before every attempt (the letter agent's heartbeat, so a turn that retries for
        minutes still shows it is alive; it may raise to stop the turn).

        Raised errors carry `cost_usd`: what this turn spent before them."""
        spent = 0.0
        limit = max_output_tokens
        truncated = False
        transient = 0
        attempt = 0
        try:
            while True:
                attempt += 1
                if before_attempt is not None:
                    await before_attempt()
                estimate = estimate_usd(model, input_tokens=input_tokens, output_tokens=limit)
                call_id = await self.ledger.start_on_demand(
                    tags,
                    attempt=attempt,
                    model=model,
                    prompt_version=prompt_version,
                    estimate_usd=estimate,
                    cap_usd=cap_usd,
                )
                gen = self.tracer.generation(
                    name=f"{tags.purpose}:{tags.role}",
                    model=model,
                    input={
                        "instructions": instructions,
                        "items": [f"{type(i).__name__}: {item_text(i)}" for i in items],
                    },
                    metadata={
                        "letter_run_id": tags.letter_run_id,
                        "attempt": attempt,
                        "prompt_version": prompt_version,
                    },
                    parameters={
                        "reasoning_effort": reasoning_effort or "default",
                        "max_output_tokens": limit,
                        "tool_choice": tool_choice,
                    },
                )
                started = time.monotonic()
                try:
                    raw = await self.provider.turn(
                        model=model,
                        instructions=instructions,
                        items=items,
                        tools=tools,
                        tool_choice=tool_choice,
                        reasoning_effort=reasoning_effort,
                        max_output_tokens=limit,
                        timeout_seconds=timeout_seconds,
                    )
                except asyncio.CancelledError:
                    spent += estimate
                    await self.ledger.finish(
                        call_id,
                        outcome="cancelled",
                        cost_usd=estimate,
                        latency_ms=int((time.monotonic() - started) * 1000),
                        error_message="cancelled",
                    )
                    gen.finish(output=None, usage=None, cost_usd=estimate, error="cancelled", scores={})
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
                    spent += billed
                    await self.ledger.finish(
                        call_id,
                        outcome=outcome,
                        cost_usd=billed,
                        latency_ms=int((time.monotonic() - started) * 1000),
                        error_message=str(exc),
                    )
                    gen.finish(output=None, usage=None, cost_usd=billed, error=str(exc), scores={})
                    if isinstance(exc, LLMTransientError) and not isinstance(exc, OutOfCreditsError):
                        transient += 1
                        if transient < TURN_ATTEMPTS:
                            wait = TURN_BACKOFF_SECONDS[transient - 1]
                            if exc.retry_after is not None:
                                wait = max(wait, min(exc.retry_after, MAX_RETRY_AFTER_SECONDS))
                            await sleep(wait)
                            continue
                    exc.cost_usd = spent
                    raise
                latency = int((time.monotonic() - started) * 1000)
                cost = cost_usd(model, raw.usage) if raw.usage else estimate
                spent += cost
                outcome = "refusal" if raw.refusal else "incomplete" if raw.incomplete else "ok"
                await self.ledger.finish(
                    call_id,
                    outcome=outcome,
                    cost_usd=cost,
                    usage=raw.usage,
                    latency_ms=latency,
                    response_model=raw.response_model,
                    request_id=raw.request_id,
                    error_message=raw.refusal or raw.incomplete,
                )
                gen.finish(
                    output=raw.refusal or raw.text or [item_text(c) for c in raw.tool_calls],
                    usage=raw.usage,
                    cost_usd=cost,
                    error=raw.refusal or raw.incomplete,
                    scores={"retry": float(attempt > 1)},
                )
                if raw.incomplete == "max_output_tokens" and not truncated:
                    truncated = True
                    limit *= 2
                    continue
                if raw.incomplete == "max_output_tokens":
                    raise TruncatedError(
                        f"the turn was cut off twice, at {limit} output tokens", cost_usd=spent
                    )
                if raw.incomplete:
                    raise LLMPermanentError(f"the turn stopped early: {raw.incomplete}", cost_usd=spent)
                return AgentTurn(
                    text=raw.text,
                    output=raw.output,
                    tool_calls=raw.tool_calls,
                    refusal=raw.refusal,
                    usage=raw.usage,
                    cost_usd=spent,
                    attempts=attempt,
                )
        except LedgerError as exc:
            exc.cost_usd = spent
            raise

    @staticmethod
    def _validate(
        raw: RawCompletion, schema: type[T], check: Callable[[T], str | None] | None
    ) -> tuple[T | None, str]:
        if raw.refusal:
            return None, f"the model refused: {raw.refusal[:300]}"
        if raw.incomplete:
            return None, f"the answer was cut off ({raw.incomplete})"
        try:
            value = schema.model_validate_json(raw.text)
        except ValidationError as exc:
            return None, f"schema validation failed: {_describe(exc)}"
        if check is not None and (msg := check(value)):
            return None, msg
        return value, ""
