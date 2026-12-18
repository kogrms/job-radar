"""The OpenAI provider against canned HTTP responses (httpx2.MockTransport): the request we send, how the
answer is read, and how errors are classified. No network, no retries."""

import json
from typing import Any

import httpx2
import pytest

from job_radar.extract.schema import VacancyFields
from job_radar.llm.openai_provider import OpenAIProvider, text_format_for
from job_radar.llm.provider import (
    LLMPermanentError,
    LLMTimeoutError,
    LLMTransientError,
    Message,
    OutOfCreditsError,
)
from tests.llm_fakes import fields


def response_json(
    *, status: str = "completed", content: list[dict[str, Any]] | None = None, **extra: Any
) -> dict[str, Any]:
    body = {
        "id": "resp_1",
        "object": "response",
        "created_at": 1,
        "status": status,
        "model": "gpt-6-luna-2026-05-18",
        "output": [
            {"type": "reasoning", "id": "rs_1", "summary": []},
            {
                "type": "message",
                "id": "msg_1",
                "role": "assistant",
                "status": "completed",
                "content": content
                if content is not None
                else [{"type": "output_text", "text": json.dumps(fields()), "annotations": []}],
            },
        ],
        "usage": {
            "input_tokens": 1200,
            "input_tokens_details": {"cached_tokens": 200, "cache_write_tokens": 0},
            "output_tokens": 300,
            "output_tokens_details": {"reasoning_tokens": 100},
            "total_tokens": 1500,
        },
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
    }
    return {**body, **extra}


class Recorder:
    def __init__(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
        self.status, self.body, self.headers = status, body, headers or {}
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if isinstance(self.body, Exception):
            raise self.body
        return httpx2.Response(self.status, json=self.body, headers=self.headers)


def provider(handler: Recorder) -> OpenAIProvider:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return OpenAIProvider("sk-test", timeout_seconds=5, http_client=client)


async def complete(p: OpenAIProvider) -> Any:
    return await p.complete(
        model="gpt-6-luna",
        instructions="extract",
        messages=[Message("user", "posting")],
        schema=VacancyFields,
        reasoning_effort="low",
        max_output_tokens=4000,
    )


async def test_request_shape_and_answer_reading() -> None:
    handler = Recorder(200, response_json(), {"x-request-id": "req_abc"})
    raw = await complete(provider(handler))
    (req,) = handler.requests
    assert req.url.path.endswith("/responses")
    sent = json.loads(req.content)
    assert sent["store"] is False and sent["model"] == "gpt-6-luna"
    assert sent["reasoning"] == {"effort": "low"} and sent["max_output_tokens"] == 4000
    fmt = sent["text"]["format"]
    assert (fmt["type"], fmt["strict"]) == ("json_schema", True)
    assert fmt["schema"]["additionalProperties"] is False
    assert set(fmt["schema"]["required"]) == set(VacancyFields.model_fields)
    assert VacancyFields.model_validate_json(raw.text).title == "Backend Engineer"
    assert (raw.refusal, raw.incomplete, raw.request_id) == (None, None, "req_abc")
    assert raw.response_model == "gpt-6-luna-2026-05-18"
    assert raw.usage is not None
    assert (raw.usage.input_tokens, raw.usage.cached_input_tokens) == (1200, 200)
    assert (raw.usage.output_tokens, raw.usage.reasoning_tokens) == (300, 100)


async def test_refusal_and_truncation_are_reported() -> None:
    refused = await complete(
        provider(Recorder(200, response_json(content=[{"type": "refusal", "refusal": "no"}])))
    )
    assert (refused.refusal, refused.text) == ("no", "")
    cut = await complete(
        provider(
            Recorder(
                200,
                response_json(status="incomplete", incomplete_details={"reason": "max_output_tokens"}),
            )
        )
    )
    assert cut.incomplete == "max_output_tokens"


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (429, "insufficient_quota", OutOfCreditsError),
        (429, "credit_balance_exhausted", OutOfCreditsError),
        (429, "rate_limit_exceeded", LLMTransientError),
        (408, None, LLMTransientError),
        (409, None, LLMTransientError),
        (500, None, LLMTransientError),
        (503, None, LLMTransientError),
        (400, "invalid_request_error", LLMPermanentError),
        (401, "invalid_api_key", LLMPermanentError),
        (404, "model_not_found", LLMPermanentError),
    ],
)
async def test_errors_are_classified_and_never_retried(status: int, code: str | None, expected: type) -> None:
    handler = Recorder(status, {"error": {"message": "boom", "type": "x", "code": code, "param": None}})
    with pytest.raises(expected) as err:
        await complete(provider(handler))
    if expected is LLMTransientError:
        assert not isinstance(err.value, OutOfCreditsError)
    assert len(handler.requests) == 1  # max_retries=0: the engine is the only retry layer


async def test_connection_failure_is_transient() -> None:
    handler = Recorder(0, httpx2.ConnectError("refused"))
    with pytest.raises(LLMTransientError):
        await complete(provider(handler))
    assert len(handler.requests) == 1


def test_text_format_is_the_sdk_strict_schema() -> None:
    fmt = text_format_for(VacancyFields)
    assert fmt["name"] == "VacancyFields" and fmt["strict"] is True


async def test_a_failed_response_is_reported_with_its_usage() -> None:
    body = response_json(status="failed", error={"code": "server_error", "message": "model crashed"})
    raw = await complete(provider(Recorder(200, body)))
    assert raw.incomplete is not None and "model crashed" in raw.incomplete
    assert raw.usage is not None and raw.usage.input_tokens == 1200


async def test_a_timeout_is_its_own_class() -> None:
    handler = Recorder(0, httpx2.ReadTimeout("slow"))
    with pytest.raises(LLMTimeoutError):
        await complete(provider(handler))


# -- embeddings (docs/specs/week-4.md, PR 19a) ------------------------------------------------------------


def embeddings_json(order: list[int], dim: int = 3) -> dict[str, Any]:
    return {
        "object": "list",
        "model": "text-embedding-3-small",
        "data": [{"object": "embedding", "index": i, "embedding": [float(i)] * dim} for i in order],
        "usage": {"prompt_tokens": 42, "total_tokens": 42},
    }


async def test_embeddings_request_and_answer_in_input_order() -> None:
    handler = Recorder(200, embeddings_json([1, 0]))
    got = await provider(handler).embed(model="text-embedding-3-small", texts=["a", "b"])
    sent = json.loads(handler.requests[0].content)
    assert sent == {"model": "text-embedding-3-small", "input": ["a", "b"], "encoding_format": "float"}
    assert handler.requests[0].url.path.endswith("/embeddings")
    assert got.vectors == [[0.0, 0.0, 0.0], [1.0, 1.0, 1.0]]  # sorted by index, not by arrival
    assert (got.input_tokens, got.response_model) == (42, "text-embedding-3-small")


async def test_a_short_embeddings_answer_is_transient() -> None:
    with pytest.raises(LLMTransientError, match="1 vectors for 2 inputs"):
        await provider(Recorder(200, embeddings_json([0]))).embed(
            model="text-embedding-3-small", texts=["a", "b"]
        )


async def test_embedding_errors_are_classified_like_completions() -> None:
    quota = {"error": {"message": "boom", "type": "x", "code": "insufficient_quota", "param": None}}
    with pytest.raises(OutOfCreditsError):
        await provider(Recorder(429, quota)).embed(model="text-embedding-3-small", texts=["a"])
    bad = {"error": {"message": "boom", "type": "x", "code": "invalid_request_error", "param": None}}
    with pytest.raises(LLMPermanentError):
        await provider(Recorder(400, bad)).embed(model="text-embedding-3-small", texts=["a"])


# -- agent turns (docs/specs/week-4.md, PR 19c) -------------------------------------------------------------


def tool_turn_json(**extra: Any) -> dict[str, Any]:
    return response_json(
        output=[
            {
                "type": "reasoning",
                "id": "rs_9",
                "summary": [{"type": "summary_text", "text": "plan"}],
                "encrypted_content": "ENC==",
            },
            {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_7",
                "name": "search_evidence",
                "arguments": '{"query": "react"}',
                "status": "completed",
            },
        ],
        **extra,
    )


async def turn(p: OpenAIProvider, *, tools: bool = True, tool_choice: str = "auto") -> Any:
    from job_radar.letters.prompt import SEARCH_TOOL
    from job_radar.llm.provider import FunctionCall, FunctionOutput, Reasoning

    return await p.turn(
        model="gpt-6-luna",
        instructions="write",
        items=[
            Message("user", "vacancy"),
            Reasoning("rs_1", "OLD==", ("earlier",)),
            FunctionCall("call_1", "search_evidence", '{"query": "python"}'),
            FunctionOutput("call_1", "<results/>"),
            Message("assistant", "draft"),
        ],
        tools=[SEARCH_TOOL] if tools else [],
        tool_choice=tool_choice,  # type: ignore[arg-type]
        reasoning_effort="medium",
        max_output_tokens=4000,
        timeout_seconds=7,
    )


async def test_an_agent_turn_sends_every_item_back_and_reads_the_call() -> None:
    handler = Recorder(200, tool_turn_json(), {"x-request-id": "req_t"})
    raw = await turn(provider(handler))
    sent = json.loads(handler.requests[0].content)
    assert sent["store"] is False and sent["include"] == ["reasoning.encrypted_content"]
    assert sent["parallel_tool_calls"] is False and sent["tool_choice"] == "auto"
    (tool,) = sent["tools"]
    assert (tool["type"], tool["name"], tool["strict"]) == ("function", "search_evidence", True)
    assert tool["parameters"]["additionalProperties"] is False
    assert sent["input"] == [
        {"role": "user", "content": "vacancy"},
        {
            "type": "reasoning",
            "id": "rs_1",
            "summary": [{"type": "summary_text", "text": "earlier"}],
            "encrypted_content": "OLD==",
        },
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "search_evidence",
            "arguments": '{"query": "python"}',
        },
        {"type": "function_call_output", "call_id": "call_1", "output": "<results/>"},
        {"role": "assistant", "content": "draft"},
    ]
    from job_radar.llm.provider import FunctionCall, Reasoning

    call = FunctionCall("call_7", "search_evidence", '{"query": "react"}')
    assert raw.tool_calls == (call,) and raw.text == ""
    assert raw.output == (Reasoning("rs_9", "ENC==", ("plan",)), call)
    assert raw.request_id == "req_t" and raw.usage is not None and raw.usage.input_tokens == 1200


async def test_tools_can_be_switched_off_without_dropping_their_declaration() -> None:
    handler = Recorder(
        200, response_json(content=[{"type": "output_text", "text": "Line.", "annotations": []}])
    )
    raw = await turn(provider(handler), tool_choice="none")
    sent = json.loads(handler.requests[0].content)
    assert sent["tool_choice"] == "none" and sent["tools"]  # earlier calls still name the tool
    from job_radar.llm.provider import Message as Msg

    assert raw.text == "Line." and raw.output[-1] == Msg("assistant", "Line.") and raw.tool_calls == ()
    bare = Recorder(200, response_json(content=[{"type": "output_text", "text": "x", "annotations": []}]))
    await turn(provider(bare), tools=False)
    sent = json.loads(bare.requests[0].content)
    assert "tools" not in sent and "tool_choice" not in sent and "parallel_tool_calls" not in sent


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"retry-after": "7"}, 7.0),
        ({"retry-after-ms": "1500"}, 1.5),
        ({"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}, None),
        ({}, None),
    ],
)
async def test_a_429_carries_the_providers_retry_after(
    headers: dict[str, str], expected: float | None
) -> None:
    handler = Recorder(
        429, {"error": {"message": "slow down", "type": "x", "code": "rate_limit_exceeded"}}, headers
    )
    with pytest.raises(LLMTransientError) as err:
        await turn(provider(handler))
    assert err.value.retry_after == expected


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        (
            {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
            "max_output_tokens",
        ),
        ({"status": "failed", "error": {"code": "server_error", "message": "boom"}}, "failed: boom"),
    ],
)
async def test_a_cut_or_failed_turn_is_reported(extra: dict[str, Any], expected: str) -> None:
    raw = await turn(provider(Recorder(200, tool_turn_json(**extra))))
    assert raw.incomplete == expected
