"""OpenAI Responses API provider (openai SDK 3.x; methods checked against the SDK source of 3.52.0).

`responses.create` with a strict JSON-schema text format, not `responses.parse`: parse raises on invalid
output and the usage of that (billed) answer would be lost; here the raw text comes back with its usage and
the LLM layer validates it. `store=False`: vacancy texts are not kept on the provider side.
"""

from typing import Any, Literal, cast

import httpx2
import openai
from openai import AsyncOpenAI, omit
from openai.lib import type_to_response_format_param
from openai.types.responses import (
    FunctionToolParam,
    ResponseFormatTextJSONSchemaConfigParam,
    ResponseInputItemParam,
    ResponseInputParam,
    ResponseTextConfigParam,
)
from openai.types.shared import ReasoningEffort
from openai.types.shared_params import Reasoning as Reasoning_
from pydantic import BaseModel

from job_radar.llm.provider import (
    Embeddings,
    FunctionCall,
    FunctionOutput,
    Item,
    LLMPermanentError,
    LLMTimeoutError,
    LLMTransientError,
    Message,
    OutOfCreditsError,
    RawCompletion,
    RawTurn,
    Reasoning,
    Tool,
    Usage,
)

# Error codes of an empty prepaid balance (help.openai.com, "prepaid billing"; the older name first).
_OUT_OF_CREDITS_CODES = frozenset({"insufficient_quota", "credit_balance_exhausted"})
_TRANSIENT_STATUS = frozenset({408, 409, 429})


def text_format_for(schema: type[BaseModel]) -> ResponseFormatTextJSONSchemaConfigParam:
    """The Responses `text.format` for a Pydantic model: the SDK's own strict-schema conversion."""
    fmt: Any = type_to_response_format_param(schema)
    js = fmt["json_schema"]
    return {"type": "json_schema", "name": js["name"], "schema": js["schema"], "strict": True}


def retry_after(exc: openai.APIStatusError) -> float | None:
    """The wait the provider asked for, in seconds: `retry-after-ms` or a numeric `Retry-After`; an HTTP date
    or a garbled value counts as not said."""
    headers = exc.response.headers
    for name, scale in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
        value = headers.get(name)
        if value is None:
            continue
        try:
            seconds = float(value) / scale
        except ValueError:
            continue
        if seconds >= 0:
            return seconds
    return None


def classify(exc: Exception) -> Exception:
    """Map an SDK exception to the engine's error classes. By class and structured code, never by text."""
    if isinstance(exc, openai.APIStatusError):
        if exc.code in _OUT_OF_CREDITS_CODES:
            return OutOfCreditsError(f"{exc.status_code} {exc.code}: {exc.message}")
        if exc.status_code in _TRANSIENT_STATUS or exc.status_code >= 500:
            return LLMTransientError(f"{exc.status_code}: {exc.message}", retry_after=retry_after(exc))
        return LLMPermanentError(f"{exc.status_code}: {exc.message}")
    if isinstance(exc, openai.APITimeoutError):
        return LLMTimeoutError(f"{type(exc).__name__}: {exc}")
    if isinstance(exc, openai.APIConnectionError):
        return LLMTransientError(f"{type(exc).__name__}: {exc}")
    if isinstance(exc, openai.APIResponseValidationError):
        return LLMTransientError(f"unparseable provider response: {exc}")
    return exc


def _usage(u: Any) -> Usage | None:
    if u is None:
        return None
    return Usage(
        input_tokens=u.input_tokens,
        cached_input_tokens=u.input_tokens_details.cached_tokens,
        output_tokens=u.output_tokens,
        reasoning_tokens=u.output_tokens_details.reasoning_tokens,
    )


def input_item(item: Item) -> ResponseInputItemParam:
    """An item of an earlier turn as Responses input."""
    if isinstance(item, Message):
        return {"role": item.role, "content": item.content}
    if isinstance(item, FunctionCall):
        return {
            "type": "function_call",
            "call_id": item.call_id,
            "name": item.name,
            "arguments": item.arguments,
        }
    if isinstance(item, FunctionOutput):
        return {"type": "function_call_output", "call_id": item.call_id, "output": item.output}
    return {
        "type": "reasoning",
        "id": item.id,
        "summary": [{"type": "summary_text", "text": t} for t in item.summary],
        "encrypted_content": item.encrypted_content,
    }


class OpenAIProvider:
    def __init__(
        self, api_key: str, *, timeout_seconds: float, http_client: httpx2.AsyncClient | None = None
    ) -> None:
        self._client = AsyncOpenAI(
            api_key=api_key, max_retries=0, timeout=timeout_seconds, http_client=http_client
        )

    async def close(self) -> None:
        await self._client.close()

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
        inputs: ResponseInputParam = [{"role": m.role, "content": m.content} for m in messages]
        text: ResponseTextConfigParam = {"format": text_format_for(schema)}
        reasoning: Reasoning_ | None = (
            {"effort": cast(ReasoningEffort, reasoning_effort)} if reasoning_effort is not None else None
        )
        try:
            response = await self._client.responses.create(
                model=model,
                instructions=instructions,
                input=inputs,
                text=text,
                max_output_tokens=max_output_tokens,
                store=False,
                reasoning=reasoning if reasoning is not None else omit,
            )
        except openai.OpenAIError as exc:
            raise classify(exc) from exc

        refusal = None
        for item in response.output:
            if item.type == "message":
                for content in item.content:
                    if content.type == "refusal":
                        refusal = content.refusal
        incomplete: str | None = None
        if response.status == "incomplete":
            reason = response.incomplete_details.reason if response.incomplete_details else None
            incomplete = reason or "unknown"
        elif response.status == "failed":
            # Generation failed server-side; whatever usage it reports is billed, so it goes through the
            # invalid-output path (ledger cost, one corrective retry) rather than a cost-free transient error.
            incomplete = f"failed: {response.error.message if response.error else 'no detail'}"
        usage = _usage(response.usage)
        return RawCompletion(
            text=response.output_text,
            refusal=refusal,
            incomplete=incomplete,
            usage=usage,
            response_model=response.model,
            request_id=response._request_id,
        )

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
        """`store=False` and `include=["reasoning.encrypted_content"]`: the provider keeps nothing, and the
        reasoning comes back encrypted so the next turn can carry it."""
        tool_params: list[FunctionToolParam] = [
            {
                "type": "function",
                "name": t.name,
                "description": t.description,
                "parameters": t.parameters,
                "strict": True,
            }
            for t in tools
        ]
        reasoning: Reasoning_ | None = (
            {"effort": cast(ReasoningEffort, reasoning_effort)} if reasoning_effort is not None else None
        )
        try:
            response = await self._client.responses.create(
                model=model,
                instructions=instructions,
                input=[input_item(i) for i in items],
                tools=tool_params if tool_params else omit,
                tool_choice=tool_choice if tool_params else omit,
                parallel_tool_calls=False if tool_params else omit,
                include=["reasoning.encrypted_content"],
                max_output_tokens=max_output_tokens,
                store=False,
                reasoning=reasoning if reasoning is not None else omit,
                timeout=timeout_seconds,
            )
        except openai.OpenAIError as exc:
            raise classify(exc) from exc
        output: list[Item] = []
        calls: list[FunctionCall] = []
        refusal = None
        texts: list[str] = []
        for item in response.output:
            if item.type == "reasoning":
                output.append(Reasoning(item.id, item.encrypted_content, tuple(s.text for s in item.summary)))
            elif item.type == "function_call":
                call = FunctionCall(item.call_id, item.name, item.arguments)
                output.append(call)
                calls.append(call)
            elif item.type == "message":
                parts = []
                for content in item.content:
                    if content.type == "refusal":
                        refusal = content.refusal
                    elif content.type == "output_text":
                        parts.append(content.text)
                if parts:
                    output.append(Message("assistant", "".join(parts)))
                    texts.append("".join(parts))
        incomplete: str | None = None
        if response.status == "incomplete":
            reason = response.incomplete_details.reason if response.incomplete_details else None
            incomplete = reason or "unknown"
        elif response.status == "failed":
            incomplete = f"failed: {response.error.message if response.error else 'no detail'}"
        return RawTurn(
            text="".join(texts),
            output=tuple(output),
            tool_calls=tuple(calls),
            refusal=refusal,
            incomplete=incomplete,
            usage=_usage(response.usage),
            response_model=response.model,
            request_id=response._request_id,
        )

    async def embed(self, *, model: str, texts: list[str]) -> Embeddings:
        # Embedding inputs have no `store` flag: they are kept under the provider's default retention
        # (docs/specs/week-4.md, owner's answer 4). The index masks emails, phones and handles before this.
        try:
            response = await self._client.embeddings.create(model=model, input=texts, encoding_format="float")
        except openai.OpenAIError as exc:
            raise classify(exc) from exc
        data = sorted(response.data, key=lambda d: d.index)
        if len(data) != len(texts):
            raise LLMTransientError(f"embeddings: {len(data)} vectors for {len(texts)} inputs")
        return Embeddings(
            vectors=[list(d.embedding) for d in data],
            input_tokens=response.usage.prompt_tokens,
            response_model=response.model,
            request_id=response._request_id,
        )
