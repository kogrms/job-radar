"""What the LLM layer needs from a provider, and the errors it may raise.

Errors subclass the step errors so the engine classifies them by class: transient ones re-queue with
backoff, permanent ones fail the run. `OutOfCreditsError` is transient for the row and also pauses every
costly step through the budget gate (the ledger records it).
"""

from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from job_radar.steps.base import PermanentStepError, TransientStepError


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int  # includes reasoning tokens
    reasoning_tokens: int


@dataclass(frozen=True)
class Message:
    role: Literal["user", "assistant"]
    content: str


# Agent turns (docs/specs/week-4.md, PR 19c) carry the Responses API's other item types as well. With
# `store=False` the provider keeps nothing between turns, so every item of earlier turns is sent again.


@dataclass(frozen=True)
class FunctionCall:
    """A tool call the model made, sent back as it came."""

    call_id: str
    name: str
    arguments: str  # JSON text


@dataclass(frozen=True)
class FunctionOutput:
    """What a tool returned for a call."""

    call_id: str
    output: str


@dataclass(frozen=True)
class Reasoning:
    """A reasoning item. Its content is encrypted (`store=False`); it is passed back on every later turn,
    so the model keeps its own reasoning between tool calls."""

    id: str
    encrypted_content: str | None
    summary: tuple[str, ...] = ()


Item = Message | FunctionCall | FunctionOutput | Reasoning


@dataclass(frozen=True)
class Tool:
    """A function tool with a strict JSON schema for its arguments."""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class RawTurn:
    """One agent turn before any check: the text, the tool calls, and every output item in order (to send
    back next turn). `incomplete` names why generation stopped early, if it did."""

    text: str
    output: tuple[Item, ...]
    tool_calls: tuple[FunctionCall, ...]
    refusal: str | None
    incomplete: str | None
    usage: Usage | None
    response_model: str | None
    request_id: str | None


@dataclass(frozen=True)
class RawCompletion:
    """One provider answer before validation. Exactly one of text / refusal is meaningful; `incomplete`
    names why generation stopped early (e.g. max_output_tokens), if it did."""

    text: str
    refusal: str | None
    incomplete: str | None
    usage: Usage | None
    response_model: str | None
    request_id: str | None


@dataclass(frozen=True)
class Embeddings:
    """One embeddings answer: a vector per input text, in input order."""

    vectors: list[list[float]]
    input_tokens: int
    response_model: str | None
    request_id: str | None


class LLMTransientError(TransientStepError):
    """`retry_after`: seconds the provider asked to wait (its `Retry-After`), if it said."""

    def __init__(
        self, message: str, *, cost_usd: float | None = None, retry_after: float | None = None
    ) -> None:
        super().__init__(message, cost_usd=cost_usd)
        self.retry_after = retry_after


class LLMPermanentError(PermanentStepError):
    pass


class LLMTimeoutError(LLMTransientError):
    """No answer in time. The provider may still have billed the request, so the ledger keeps the estimate."""


class OutOfCreditsError(LLMTransientError):
    """The prepaid balance is exhausted. Retrying the row later may work once the owner tops up; the attempt
    is handed back and the budget gate pauses costly claims meanwhile."""

    counts_attempt = False


class Provider(Protocol):
    async def complete(
        self,
        *,
        model: str,
        instructions: str,
        messages: list[Message],
        schema: type[BaseModel],
        reasoning_effort: str | None,
        max_output_tokens: int,
    ) -> RawCompletion:
        """One request, no retries. Raise LLMTransientError / LLMPermanentError / OutOfCreditsError."""
        ...

    async def turn(
        self,
        *,
        model: str,
        instructions: str,
        items: list[Item],
        tools: list[Tool],
        tool_choice: Literal["auto", "none"],
        reasoning_effort: str | None,
        max_output_tokens: int,
        timeout_seconds: float,
    ) -> RawTurn:
        """One agent turn, no retries, at most one tool call (`parallel_tool_calls=false`). `tool_choice`
        "none" keeps the tools declared, since earlier turns hold calls to them, but lets the model call none.
        Errors as for `complete`."""
        ...

    async def embed(self, *, model: str, texts: list[str]) -> Embeddings:
        """One embeddings request for a batch, no retries; errors as for `complete`."""
        ...

    async def close(self) -> None: ...
