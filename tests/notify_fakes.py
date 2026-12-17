"""Fakes for the notification tests: Telegram on httpx.MockTransport, a clock, a decision step.

`FakeTelegram` plays one scripted action per sendMessage call (then answers ok) and keeps every message that
"arrived", so a test counts what the owner would see — including messages Telegram delivered before failing
the response. `getUpdates` keeps Telegram's offset rule: a call with `offset` drops (confirms) every pending
update below it; without one, every pending update comes back.
"""

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx

from job_radar.models import StepRun, Vacancy
from job_radar.notify.telegram import TelegramClient
from job_radar.steps.base import PermanentStepError, RunContext, StepInput, StepOutcome, input_hash

TOKEN = "123456:SECRET-test-token-do-not-log"


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    async def sleep(self, seconds: float) -> None:
        self.advance(seconds)


# Actions: "ok"; ("status", code, description, retry_after); "connect_error"; "pool_timeout";
# "read_timeout_after_delivery"; ("deliver_then_status", code); "broken_body"; "raise"; ("hang", seconds);
# ("slow", fake_clock_seconds) = delivered, but the call takes that long on the fake clock.
Action = Any


@dataclass
class FakeTelegram:
    script: list[Action] = field(default_factory=list)
    default: Action = "ok"
    arrived: list[str] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    clock: FakeClock | None = None
    next_message_id: int = 1000
    updates: list[dict[str, Any]] = field(default_factory=list)  # pending on Telegram's side
    poll_script: list[Action] = field(default_factory=list)  # per getUpdates call, then "updates"
    webhook_script: list[Action] = field(default_factory=list)  # per deleteWebhook call, then ok
    edit_script: list[Action] = field(default_factory=list)  # per editMessageText call, then Telegram's rules
    # What the owner's chat shows: message_id -> {"text", "reply_markup"}; edits change it.
    messages: dict[int, dict[str, Any]] = field(default_factory=dict)
    answers: list[dict[str, Any]] = field(default_factory=list)  # answerCallbackQuery calls
    # Every call: (method, params, httpx timeout extension).
    requests: list[tuple[str, dict[str, Any], dict[str, Any]]] = field(default_factory=list)

    def methods(self) -> list[str]:
        return [m for m, _, _ in self.requests]

    def client(self, **kwargs: Any) -> TelegramClient:
        return TelegramClient(
            TOKEN, base_url="https://telegram.test", transport=httpx.MockTransport(self._handle), **kwargs
        )

    def _ok(self, params: dict[str, Any]) -> httpx.Response:
        self.next_message_id += 1
        self.messages[self.next_message_id] = {
            "text": params["text"],
            "reply_markup": params.get("reply_markup"),
        }
        message = {
            "message_id": self.next_message_id,
            "chat": {"id": params["chat_id"]},
            "text": params["text"],
        }
        return httpx.Response(200, json={"ok": True, "result": message})

    @staticmethod
    def _error(action: Action, request: httpx.Request) -> httpx.Response:
        if action == "connect_error":
            raise httpx.ConnectError("connection refused", request=request)
        if action == "raise":
            raise RuntimeError(f"unexpected failure for {request.url}")
        _, code, description, retry_after = action
        body: dict[str, Any] = {"ok": False, "error_code": code, "description": description}
        if retry_after is not None:
            body["parameters"] = {"retry_after": retry_after}
        return httpx.Response(code, json=body)

    def _get_updates(self, request: httpx.Request, params: dict[str, Any]) -> httpx.Response:
        action = self.poll_script.pop(0) if self.poll_script else "updates"
        if action == "not_a_list":
            return httpx.Response(200, json={"ok": True, "result": {"update_id": 1}})
        if action != "updates":
            return self._error(action, request)
        offset = params.get("offset")
        if offset is not None:
            self.updates = [u for u in self.updates if u["update_id"] >= offset]
        return httpx.Response(200, json={"ok": True, "result": list(self.updates)})

    def _edit(self, request: httpx.Request, params: dict[str, Any]) -> httpx.Response:
        action = self.edit_script.pop(0) if self.edit_script else "ok"
        if action != "ok":
            return self._error(action, request)
        shown = self.messages.get(params["message_id"])
        if shown is None:
            return self._error(("status", 400, "Bad Request: message to edit not found", None), request)
        new = {"text": params["text"], "reply_markup": params.get("reply_markup")}
        if new == shown:
            description = (
                "Bad Request: message is not modified: specified new message content and reply markup"
            )
            return self._error(("status", 400, description, None), request)
        self.messages[params["message_id"]] = new
        return httpx.Response(200, json={"ok": True, "result": {"message_id": params["message_id"]}})

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        params = json.loads(request.content)
        self.urls.append(str(request.url))
        self.requests.append((method, params, dict(request.extensions.get("timeout", {}))))
        if method == "getUpdates":
            return self._get_updates(request, params)
        if method == "deleteWebhook":
            action = self.webhook_script.pop(0) if self.webhook_script else "ok"
            if action != "ok":
                return self._error(action, request)
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "editMessageText":
            return self._edit(request, params)
        if method == "answerCallbackQuery":
            answered = {a["callback_query_id"] for a in self.answers}
            self.answers.append(params)
            if params["callback_query_id"] in answered:  # Telegram takes one answer per query
                description = (
                    "Bad Request: query is too old and response timeout expired or query ID is invalid"
                )
                return self._error(("status", 400, description, None), request)
            return httpx.Response(200, json={"ok": True, "result": True})
        assert method == "sendMessage", method
        self.calls.append(params)
        action = self.script.pop(0) if self.script else self.default
        if action == "ok":
            self.arrived.append(params["text"])
            return self._ok(params)
        if action == "connect_error":
            raise httpx.ConnectError("connection refused", request=request)
        if action == "pool_timeout":
            raise httpx.PoolTimeout("no free connection", request=request)
        if action == "read_timeout_after_delivery":
            self.arrived.append(params["text"])
            self._ok(params)  # it is in the chat, with its buttons
            raise httpx.ReadTimeout("read timed out", request=request)
        if action == "broken_body":
            self.arrived.append(params["text"])
            return httpx.Response(200, content=b"<html>gateway</html>")
        if action == "raise":
            raise RuntimeError(f"unexpected failure for {request.url}")
        kind = action[0]
        if kind == "status":
            _, code, description, retry_after = action
            body: dict[str, Any] = {"ok": False, "error_code": code, "description": description}
            if retry_after is not None:
                body["parameters"] = {"retry_after": retry_after}
            return httpx.Response(code, json=body)
        if kind == "deliver_then_status":
            self.arrived.append(params["text"])
            return httpx.Response(action[1], json={"ok": False, "description": "Internal Server Error"})
        if kind == "hang":
            await asyncio.sleep(action[1])
            self.arrived.append(params["text"])
            return self._ok(params)
        if kind == "slow":
            assert self.clock is not None
            self.clock.advance(action[1])
            self.arrived.append(params["text"])
            return self._ok(params)
        raise AssertionError(f"unknown action {action!r}")


class FakeDecisionStep:
    """Stands in for `eligibility_llm`: the decision comes from `decide(location_raw)`, and locations in
    `fail_on` fail the run permanently. Bumping `version` re-runs it on unchanged content."""

    name = "eligibility_llm"
    cost_estimate_usd = 0.0

    def __init__(self, decide: Callable[[str], str], *, fail_on: frozenset[str] = frozenset()) -> None:
        self.decide = decide
        self.fail_on = fail_on
        self.version = "t1"

    def build_input(self, vacancy: Vacancy, upstream: StepRun | None) -> StepInput | None:
        if upstream is None or upstream.result is None:
            return None
        payload = {"location_raw": vacancy.location_raw, "rules": upstream.result["label"]}
        return StepInput(payload=payload, hash=input_hash(self.name, self.version, payload))

    async def run(self, payload: dict[str, Any], ctx: RunContext) -> StepOutcome:
        if payload["location_raw"] in self.fail_on:
            raise PermanentStepError("induced failure")
        decision = self.decide(payload["location_raw"])
        return StepOutcome(
            result={
                "decision": decision,
                "vetoed_by_rules": False,
                "llm": {"model": "fake", "label": decision, "reason": "fake", "evidence": None},
                "rules": {"version": "rules-v2", "label": payload["rules"], "rule": "fake", "evidence": None},
            },
            prompt_version="fake-v1",
        )


def decision_by_prefix(location: str) -> str:
    """`yes ...` → yes, `no ...` → no, anything else → unclear."""
    head = location.split(" ", 1)[0]
    return head if head in ("yes", "no") else "unclear"


class FakeRulesStep:
    """Stands in for `eligibility_rules`: always `unclear`; locations in `fail_on` fail permanently."""

    name = "eligibility_rules"
    version = "t1"
    cost_estimate_usd = 0.0

    def __init__(self, *, fail_on: frozenset[str] = frozenset()) -> None:
        self.fail_on = fail_on

    def build_input(self, vacancy: Vacancy, upstream: StepRun | None) -> StepInput | None:
        payload = {"location_raw": vacancy.location_raw}
        return StepInput(payload=payload, hash=input_hash(self.name, self.version, payload))

    async def run(self, payload: dict[str, Any], ctx: RunContext) -> StepOutcome:
        if payload["location_raw"] in self.fail_on:
            raise PermanentStepError("induced failure")
        return StepOutcome(
            result={"label": "unclear", "rule": "fake", "evidence": None}, prompt_version="r-fake"
        )


def fit_by_location(location: str) -> str:
    """`... fit:high` → high, `... fit:unclear` → unclear, anything else → low."""
    tail = location.rsplit(" ", 1)[-1]
    return tail.removeprefix("fit:") if tail in ("fit:high", "fit:unclear") else "low"


class FakeFitStep:
    """Stands in for `fit` (after the decision; the real chain has `extract` between them): the label comes
    from `judge(location_raw)`, and locations in `fail_on` fail permanently. Locations in `no_input` get no
    input, like a vacancy whose `extract` is not done. Editing `profile` changes the input, like an edited
    profile file."""

    name = "fit"
    version = "t1"
    cost_estimate_usd = 0.0

    def __init__(
        self,
        judge: Callable[[str], str] = fit_by_location,
        *,
        fail_on: frozenset[str] = frozenset(),
        no_input: frozenset[str] = frozenset(),
    ) -> None:
        self.judge = judge
        self.fail_on = fail_on
        self.no_input = no_input
        self.profile = "p1"

    @property
    def profile_sha(self) -> str:
        return self.profile

    def build_input(self, vacancy: Vacancy, upstream: StepRun | None) -> StepInput | None:
        if upstream is None or upstream.result is None or vacancy.location_raw in self.no_input:
            return None
        payload = {"location_raw": vacancy.location_raw, "profile_sha": self.profile}
        return StepInput(payload=payload, hash=input_hash(self.name, self.version, payload))

    async def run(self, payload: dict[str, Any], ctx: RunContext) -> StepOutcome:
        if payload["location_raw"] in self.fail_on:
            raise PermanentStepError("induced failure")
        label = self.judge(payload["location_raw"])
        return StepOutcome(
            result={
                "fit": label,
                "role": "frontend",
                "reason": f"fake {label}",
                "evidence": payload["location_raw"],
                "profile_sha": payload["profile_sha"],
                "model": "fake",
            },
            prompt_version="fit-fake-v1",
        )


class FakeExtractStep:
    """Stands in for `extract`, between the decision and `fit` as in the real chain: locations in `fail_on`
    fail permanently, so fit gets no input."""

    name = "extract"
    version = "t1"
    cost_estimate_usd = 0.0

    def __init__(self, *, fail_on: frozenset[str] = frozenset()) -> None:
        self.fail_on = fail_on

    def build_input(self, vacancy: Vacancy, upstream: StepRun | None) -> StepInput | None:
        if upstream is None or upstream.result is None:
            return None
        payload = {"location_raw": vacancy.location_raw}
        return StepInput(payload=payload, hash=input_hash(self.name, self.version, payload))

    async def run(self, payload: dict[str, Any], ctx: RunContext) -> StepOutcome:
        if payload["location_raw"] in self.fail_on:
            raise PermanentStepError("induced failure")
        return StepOutcome(result={"fields": {"seniority": "senior"}}, prompt_version="x-fake")
