"""The production step chain, in execution order: eligibility_rules → eligibility_llm → extract → fit.

`CHAIN` is the LLM-free part (always runs). `build_chain` appends the LLM steps when an API key is configured;
`STEP_NAMES` lists every step the CLI may address, whether or not this process can run it.
"""

from langfuse import Langfuse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from job_radar.config import Settings
from job_radar.llm.client import LLM
from job_radar.llm.ledger import Ledger
from job_radar.llm.openai_provider import OpenAIProvider
from job_radar.llm.tracing import LangfuseTracer, NullTracer, Tracer
from job_radar.steps.base import Step
from job_radar.steps.eligibility_llm_step import EligibilityLLMStep
from job_radar.steps.eligibility_llm_step import worst_case_usd as eligibility_worst_case_usd
from job_radar.steps.eligibility_rules_step import EligibilityRulesStep
from job_radar.steps.extract_step import ExtractStep
from job_radar.steps.extract_step import worst_case_usd as extract_worst_case_usd
from job_radar.steps.fit_step import FitStep
from job_radar.steps.fit_step import worst_case_usd as fit_worst_case_usd

CHAIN: list[Step] = [EligibilityRulesStep()]
STEP_NAMES = ("eligibility_rules", "eligibility_llm", "extract", "fit")
# The backfill preview has no profile at hand: it prices fit for a profile of this size
# (the real one is ~1.6k characters).
PREVIEW_PROFILE = "x" * 4000


def make_tracer(settings: Settings) -> Tracer:
    if not (settings.langfuse_public_key and settings.langfuse_secret_key):
        return NullTracer()
    return LangfuseTracer(
        Langfuse(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key.get_secret_value(),
            base_url=settings.langfuse_base_url,
        )
    )


def make_llm(settings: Settings, sessionmaker: async_sessionmaker[AsyncSession]) -> LLM | None:
    if settings.openai_api_key is None:
        return None
    provider = OpenAIProvider(
        settings.openai_api_key.get_secret_value(), timeout_seconds=settings.llm_timeout_seconds
    )
    return LLM(provider, Ledger(sessionmaker), make_tracer(settings))


def make_extract_step(settings: Settings, llm: LLM) -> ExtractStep:
    return ExtractStep(
        llm,
        model=settings.extract_model,
        shadow_model=settings.extract_shadow_model,
        shadow_rate=settings.extract_shadow_rate,
        shadow_salt=settings.extract_shadow_salt,
        reasoning_effort=settings.extract_reasoning_effort,
        max_output_tokens=settings.extract_max_output_tokens,
        max_text_chars=settings.extract_max_text_chars,
    )


def make_eligibility_llm_step(settings: Settings, llm: LLM) -> EligibilityLLMStep:
    return EligibilityLLMStep(
        llm,
        model=settings.eligibility_model,
        shadow_model=settings.eligibility_shadow_model,
        shadow_rate=settings.eligibility_shadow_rate,
        shadow_salt=settings.eligibility_shadow_salt,
        reasoning_effort=settings.eligibility_reasoning_effort,
        max_output_tokens=settings.eligibility_max_output_tokens,
    )


def read_profile(settings: Settings) -> str | None:
    """The owner's profile text, or None when no file is configured or it is missing or empty."""
    path = settings.profile_file
    if path is None or not path.is_file():
        return None
    text = path.read_text(encoding="utf-8").strip()
    return text or None


def make_fit_step(settings: Settings, llm: LLM, profile: str) -> FitStep:
    return FitStep(
        llm,
        profile=profile,
        model=settings.fit_model,
        reasoning_effort=settings.fit_reasoning_effort,
        max_output_tokens=settings.fit_max_output_tokens,
    )


def build_chain(settings: Settings, llm: LLM | None) -> list[Step]:
    """The eligibility decision comes before extract: an extract failure must not hold up the decision,
    and the LLM step needs the rules' run as its upstream (the veto)."""
    chain = list(CHAIN)
    if llm is not None:
        chain.append(make_eligibility_llm_step(settings, llm))
        chain.append(make_extract_step(settings, llm))
        profile = read_profile(settings)
        if profile is not None:
            chain.append(make_fit_step(settings, llm, profile))
    return chain


def llm_worst_case_per_vacancy_usd(settings: Settings) -> float:
    """What one vacancy can cost across the LLM steps at worst; the same numbers the budget gate reserves.
    Needs no API key (the backfill preview runs without one)."""
    return (
        eligibility_worst_case_usd(
            model=settings.eligibility_model,
            shadow_model=settings.eligibility_shadow_model if settings.eligibility_shadow_rate > 0 else None,
            max_output_tokens=settings.eligibility_max_output_tokens,
        )
        + extract_worst_case_usd(
            model=settings.extract_model,
            shadow_model=settings.extract_shadow_model if settings.extract_shadow_rate > 0 else None,
            max_output_tokens=settings.extract_max_output_tokens,
            max_text_chars=settings.extract_max_text_chars,
        )
        + fit_worst_case_usd(
            model=settings.fit_model,
            max_output_tokens=settings.fit_max_output_tokens,
            profile=PREVIEW_PROFILE,
        )
    )
