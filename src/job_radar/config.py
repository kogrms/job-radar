"""Settings from environment variables (and `.env` for local runs)."""

from datetime import datetime
from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", env_ignore_empty=True
    )  # "X=" means unset

    database_url: str = "postgresql+asyncpg://job_radar:job_radar@localhost:5433/job_radar"
    redis_url: str = "redis://localhost:6380/0"

    langfuse_base_url: str = "http://localhost:3000"
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None

    # Step pipeline (docs/specs/week-2.md, PR 6). Lease: how long a claimed run may go without a heartbeat
    # before another drain reclaims it; recovery after kill -9 is ~1 lease + 1 drain interval.
    step_lease_seconds: int = 60
    drain_batch_size: int = 10
    # Drains running at once. A drain outlives the 1-minute cron only when the host froze (sleep); after a
    # wake-up arq would start up to 10 at once (decisions.md 2026-12-08).
    drain_concurrency: int = 3
    step_attempt_cap: int = 5
    step_hard_timeout_seconds: float = 300
    step_backoff_base_seconds: float = 30

    # LLM (docs/specs/week-2.md, PR 7; models and prices in decisions.md 2026-11-17). Without a key the
    # worker runs the LLM-free chain only. The daily cap is checked at claim time against the call ledger
    # (UTC day, eval runs included); the prepaid balance on the provider side is the hard cap above it.
    openai_api_key: SecretStr | None = None
    llm_timeout_seconds: float = 60  # per request; 4 requests per run (2 primary + 2 shadow) < hard timeout
    llm_daily_cap_usd: float = 2.0
    llm_out_of_credits_pause_seconds: float = 3600
    extract_model: str = "gpt-6-luna"
    extract_shadow_model: str | None = "gpt-6.1-sol"
    extract_shadow_rate: float = 0.10
    extract_shadow_salt: str = "extract-shadow-v1"
    extract_reasoning_effort: str | None = "low"
    extract_max_output_tokens: int = 4000
    extract_max_text_chars: int = 40000
    # Eligibility LLM (PR 8; held-out numbers and the policy in decisions.md 2026-12-04). The prompt is
    # frozen: its sha is in the step input, so editing it re-runs the step. A model change is a new
    # measurement, not a config tweak.
    eligibility_model: str = "gpt-6-luna"
    eligibility_shadow_model: str | None = "gpt-6.1-sol"
    eligibility_shadow_rate: float = 0.10
    eligibility_shadow_salt: str = "eligibility-shadow-v1"
    eligibility_reasoning_effort: str | None = "low"
    eligibility_max_output_tokens: int = 2000  # as in the held-out eval

    # Telegram notifications (docs/specs/week-2.md, PR 9). The crons send nothing unless the token, the owner
    # id and NOTIFY_SINCE are all set and the chain has eligibility_llm. NOTIFY_SINCE: only vacancies first
    # seen at or after it are notified; lowering it later releases older ones as `backlog`.
    telegram_bot_token: SecretStr | None = None
    telegram_owner_id: int | None = None
    telegram_api_base: str = "https://api.telegram.org"
    notify_since: datetime | None = None

    # Fit against the owner's profile (week 3). Without a profile file the step is left out of the chain. The
    # profile is private: compose mounts only this one file.
    profile_file: Path | None = None
    # The fit gate (docs/specs/week-3.md, PR 18b): the bot gets only vacancies whose current fit is high or
    # unclear, plus a blind sample of fit-low ones. With the gate on and no fit step (no profile), nothing new
    # is sent and the summary says why. false is the rollback: the policy before the gate.
    fit_gate: bool = True
    fit_model: str = "gpt-6-luna"
    fit_reasoning_effort: str | None = "low"
    fit_max_output_tokens: int = 1000

    # RAG index (docs/specs/week-4.md, PR 19a). The sources file is private (roots, globs, the owner's
    # handles); indexing runs on the host, so no container gets it. Nothing is indexed without it.
    rag_sources_file: Path | None = None
    rag_embed_model: str = "text-embedding-3-small"
    # Retrieval (PR 19b): the row `rag eval` chose on 2026-12-17 (decisions.md); rerank costs one gpt-6-luna
    # call per search. The eval set is private (questions and gold quotes from the owner's sources).
    rag_strategy: str = "structure"
    rag_method: str = "hybrid+rerank"
    rag_rerank_model: str = "gpt-6-luna"
    rag_eval_file: Path | None = None
    # The letter agent (PR 19c). LETTER_MODEL is interim until the letter eval (19d) chooses. The owner's own
    # letter rules are a private file; without it the agent uses only the generic rules in the repo prompt.
    letter_model: str = "gpt-6-luna"
    letter_reasoning_effort: str | None = "medium"
    letter_max_output_tokens: int = 4000  # per turn; a turn cut off is retried once at double
    letter_timeout_seconds: float = 180  # per turn attempt: a reasoning turn can outlast LLM_TIMEOUT_SECONDS
    letter_rules_file: Path | None = None
    # The letter eval (PR 19d): both letter models on a frozen list of vacancies, every line judged by sol.
    # The dir is private: the list, the slots, the labels, the sheets and the per-letter results. The
    # applications dir only serves the list: a vacancy whose company has a folder there is left out.
    letter_eval_dir: Path | None = None
    letter_eval_models: tuple[str, str] = ("gpt-6-luna", "gpt-6.1-sol")
    letter_judge_model: str = "gpt-6.1-sol"
    letter_applications_dir: Path | None = None
    # The eval's relevance judge labels every returned chunk; the check judge only the owner's blind sample.
    rag_judge_model: str = "gpt-6-luna"
    rag_judge_check_model: str = "gpt-6.1-sol"

    # Private data (past decisions, vacancy texts, labels). Never copied into the repo; unset in CI.
    private_dir: Path | None = None
    # Boards to poll (YAML, see examples/boards.yml). Personal, so it lives in the private dir.
    boards_file: Path | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
