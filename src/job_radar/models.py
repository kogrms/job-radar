"""Database schema. Migrations are generated from this metadata (alembic revision --autogenerate)."""

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    cast,
    func,
    text,
    type_coerce,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import UserDefinedType

SOURCES = ("ashby", "greenhouse", "lever", "workable", "himalayas")
EVENT_KINDS = ("opened", "changed", "closed", "reopened")
STEP_STATUSES = ("pending", "running", "done", "failed", "waiting_human", "skipped")
ERROR_CLASSES = ("transient", "permanent", "exhausted")
SKIP_REASONS = ("closed", "superseded", "baseline", "budget")
LLM_CALL_OUTCOMES = (
    "started",  # written before the request: a worker killed mid-call leaves its estimate counted as spend
    "ok",
    "invalid",  # answered, but the output failed the schema or a step check (billed all the same)
    "refusal",
    "transient_error",
    "permanent_error",
    "out_of_credits",  # the provider says the prepaid balance is empty: the budget gate pauses LLM steps
    "incomplete",  # an agent turn cut off at max_output_tokens (retried once with the limit doubled)
    "cancelled",  # cancelled mid-request (Ctrl-C, a step's hard timeout): the row keeps its estimate as cost
)
LLM_CALL_ROLES = ("primary", "shadow")
NOTIFICATION_KINDS = ("filtered", "sample", "fit_sample", "summary")
FIT_LABELS = ("high", "low", "unclear")
NOTIFICATION_STATUSES = ("queued", "sending", "sent", "unknown", "failed", "cancelled_closed")
SEND_STATUSES = ("sending", "delivered", "rejected", "unknown")
DECISION_ACTIONS = ("apply", "skip", "reason", "why")
SKIP_REASONS_HUMAN = ("location", "stack", "seniority", "company", "other")


RAG_STRATEGIES = ("fixed", "structure")
LETTER_RUN_STATUSES = ("running", "done", "invalid", "failed", "cancelled")
# Why a run failed (docs/specs/week-4.md, PR 19c, "Status transitions").
LETTER_ERROR_CLASSES = (
    "provider_error",  # a permanent provider error
    "refusal",
    "out_of_credits",
    "daily_cap",
    "retries_exhausted",  # transient errors (429, 5xx, timeouts) on every attempt of a turn
    "truncated",  # a turn cut off twice, the second time at double the limit
    "ledger",  # the ledger could not be written
    "interrupted",  # no heartbeat for 10 minutes: set by the sweep
    "internal",  # an unexpected error (a bug, a database error): recorded, then raised
)


class Base(DeclarativeBase):
    pass


class Vector(UserDefinedType[list[float]]):
    """pgvector's `vector` with no fixed dimension (docs/specs/week-4.md, PR 19a: the model can change
    without a migration). Values travel as pgvector's text form, cast on the server, so asyncpg needs no
    codec."""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        return "vector"

    def bind_expression(self, bindvalue: Any) -> ColumnElement[Any]:
        return cast(cast(bindvalue, Text), self)

    def column_expression(self, colexpr: Any) -> ColumnElement[Any]:
        # Read as text, typed as Vector again so `result_processor` turns it back into floats.
        return type_coerce(cast(colexpr, Text), self)

    def bind_processor(self, dialect: Any) -> Any:
        def process(value: list[float] | None) -> str | None:
            return None if value is None else "[" + ",".join(repr(float(x)) for x in value) + "]"

        return process

    def result_processor(self, dialect: Any, coltype: Any) -> Any:
        def process(value: str | None) -> list[float] | None:
            if value is None:
                return None
            body = value.strip("[]")
            return [float(x) for x in body.split(",")] if body else []

        return process


class Board(Base):
    """One job board on one ATS. Its row lock serializes concurrent fetches of the same board."""

    __tablename__ = "boards"
    __table_args__ = (
        UniqueConstraint("source", "org"),
        CheckConstraint(f"source IN {SOURCES!r}", name="source_known"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(String(32))
    org: Mapped[str] = mapped_column(String(200))
    # Fetches older than this are stale (e.g. a retried job finishing late) and are ignored.
    last_fetch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # True after a complete fetch returned zero postings. Closing the whole board needs two such fetches in a
    # row (ATS incidents produce one-off empty listings; decisions.md 2026-11-16).
    last_complete_empty: Mapped[bool] = mapped_column(default=False, server_default="false")


class Vacancy(Base):
    """A posting identified by its canonical id: (board = source + org, source_job_id)."""

    __tablename__ = "vacancies"
    __table_args__ = (
        UniqueConstraint("board_id", "source_job_id"),
        Index("ix_vacancies_dedup_key", "dedup_key"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    board_id: Mapped[int] = mapped_column(ForeignKey("boards.id"))
    source_job_id: Mapped[str] = mapped_column(String(200))
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    company: Mapped[str] = mapped_column(Text)
    location_raw: Mapped[str] = mapped_column(Text)
    raw_text: Mapped[str] = mapped_column(Text)
    raw_payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    content_hash: Mapped[str] = mapped_column(String(64))
    dedup_key: Mapped[str] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StepRun(Base):
    """One attempt-set of one pipeline step on one input of one vacancy (docs/specs/week-2.md, PR 6).

    The unique key (vacancy_id, step, input_hash) makes creation idempotent: the reconcile inserts missing
    rows with ON CONFLICT DO NOTHING. CHECKs enforce "an error is not a result". `claim_token` fences
    commits: a worker that lost its lease writes nothing. On `pending` rows `lease_until` doubles as
    retry-backoff-until.
    """

    __tablename__ = "step_runs"
    __table_args__ = (
        UniqueConstraint("vacancy_id", "step", "input_hash"),
        CheckConstraint(f"status IN {STEP_STATUSES!r}", name="status_known"),
        CheckConstraint(f"error_class IS NULL OR error_class IN {ERROR_CLASSES!r}", name="error_class_known"),
        CheckConstraint(f"skip_reason IS NULL OR skip_reason IN {SKIP_REASONS!r}", name="skip_reason_known"),
        CheckConstraint(
            "status != 'done' OR (result IS NOT NULL AND error_class IS NULL AND error_message IS NULL)",
            name="done_has_result_no_error",
        ),
        CheckConstraint(
            "status != 'failed' OR (result IS NULL AND error_class IS NOT NULL)",
            name="failed_has_error_no_result",
        ),
        CheckConstraint("status != 'skipped' OR skip_reason IS NOT NULL", name="skipped_has_reason"),
        # The claim query scans only claimable rows; done/failed/skipped stay out of the index.
        Index(
            "ix_step_runs_claim",
            "status",
            "lease_until",
            postgresql_where=text("status IN ('pending', 'running')"),
        ),
        Index("ix_step_runs_vacancy_step", "vacancy_id", "step"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    vacancy_id: Mapped[int] = mapped_column(ForeignKey("vacancies.id"))
    step: Mapped[str] = mapped_column(String(32))
    input_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="pending")
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error_class: Mapped[str | None] = mapped_column(String(16))
    error_message: Mapped[str | None] = mapped_column(Text)
    skip_reason: Mapped[str | None] = mapped_column(String(16))
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    claim_token: Mapped[str | None] = mapped_column(String(36))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cost_usd: Mapped[float | None] = mapped_column(Numeric(10, 6, asdecimal=False))
    latency_ms: Mapped[int | None] = mapped_column()
    model: Mapped[str | None] = mapped_column(String(64))
    prompt_version: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class VacancyEvent(Base):
    __tablename__ = "vacancy_events"
    __table_args__ = (
        CheckConstraint(f"kind IN {EVENT_KINDS!r}", name="kind_known"),
        Index("ix_vacancy_events_vacancy_at", "vacancy_id", "at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    vacancy_id: Mapped[int] = mapped_column(ForeignKey("vacancies.id"))
    kind: Mapped[str] = mapped_column(String(16))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    content_hash: Mapped[str] = mapped_column(String(64))


class LLMCall(Base):
    """Ledger of every LLM request (docs/specs/week-2.md, PR 7) and the source of truth for spend.

    A row is inserted (own transaction) before the request with the estimated cost and updated with the real
    usage after it, so spend survives fenced-off results, failed runs and a worker killed mid-call. The daily
    budget gate sums `cost_usd` over today's rows. Eval scripts write here too (`step_run_id` NULL).
    """

    __tablename__ = "llm_calls"
    __table_args__ = (
        CheckConstraint(f"outcome IN {LLM_CALL_OUTCOMES!r}", name="outcome_known"),
        CheckConstraint(f"role IN {LLM_CALL_ROLES!r}", name="role_known"),
        CheckConstraint("cost_usd >= 0", name="cost_non_negative"),
        Index("ix_llm_calls_created_at", "created_at"),
        Index("ix_llm_calls_step_run", "step_run_id"),
        Index("ix_llm_calls_letter_run", "letter_run_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    purpose: Mapped[str] = mapped_column(String(64))  # step name, or "eval:<step>" for eval scripts
    step_run_id: Mapped[int | None] = mapped_column(ForeignKey("step_runs.id"))
    vacancy_id: Mapped[int | None] = mapped_column(ForeignKey("vacancies.id"))
    # A letter run's turns, query embeddings and reranks carry it: the run's cost is their sum.
    letter_run_id: Mapped[int | None] = mapped_column(ForeignKey("letter_runs.id"))
    role: Mapped[str] = mapped_column(String(16))
    attempt: Mapped[int] = mapped_column()  # 1, or 2 for the retry with the validation error attached
    model: Mapped[str] = mapped_column(String(64))  # as requested (prices are keyed by it)
    response_model: Mapped[str | None] = mapped_column(String(64))  # as reported (may be a dated snapshot)
    prompt_version: Mapped[str | None] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(24))
    input_tokens: Mapped[int | None] = mapped_column()
    cached_input_tokens: Mapped[int | None] = mapped_column()
    output_tokens: Mapped[int | None] = mapped_column()  # includes reasoning tokens
    reasoning_tokens: Mapped[int | None] = mapped_column()
    cost_usd: Mapped[float] = mapped_column(Numeric(10, 6, asdecimal=False))
    latency_ms: Mapped[int | None] = mapped_column()
    request_id: Mapped[str | None] = mapped_column(String(128))
    error_message: Mapped[str | None] = mapped_column(Text)


class Notification(Base):
    """The outbox (docs/specs/week-2.md, PR 9): one row per vacancy, ever, or one per Belgrade date for the
    daily summary. Enqueued from a `done` eligibility decision by a cron, never by a step.

    The decision snapshot is what a later label is about, so it never changes after enqueue. At-most-once:
    a send whose outcome is unknown leaves the row `unknown`; only the owner's `resend` queues it again.
    """

    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint(f"kind IN {NOTIFICATION_KINDS!r}", name="kind_known"),
        CheckConstraint(f"status IN {NOTIFICATION_STATUSES!r}", name="status_known"),
        CheckConstraint(
            "(kind = 'summary' AND vacancy_id IS NULL AND summary_date IS NOT NULL)"
            " OR (kind != 'summary' AND vacancy_id IS NOT NULL AND summary_date IS NULL"
            " AND decision IS NOT NULL AND decision_run_id IS NOT NULL)",
            name="kind_fields",
        ),
        # Only an unfiltered `no` is a sample; `yes` / `unclear` are always `filtered`.
        CheckConstraint(
            "kind != 'sample' OR (decision = 'no' AND sample_draw < sample_p)", name="sample_is_drawn_no"
        ),
        CheckConstraint("kind != 'filtered' OR decision IN ('yes', 'unclear')", name="filtered_is_shown"),
        CheckConstraint(f"fit_label IN {FIT_LABELS!r}", name="fit_label_known"),
        CheckConstraint("(fit_label IS NULL) = (fit_run_id IS NULL)", name="fit_fields"),
        # The fit gate (docs/specs/week-3.md, PR 18b). A gated row was written by a pass with the gate on: it
        # carries the fit it was gated on and its draw for the fit-low sample. Rows written before the gate or
        # with FIT_GATE=false are not gated, whatever their fit label.
        CheckConstraint(
            "(gated AND fit_run_id IS NOT NULL AND fit_sample_p IS NOT NULL AND fit_sample_salt IS NOT NULL"
            " AND fit_sample_draw IS NOT NULL)"
            " OR (NOT gated AND fit_sample_p IS NULL AND fit_sample_salt IS NULL"
            " AND fit_sample_draw IS NULL)",
            name="gated_fields",
        ),
        CheckConstraint(
            "kind != 'fit_sample' OR (gated AND decision IN ('yes', 'unclear') AND fit_label = 'low'"
            " AND fit_sample_draw < fit_sample_p)",
            name="fit_sample_is_gated_low",
        ),
        CheckConstraint(
            "NOT gated OR kind NOT IN ('filtered', 'sample') OR fit_label != 'low'",
            name="gated_shown_is_not_low",
        ),
        UniqueConstraint("vacancy_id"),
        Index(
            "uq_notifications_summary_date",
            "summary_date",
            unique=True,
            postgresql_where=text("kind = 'summary'"),
        ),
        Index("ix_notifications_queued", "status", postgresql_where=text("status = 'queued'")),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    vacancy_id: Mapped[int | None] = mapped_column(ForeignKey("vacancies.id"))
    summary_date: Mapped[date | None] = mapped_column(Date)
    # Released by lowering NOTIFY_SINCE below the go-live value: queued behind fresh vacancies.
    backlog: Mapped[bool] = mapped_column(default=False, server_default="false")
    # Decision snapshot at enqueue time.
    decision: Mapped[str | None] = mapped_column(String(16))
    decision_run_id: Mapped[int | None] = mapped_column(ForeignKey("step_runs.id"))
    snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # both verdicts, quotes, veto, versions
    # The unfiltered sample of `no` decisions (draw < p); recorded for every vacancy row, so the sample
    # can be re-derived and checked.
    sample_p: Mapped[float | None] = mapped_column(Float)
    sample_salt: Mapped[str | None] = mapped_column(String(32))
    sample_draw: Mapped[float | None] = mapped_column(Float)
    # The fit at enqueue (docs/specs/week-3.md, PR 18a): the done `fit` run of the vacancy's current fit
    # input, if there was one; its verdict is also in the snapshot. NULL when the chain has no fit step or
    # the run was not done yet.
    fit_run_id: Mapped[int | None] = mapped_column(ForeignKey("step_runs.id"))
    fit_label: Mapped[str | None] = mapped_column(String(16))
    # Set by the pass that wrote the row: true when the fit gate decided it (spec PR 18b). Everything that
    # differs between "with the gate" and "before or without it" reads this, never a timestamp.
    gated: Mapped[bool] = mapped_column(default=False, server_default="false")
    # The blind sample of fit-low vacancies (draw < p), recorded on every gated row.
    fit_sample_p: Mapped[float | None] = mapped_column(Float)
    fit_sample_salt: Mapped[str | None] = mapped_column(String(32))
    fit_sample_draw: Mapped[float | None] = mapped_column(Float)
    enqueued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="queued", server_default="queued")
    # The send this row is (or was last) bound to. Outcome writes are fenced on it. No FK: the two tables
    # would reference each other.
    current_send_id: Mapped[int | None] = mapped_column(BigInteger)


class NotificationSend(Base):
    """One attempt to send a notification. `sending` rows are counted by the hourly cap like delivered ones:
    a message may be on its way. A `rejected` attempt (certainly not delivered) is not counted."""

    __tablename__ = "notification_sends"
    __table_args__ = (
        CheckConstraint(f"status IN {SEND_STATUSES!r}", name="status_known"),
        Index("ix_notification_sends_started_at", "started_at"),
        Index("ix_notification_sends_notification", "notification_id"),
        Index("ix_notification_sends_sending", "status", postgresql_where=text("status = 'sending'")),
        # The sender's repair query (PR 10): delivered sends whose message shows an older decision.
        Index(
            "ix_notification_sends_edit_due",
            "id",
            postgresql_where=text("status = 'delivered' AND edited_version < edit_version AND NOT edit_dead"),
        ),
        # At most one send in flight per notification: backs the claim's fencing in the schema.
        Index(
            "uq_notification_sends_one_sending",
            "notification_id",
            unique=True,
            postgresql_where=text("status = 'sending'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    notification_id: Mapped[int] = mapped_column(ForeignKey("notifications.id"))
    status: Mapped[str] = mapped_column(String(16))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    chat_id: Mapped[int] = mapped_column(BigInteger)
    text: Mapped[str | None] = mapped_column(Text)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    error: Mapped[str | None] = mapped_column(Text)  # what Telegram or the transport said; never a URL
    # Edits (PR 10): every decision event bumps `edit_version` on each send of its notification;
    # `edited_version` is the version of the last edit that landed (set to what that edit rendered, never to
    # the current value, so a stale edit landing late leaves the send behind and the sender redoes it).
    edit_version: Mapped[int] = mapped_column(default=0, server_default="0")
    edited_version: Mapped[int] = mapped_column(default=0, server_default="0")
    edit_errors: Mapped[int] = mapped_column(default=0, server_default="0")
    edit_dead: Mapped[bool] = mapped_column(default=False, server_default="false")


class SenderState(Base):
    """The sender's single row, seeded by the migration; written by the notification crons only."""

    __tablename__ = "sender_state"
    __table_args__ = (CheckConstraint("id = 1", name="single_row"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False, default=1)
    paused_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pause_reason: Mapped[str | None] = mapped_column(Text)
    # Doubling pause for outages: the next pause is 60 s * 2**pause_step (capped); reset on any delivery.
    pause_step: Mapped[int] = mapped_column(default=0, server_default="0")
    # NOTIFY_SINCE as it was when the crons first ran; vacancies first seen before it are `backlog`.
    live_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Vacancies without a decision, by cause, as of the last enqueue pass (read by /status).
    undecided: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    undecided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The sender's last repair edit (PR 10): claims and edits share the 1.1 s spacing.
    last_edit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DecisionEvent(Base):
    """Every tap on a notification's buttons (docs/specs/week-2.md, PR 10). Append-only: nothing is updated
    or deleted; the label is derived by the `human_decisions` view. `update_id` is unique so a re-delivered
    Telegram update records nothing; the order of events is the serial `id` (Telegram restarts `update_id`
    at random after a quiet week). A reason after an apply, or with no skip before it, is kept `ignored`."""

    __tablename__ = "decision_events"
    __table_args__ = (
        CheckConstraint(f"action IN {DECISION_ACTIONS!r}", name="action_known"),
        CheckConstraint(
            f"(action = 'reason' AND reason IN {SKIP_REASONS_HUMAN!r})"
            " OR (action != 'reason' AND reason IS NULL)",
            name="reason_fields",
        ),
        UniqueConstraint("update_id"),
        Index("ix_decision_events_notification", "notification_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    notification_id: Mapped[int] = mapped_column(ForeignKey("notifications.id"))
    send_id: Mapped[int] = mapped_column(ForeignKey("notification_sends.id"))
    action: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(16))
    update_id: Mapped[int] = mapped_column(BigInteger)
    ignored: Mapped[bool] = mapped_column(default=False, server_default="false")
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RagDocument(Base):
    """One indexed source file (docs/specs/week-4.md, PR 19a). `path` is `root_name/relative`; `sha256` is of
    the normalized, masked text; `index_version` names the chunker and masker that produced its chunks, so a
    change in either redoes the file."""

    __tablename__ = "rag_documents"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    path: Mapped[str] = mapped_column(String(512), unique=True)
    sha256: Mapped[str] = mapped_column(String(64))
    index_version: Mapped[str] = mapped_column(String(32))
    indexed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RagChunk(Base):
    """A slice of a document under one chunking strategy. `text` is exactly `masked[char_start:char_end]`
    (the hit rule and citations use it); `embed_text` is what the embedding sees (heading path, a table row's
    header, then the text). Ids are never reused: a changed document's chunks are deleted and inserted
    anew."""

    __tablename__ = "rag_chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "strategy", "ord"),
        CheckConstraint(f"strategy IN {RAG_STRATEGIES!r}", name="strategy_known"),
        CheckConstraint("char_start >= 0 AND char_end > char_start", name="offsets_valid"),
        Index("ix_rag_chunks_embed_sha", "embed_sha"),
        Index("ix_rag_chunks_tsv", "tsv", postgresql_using="gin"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("rag_documents.id", ondelete="CASCADE"))
    strategy: Mapped[str] = mapped_column(String(16))
    ord: Mapped[int] = mapped_column()
    heading_path: Mapped[str] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)
    char_start: Mapped[int] = mapped_column()
    char_end: Mapped[int] = mapped_column()
    embed_text: Mapped[str] = mapped_column(Text)
    embed_sha: Mapped[str] = mapped_column(String(64))
    tsv: Mapped[Any] = mapped_column(
        TSVECTOR, Computed("to_tsvector('simple'::regconfig, heading_path || ' ' || text)", persisted=True)
    )


class RagEmbedding(Base):
    """One vector per (model, embed_sha): an identical embed text is never embedded twice."""

    __tablename__ = "rag_embeddings"

    model: Mapped[str] = mapped_column(String(64), primary_key=True)
    embed_sha: Mapped[str] = mapped_column(String(64), primary_key=True)
    embedding: Mapped[list[float]] = mapped_column(Vector())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LetterRun(Base):
    """One run of the letter agent (docs/specs/week-4.md, PR 19c). The evidence texts the run saw are stored,
    so a later re-index cannot change what the judge or the owner reads. Terminal writes are conditional on
    `status = 'running'`: a late result cannot overwrite a run the sweep has already failed."""

    __tablename__ = "letter_runs"
    __table_args__ = (
        CheckConstraint(f"status IN {LETTER_RUN_STATUSES!r}", name="status_known"),
        CheckConstraint(
            f"error_class IS NULL OR error_class IN {LETTER_ERROR_CLASSES!r}", name="error_class_known"
        ),
        CheckConstraint("status != 'failed' OR error_class IS NOT NULL", name="failed_has_class"),
        CheckConstraint("status != 'done' OR text IS NOT NULL", name="done_has_text"),
        Index("ix_letter_runs_vacancy", "vacancy_id"),
        Index("ix_letter_runs_running", "heartbeat_at", postgresql_where=text("status = 'running'")),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    vacancy_id: Mapped[int] = mapped_column(ForeignKey("vacancies.id"))
    status: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(64))
    prompt_version: Mapped[str] = mapped_column(String(64))
    retrieval: Mapped[dict[str, Any]] = mapped_column(JSONB)  # strategy, method, k
    # Each search: its query, and per returned chunk the id, embed_sha and text.
    searches: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    first_text: Mapped[str | None] = mapped_column(Text)  # the final text before any repair
    text: Mapped[str | None] = mapped_column(Text)  # with [c:ID] markers
    stripped_text: Mapped[str | None] = mapped_column(Text)
    citations: Mapped[list[int] | None] = mapped_column(JSONB)  # the chunk ids the text cites
    error_class: Mapped[str | None] = mapped_column(String(32))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
