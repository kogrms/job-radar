"""Step 4: fit against the owner's profile (week 3).

Runs after `extract` and reads its fields (seniority, stack) beside the posting text. The profile and the
prompt are part of the input hash, so editing either re-runs the step. With `FIT_GATE` on (PR 18b) the
enqueue sends only vacancies whose current fit is high or unclear, plus a blind sample of fit-low ones;
`job-radar report fit` measures what that loses.
"""

from typing import Any

from job_radar.extract.pii import mask_pii
from job_radar.fit.prompt import (
    INSTRUCTIONS,
    PROMPT_SHA,
    PROMPT_VERSION,
    TEXT_CHARS,
    FitVerdict,
    evidence_check,
    profile_sha,
    render,
)
from job_radar.llm.client import LLM
from job_radar.llm.ledger import CallTags
from job_radar.llm.pricing import estimate_tokens, estimate_usd
from job_radar.models import StepRun, Vacancy
from job_radar.steps.base import RunContext, StepInput, StepOutcome, input_hash

TITLE_CHARS = 500


def worst_case_usd(*, model: str, max_output_tokens: int, profile: str) -> float:
    """Two attempts on one model (the retry carries the first answer and the validation error)."""
    first = estimate_tokens(INSTRUCTIONS) + estimate_tokens(profile) + TEXT_CHARS // 2 + 400
    retry = first + max_output_tokens + 200
    return estimate_usd(model, input_tokens=first, output_tokens=max_output_tokens) + estimate_usd(
        model, input_tokens=retry, output_tokens=max_output_tokens
    )


class FitStep:
    name = "fit"
    version = "v1"

    def __init__(
        self, llm: LLM, *, profile: str, model: str, reasoning_effort: str | None, max_output_tokens: int
    ) -> None:
        self.llm = llm
        self.profile = profile
        self.profile_sha = profile_sha(profile)  # the enqueue's shortcut prefers runs of this profile
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.max_output_tokens = max_output_tokens
        self.cost_estimate_usd = worst_case_usd(
            model=model, max_output_tokens=max_output_tokens, profile=profile
        )

    def build_input(self, vacancy: Vacancy, upstream: StepRun | None) -> StepInput | None:
        if upstream is None or upstream.result is None:
            return None
        fields = upstream.result.get("fields") or {}
        payload = {
            "title": vacancy.title[:TITLE_CHARS],
            "seniority": str(fields.get("seniority") or "unknown"),
            "stack": [str(s) for s in (fields.get("stack") or [])][:20],
            "text": mask_pii(vacancy.raw_text[:TEXT_CHARS]),
            "profile_sha": self.profile_sha,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "max_output_tokens": self.max_output_tokens,
            "prompt": f"{PROMPT_VERSION}:{PROMPT_SHA}",
        }
        return StepInput(payload=payload, hash=input_hash(self.name, self.version, payload))

    async def run(self, payload: dict[str, Any], ctx: RunContext) -> StepOutcome:
        tags = CallTags(purpose=self.name, step_run_id=ctx.step_run_id, vacancy_id=ctx.vacancy_id)
        message = render(
            self.profile, payload["title"], payload["seniority"], payload["stack"], payload["text"]
        )
        posting = message.split("\nBEGIN POSTING ", 1)[1]
        verdict = await self.llm.structured(
            tags=tags,
            model=payload["model"],
            prompt_version=payload["prompt"],
            instructions=INSTRUCTIONS,
            user_input=message,
            schema=FitVerdict,
            check=evidence_check(posting),
            reasoning_effort=payload["reasoning_effort"],
            max_output_tokens=payload["max_output_tokens"],
        )
        return StepOutcome(
            result={
                **verdict.value.model_dump(mode="json"),
                "model": verdict.model,
                "profile_sha": payload["profile_sha"],
                "calls": verdict.calls,
                "invalid_outputs": verdict.invalid_outputs,
            },
            cost_usd=verdict.cost_usd,
            model=verdict.model,
            prompt_version=payload["prompt"],
        )
