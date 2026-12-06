"""Step 2: the eligibility LLM classifier and the decision policy (docs/specs/week-2.md, PR 8; policy and
held-out numbers in docs/decisions.md, 2026-12-04).

Runs after `eligibility_rules`; the rules' verdict arrives as the upstream run and is part of the input hash,
so a rules change re-decides. Policy: the LLM decides; when the rules give a decisive answer (`yes` / `no`)
and the LLM disagrees, the decision is `unclear` (a human looks). A seeded share of vacancies also runs a
shadow model, stored next to the primary verdict and never used for the decision; a shadow failure never
fails the step.

Input is `location_raw` only, cut at `LOCATION_CHARS` (far above any real field): that is what the frozen
prompt was measured on (the fresh held-out batch).
"""

from typing import Any

from job_radar.eligibility.llm_prompt import (
    INSTRUCTIONS,
    LOCATION_CHARS,
    PROMPT_SHA,
    PROMPT_VERSION,
    EligibilityVerdict,
    evidence_check,
    render_location,
)
from job_radar.llm.client import LLM, Structured
from job_radar.llm.ledger import CallTags
from job_radar.llm.pricing import estimate_tokens, estimate_usd
from job_radar.models import StepRun, Vacancy
from job_radar.steps.base import RunContext, StepInput, StepOutcome, input_hash
from job_radar.steps.extract_step import in_shadow_sample

DECISIVE = ("yes", "no")


def decide(llm_label: str, rules_label: str) -> tuple[str, bool]:
    """The decision policy. Returns (decision, vetoed): `vetoed` only when the veto changed the LLM's answer
    (an LLM `unclear` against decisive rules stays `unclear` and is not a veto)."""
    if rules_label in DECISIVE and llm_label != rules_label:
        return "unclear", llm_label != "unclear"
    return llm_label, False


def worst_case_usd(*, model: str, shadow_model: str | None, max_output_tokens: int) -> float:
    """Reservation per run for the budget gate: two attempts on the primary and, if a shadow is configured
    at all, two on the shadow (the claim cannot tell which vacancies are sampled)."""
    first = estimate_tokens(INSTRUCTIONS) + LOCATION_CHARS // 2 + 200
    retry = first + max_output_tokens + 200

    def two_attempts(m: str) -> float:
        return estimate_usd(m, input_tokens=first, output_tokens=max_output_tokens) + estimate_usd(
            m, input_tokens=retry, output_tokens=max_output_tokens
        )

    return two_attempts(model) + (two_attempts(shadow_model) if shadow_model else 0.0)


def _verdict(s: Structured[EligibilityVerdict]) -> dict[str, Any]:
    return {
        "model": s.model,
        **s.value.model_dump(mode="json"),
        "calls": s.calls,
        "invalid_outputs": s.invalid_outputs,
        "cost_usd": s.cost_usd,
    }


class EligibilityLLMStep:
    name = "eligibility_llm"
    # Bump to re-run on unchanged content for a reason the payload does not capture (e.g. the policy).
    version = "v1"

    def __init__(
        self,
        llm: LLM,
        *,
        model: str,
        shadow_model: str | None,
        shadow_rate: float,
        shadow_salt: str,
        reasoning_effort: str | None,
        max_output_tokens: int,
    ) -> None:
        self.llm = llm
        self.model = model
        self.shadow_model = shadow_model
        self.shadow_rate = shadow_rate if shadow_model else 0.0
        self.shadow_salt = shadow_salt
        self.reasoning_effort = reasoning_effort
        self.max_output_tokens = max_output_tokens
        self.cost_estimate_usd = worst_case_usd(
            model=model,
            shadow_model=shadow_model if shadow_rate > 0 else None,
            max_output_tokens=max_output_tokens,
        )

    def build_input(self, vacancy: Vacancy, upstream: StepRun | None) -> StepInput | None:
        if upstream is None or upstream.result is None:
            return None
        shadow = (
            self.shadow_model
            if in_shadow_sample(vacancy.id, rate=self.shadow_rate, salt=self.shadow_salt)
            else None
        )
        payload = {
            "location_raw": vacancy.location_raw[:LOCATION_CHARS],
            "location_truncated": len(vacancy.location_raw) > LOCATION_CHARS,
            "rules": {
                "input_hash": upstream.input_hash,
                "version": upstream.prompt_version,
                "label": upstream.result["label"],
                "rule": upstream.result["rule"],
                "evidence": upstream.result.get("evidence"),
            },
            "model": self.model,
            "shadow_model": shadow,
            "reasoning_effort": self.reasoning_effort,
            "max_output_tokens": self.max_output_tokens,
            "prompt": f"{PROMPT_VERSION}:{PROMPT_SHA}",
        }
        return StepInput(payload=payload, hash=input_hash(self.name, self.version, payload))

    async def _classify(
        self, payload: dict[str, Any], model: str, tags: CallTags
    ) -> Structured[EligibilityVerdict]:
        text = payload["location_raw"]
        return await self.llm.structured(
            tags=tags,
            model=model,
            prompt_version=payload["prompt"],
            instructions=INSTRUCTIONS,
            user_input=render_location(text),
            schema=EligibilityVerdict,
            check=evidence_check(text),
            reasoning_effort=payload["reasoning_effort"],
            max_output_tokens=payload["max_output_tokens"],
        )

    async def run(self, payload: dict[str, Any], ctx: RunContext) -> StepOutcome:
        tags = CallTags(purpose=self.name, step_run_id=ctx.step_run_id, vacancy_id=ctx.vacancy_id)
        primary = await self._classify(payload, payload["model"], tags)
        cost = primary.cost_usd
        decision, vetoed = decide(primary.value.label, payload["rules"]["label"])

        shadow: dict[str, Any] | None = None
        if payload["shadow_model"]:
            shadow_tags = CallTags(
                purpose=self.name, role="shadow", step_run_id=ctx.step_run_id, vacancy_id=ctx.vacancy_id
            )
            try:
                s = await self._classify(payload, payload["shadow_model"], shadow_tags)
            except Exception as exc:  # any shadow failure, ledger errors included, stays in the shadow
                cost += getattr(exc, "cost_usd", None) or 0.0
                shadow = {"model": payload["shadow_model"], "error": f"{type(exc).__name__}: {exc}"[:500]}
            else:
                cost += s.cost_usd
                shadow = _verdict(s)

        return StepOutcome(
            result={
                "decision": decision,
                "vetoed_by_rules": vetoed,
                "llm": _verdict(primary),
                "rules": payload["rules"],
                "location_truncated": payload["location_truncated"],
                "shadow": shadow,
            },
            cost_usd=cost,
            model=primary.model,
            prompt_version=payload["prompt"],
        )
