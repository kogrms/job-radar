"""Evaluate the eligibility LLM prompt (src/job_radar/eligibility/llm_prompt.py) on a labeled location CSV.

Usage:
  uv run python scripts/eval_eligibility_llm.py --file PATH --dry-run          # cost preview, no calls
  uv run python scripts/eval_eligibility_llm.py --file PATH --split dev --errors
  options: --model gpt-6.1-sol, --reasoning-effort low, --max-cost 0.30, --out PRIVATE_PATH.json

The CSV needs `text` and `label` columns (`id`, `n_postings` optional) and is private: it is never copied into
the repo. Prints the report of scripts/eval_eligibility.py (confusion matrix, the two costly error counts, the
unclear rate, weighted by `n_postings` when present) plus validity and cost. `--errors` prints every
disagreement with its text (local only); `--out` writes per-row predictions to a path outside the repo.

Freeze gate: a held-out file (named like one in any case or spelling, symlinks resolved, or with a sidecar
`.meta`) is refused unless that `.meta` has one line `prompt_sha=<PROMPT_SHA>` equal to the current prompt's,
and, when it records them, the run's model is among `prompt_models` and its effort is
`prompt_reasoning_effort`. That line is written once, at freeze time, by the
orchestrating session; any later prompt edit changes the sha and locks the held-out sets again.

Split: `--split dev|val` takes a fixed, seeded part of the file (seed 20261204, the first 130 shuffled rows
are dev). It exists for the prompt-writing set; held-out files are scored whole.

Cost: refuses to start when the typical estimate is over --max-cost (default $0.10) and never starts a row
whose worst case (two attempts at max output) could cross it. Every call is in the `llm_calls` ledger as
purpose "eval:eligibility_llm". No traces: the texts stay out of Langfuse.
"""

import argparse
import asyncio
import csv
import json
import random
import re
import sys
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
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
from job_radar.llm.client import LLM
from job_radar.llm.ledger import CallTags
from job_radar.llm.pricing import estimate_tokens, estimate_usd, price_of
from job_radar.llm.provider import LLMPermanentError, LLMTransientError

REPO = Path(__file__).resolve().parent.parent
LABELS = ("yes", "no", "unclear")
DEFAULT_MODEL = "gpt-6-luna"
DEFAULT_MAX_COST = 0.10
MAX_OUTPUT_TOKENS = 2000
# Measured 2026-12-04 at effort low: ~70-100 output tokens a row on both models; twice that, to stay high.
TYPICAL_OUTPUT_TOKENS = 200
SPLIT_SEED = 20261204
DEV_SIZE = 130
TAGS = CallTags(purpose="eval:eligibility_llm")


class GateError(Exception):
    """The run must not start; the message says why."""


@dataclass
class Row:
    id: str
    text: str
    label: str
    weight: int
    note: str = ""


@dataclass
class Prediction:
    row: Row
    label: str | None  # None: no valid answer (error or two invalid outputs)
    reason: str = ""
    evidence: str | None = None
    calls: int = 0
    cost_usd: float = 0.0
    error: str | None = None


# -- inputs --------------------------------------------------------------------------------------------------


_HELDOUT_NAME = re.compile(r"held[\s_-]?out", re.IGNORECASE)


def is_heldout(path: Path) -> bool:
    """Held out if the real file (symlinks resolved) is named like one, in any case or spelling, or has
    a sidecar `.meta` (only held-out batches get one). A renamed copy without its `.meta` is not caught:
    the gate guards against mistakes, not against someone set on defeating it."""
    real = path.resolve()
    return any(_HELDOUT_NAME.search(p.name) or p.with_suffix(".meta").exists() for p in (path, real))


def read_meta(meta: Path) -> dict[str, str]:
    """`key=value` lines; a repeated key is an error (which of two shas would count?)."""
    out: dict[str, str] = {}
    for line in meta.read_text().splitlines():
        if "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if key in out:
            raise GateError(f"{meta.name} names {key} twice: fix the file by hand, keep one")
        out[key] = value
    return out


def check_freeze(
    path: Path,
    prompt_sha: str = PROMPT_SHA,
    *,
    model: str | None = None,
    reasoning_effort: str | None = None,
) -> str:
    """Raise GateError for a held-out file whose `.meta` does not name this prompt, or that froze other
    models or another reasoning effort than the ones asked for; else a status line."""
    if not is_heldout(path):
        return f"prompt {PROMPT_VERSION}:{prompt_sha} (not a held-out file, no freeze check)"
    meta = path.resolve().with_suffix(".meta")
    if not meta.exists():
        raise GateError(f"{path.name} is held out and {meta.name} is missing: the prompt is not frozen")
    frozen = read_meta(meta)
    recorded = frozen.get("prompt_sha", "")
    if not recorded:
        raise GateError(f"{meta.name} has no prompt_sha= line: the prompt is not frozen for {path.name}")
    if recorded != prompt_sha:
        raise GateError(
            f"{meta.name} froze prompt_sha={recorded}, the current prompt is {prompt_sha}: refusing to score "
            "a held-out set with an unfrozen prompt"
        )
    models = [m.strip() for m in frozen.get("prompt_models", "").split(",") if m.strip()]
    if model is not None and models and model not in models:
        raise GateError(f"{meta.name} froze models {models}; {model} is not one of them")
    effort = frozen.get("prompt_reasoning_effort")
    if effort is not None and reasoning_effort != effort:
        raise GateError(
            f"{meta.name} froze reasoning effort {effort!r}; this run asks for {reasoning_effort!r}"
        )
    return f"prompt {PROMPT_VERSION}:{prompt_sha} FROZEN (matches {meta.name})"


def load_rows(path: Path) -> tuple[list[Row], Counter[str]]:
    with path.open(encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        missing = {"text", "label"} - set(reader.fieldnames or [])
        if missing:
            raise GateError(f"{path.name}: missing columns {sorted(missing)}")
        raw = list(reader)
    rows: list[Row] = []
    skipped: Counter[str] = Counter()
    for i, r in enumerate(raw, 1):
        label = (r["label"] or "").strip().lower()
        if label not in LABELS:
            skipped["blank" if not label else repr(label)] += 1
            continue
        weight = 1
        if "n_postings" in r:
            value = (r["n_postings"] or "").strip()
            if not value.isdigit():
                raise GateError(f"n_postings is not a non-negative integer in row {r.get('id') or i}")
            weight = int(value)
        rows.append(
            Row(
                id=r.get("id") or str(i),
                text=(r["text"] or "")[:LOCATION_CHARS],  # the step's cut: score what production sees
                label=label,
                weight=weight,
                note=r.get("note") or "",
            )
        )
    return rows, skipped


def split(rows: list[Row], part: str, *, seed: int = SPLIT_SEED, dev_size: int = DEV_SIZE) -> list[Row]:
    """A fixed split by file position: shuffle the positions with the seed, the first `dev_size` are dev."""
    if part == "all":
        return rows
    order = list(range(len(rows)))
    random.Random(seed).shuffle(order)
    chosen = set(order[:dev_size]) if part == "dev" else set(order[dev_size:])
    return [r for i, r in enumerate(rows) if i in chosen]


# -- cost ----------------------------------------------------------------------------------------------------


def row_estimates(row: Row, model: str, *, cached: bool = False) -> tuple[float, float]:
    """(typical, worst) USD for one row. Typical: the instructions at the cached-input price when `cached`
    (every row after the first: the provider caches a long identical prefix), TYPICAL_OUTPUT_TOKENS out.
    Worst: no cache, two attempts at max output, the retry carrying the first answer."""
    instructions = estimate_tokens(INSTRUCTIONS)
    message = estimate_tokens(render_location(row.text))
    p = price_of(model)
    typical = (
        (instructions * (p.cached_input if cached else p.input))
        + message * p.input
        + TYPICAL_OUTPUT_TOKENS * p.output
    ) / 1e6
    tokens = instructions + message
    worst = estimate_usd(model, input_tokens=tokens, output_tokens=MAX_OUTPUT_TOKENS) + estimate_usd(
        model, input_tokens=tokens + MAX_OUTPUT_TOKENS + 100, output_tokens=MAX_OUTPUT_TOKENS
    )
    return typical, worst


def run_estimates(rows: list[Row], model: str) -> tuple[float, float]:
    estimates = [row_estimates(r, model, cached=i > 0) for i, r in enumerate(rows)]
    return sum(t for t, _ in estimates), sum(w for _, w in estimates)


class Budget:
    """Reserve a row's worst case before its call, settle with the real cost after. Reservations of rows in
    flight count as spent, so the cap holds whatever the order of completion. A row that does not fit waits
    for rows in flight to settle; it is skipped only when it would not fit with nothing in flight."""

    def __init__(self, max_cost: float) -> None:
        self.max_cost = max_cost
        self.spent = 0.0
        self.reserved = 0.0
        self.in_flight = 0
        self.stopped = 0
        self._changed = asyncio.Condition()

    async def reserve(self, worst: float) -> bool:
        async with self._changed:
            while self.spent + self.reserved + worst > self.max_cost:
                if self.in_flight == 0:
                    self.stopped += 1
                    return False
                await self._changed.wait()
            self.reserved += worst
            self.in_flight += 1
            return True

    async def settle(self, worst: float, cost: float) -> None:
        async with self._changed:
            self.reserved -= worst
            self.in_flight -= 1
            self.spent += cost
            self._changed.notify_all()


# -- run -----------------------------------------------------------------------------------------------------


async def classify(
    llm: LLM, row: Row, *, model: str, reasoning_effort: str | None, budget: Budget, sem: asyncio.Semaphore
) -> Prediction | None:
    _, worst = row_estimates(row, model)
    async with sem:
        if not await budget.reserve(worst):
            return None
        try:
            out = await llm.structured(
                tags=TAGS,
                model=model,
                prompt_version=f"{PROMPT_VERSION}:{PROMPT_SHA}",
                instructions=INSTRUCTIONS,
                user_input=render_location(row.text),
                schema=EligibilityVerdict,
                check=evidence_check(row.text),
                reasoning_effort=reasoning_effort,
                max_output_tokens=MAX_OUTPUT_TOKENS,
            )
        except (LLMTransientError, LLMPermanentError) as exc:
            cost = getattr(exc, "cost_usd", None) or 0.0
            await budget.settle(worst, cost)
            return Prediction(row, None, cost_usd=cost, error=f"{type(exc).__name__}: {exc}"[:300])
        await budget.settle(worst, out.cost_usd)
        v = out.value
        return Prediction(row, v.label, v.reason, v.evidence, calls=out.calls, cost_usd=out.cost_usd)


async def evaluate(
    llm: LLM,
    rows: list[Row],
    *,
    model: str,
    reasoning_effort: str | None,
    max_cost: float,
    concurrency: int = 8,
) -> tuple[list[Prediction], Budget]:
    budget = Budget(max_cost)
    sem = asyncio.Semaphore(concurrency)
    results = await asyncio.gather(
        *(
            classify(llm, r, model=model, reasoning_effort=reasoning_effort, budget=budget, sem=sem)
            for r in rows
        )
    )
    return [p for p in results if p is not None], budget


# -- report --------------------------------------------------------------------------------------------------


def report(preds: list[Prediction], title: str, *, weighted: bool = False) -> list[str]:
    lines = [f"===== {title} ====="]
    cm: Counter[tuple[str, str]] = Counter()
    for p in preds:
        if p.label is not None:
            cm[(p.row.label, p.label)] += p.row.weight if weighted else 1
    n = sum(cm.values())
    if n == 0:
        return [*lines, "no rows", ""]
    correct = sum(cm[(label, label)] for label in LABELS)
    lines += [f"n={n}  accuracy={correct / n:.1%}", ""]
    lines.append("gold \\ pred " + "".join(f"{p:>9}" for p in LABELS))
    lines += [f"{g:12}" + "".join(f"{cm[(g, p)]:>9}" for p in LABELS) for g in LABELS]
    lines.append("")
    for label in ("yes", "no"):
        pred = sum(cm[(g, label)] for g in LABELS)
        gold = sum(cm[(label, p)] for p in LABELS)
        tp = cm[(label, label)]
        lines.append(
            f"{label:4} precision={tp / pred if pred else 0:.1%}  recall={tp / gold if gold else 0:.1%}"
        )
    unclear = sum(cm[(g, "unclear")] for g in LABELS)
    lines += [
        "",
        f"yes predicted for a no (wasted application):  {cm[('no', 'yes')]}",
        f"no predicted for a yes (fitting job dropped):  {cm[('yes', 'no')]}",
        f"sent to a human (pred unclear):                {unclear} of {n} ({unclear / n:.1%})",
        "",
    ]
    return lines


def summary(preds: list[Prediction], budget: Budget, total_rows: int) -> list[str]:
    failed = [p for p in preds if p.label is None]
    retried = sum(1 for p in preds if p.calls > 1)
    lines = [
        f"rows run {len(preds)} of {total_rows}"
        + (f" (stopped before {budget.stopped}: --max-cost)" if budget.stopped else ""),
        f"valid answers {len(preds) - len(failed)}/{len(preds)}; needed the retry: {retried}",
        f"cost ${budget.spent:.4f} total, ${budget.spent / max(len(preds), 1):.6f} per row",
    ]
    lines += [f"  failed {p.row.id}: {p.error}" for p in failed]
    return lines


def error_lines(preds: Iterable[Prediction]) -> list[str]:
    out = ["id | gold | pred | evidence | reason | text | note"]
    for p in preds:
        if p.label is not None and p.label != p.row.label:
            out.append(
                " | ".join(
                    str(x)
                    for x in (p.row.id, p.row.label, p.label, p.evidence, p.reason, p.row.text, p.row.note)
                )
            )
    return out


def write_out(path: Path, preds: list[Prediction], meta: dict[str, Any]) -> None:
    rows = [
        {
            "id": p.row.id,
            "gold": p.row.label,
            "pred": p.label,
            "evidence": p.evidence,
            "reason": p.reason,
            "calls": p.calls,
            "cost_usd": p.cost_usd,
            "error": p.error,
        }
        for p in preds
    ]
    path.write_text(json.dumps({**meta, "rows": rows}, ensure_ascii=False, indent=1))


def private_out(value: str) -> Path:
    path = Path(value).expanduser().resolve()
    if path.is_relative_to(REPO):
        raise argparse.ArgumentTypeError(f"{path} is inside the repo; per-row predictions are private")
    return path


# -- main ----------------------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--file", required=True, type=Path, help="labeled CSV (private)")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--reasoning-effort", default=None, help="e.g. low; default: the model's own")
    ap.add_argument("--max-cost", type=float, default=DEFAULT_MAX_COST, help="USD, hard cap for this run")
    ap.add_argument("--split", choices=("all", "dev", "val"), default="all")
    ap.add_argument("--limit", type=int, default=None, help="only the first N rows (a cheap first slice)")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--dry-run", action="store_true", help="print the cost preview and stop")
    ap.add_argument("--errors", action="store_true", help="print every disagreement (private, local only)")
    ap.add_argument(
        "--out", type=private_out, default=None, help="per-row predictions, JSON, outside the repo"
    )
    return ap


def prepare(args: argparse.Namespace) -> tuple[list[Row], list[str]]:
    """Gate checks and the row set; GateError if the run must not start. No calls, no DB."""
    path: Path = args.file
    if not path.exists():
        raise GateError(f"{path} not found")
    status = check_freeze(path, model=args.model, reasoning_effort=args.reasoning_effort)
    if (args.split != "all" or args.limit is not None) and is_heldout(path):
        raise GateError("held-out files are scored whole; --split and --limit are for the prompt-writing set")
    rows, skipped = load_rows(path)
    rows = split(rows, args.split)
    if args.limit is not None:
        rows = rows[: args.limit]
    if not rows:
        raise GateError("no labeled rows")
    typical, worst = run_estimates(rows, args.model)
    lines = [status]
    if skipped:
        lines.append(f"skipped {sum(skipped.values())} rows without a valid label: {dict(skipped)}")
    lines.append(
        f"{len(rows)} rows ({args.split}) on {args.model}, effort {args.reasoning_effort or 'default'}: "
        f"typical ~${typical:.4f}, worst case ${worst:.4f}, max ${args.max_cost:.2f}"
    )
    if typical > args.max_cost:
        raise GateError("\n".join([*lines, "typical estimate is over --max-cost; not starting"]))
    return rows, lines


def make_eval_llm() -> tuple[LLM, Any] | None:
    from job_radar.config import get_settings
    from job_radar.db import make_engine, make_sessionmaker
    from job_radar.llm.ledger import Ledger
    from job_radar.llm.openai_provider import OpenAIProvider

    s = get_settings()
    if s.openai_api_key is None:
        return None
    engine = make_engine(s.database_url)
    provider = OpenAIProvider(s.openai_api_key.get_secret_value(), timeout_seconds=s.llm_timeout_seconds)
    return LLM(provider, Ledger(make_sessionmaker(engine))), engine


async def run(args: argparse.Namespace, llm: LLM | None = None) -> int:
    try:
        rows, lines = prepare(args)
    except GateError as exc:
        print(exc, file=sys.stderr)
        return 1
    print("\n".join(lines))
    if args.dry_run:
        return 0

    engine = None
    if llm is None:
        made = make_eval_llm()
        if made is None:
            print("OPENAI_API_KEY is not set", file=sys.stderr)
            return 1
        llm, engine = made
    try:
        preds, budget = await evaluate(
            llm,
            rows,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            max_cost=args.max_cost,
            concurrency=args.concurrency,
        )
    finally:
        await llm.close()
        if engine is not None:
            await engine.dispose()

    print()
    print("\n".join(report(preds, f"{args.file.name} ({args.split})")))
    if any(r.weight != 1 for r in rows):
        print("\n".join(report(preds, "weighted by open postings", weighted=True)))
    print("\n".join(summary(preds, budget, len(rows))))
    if args.errors:
        print("\n" + "\n".join(error_lines(preds)))
    if args.out is not None:
        meta = {
            "file": args.file.name,
            "split": args.split,
            "model": args.model,
            "reasoning_effort": args.reasoning_effort,
            "prompt": f"{PROMPT_VERSION}:{PROMPT_SHA}",
            "cost_usd": budget.spent,
        }
        write_out(args.out, preds, meta)
        print(f"per-row predictions: {args.out}")
    return 0


def main() -> int:
    return asyncio.run(run(build_parser().parse_args()))


if __name__ == "__main__":
    sys.exit(main())
