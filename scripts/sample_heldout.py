"""Sample a held-out set of live location wordings for an honest eligibility evaluation.

Usage: uv run python scripts/sample_heldout.py [--n 60] [--himalayas 15] [--seed 20261112]
       [--himalayas-no-serbia K] [--no-restrictions K] [--out eligibility_heldout2.csv]
Writes $PRIVATE_DIR/<out> (never into the repo) and refuses to overwrite it: it will hold hand labels. Rows
are distinct `location_raw` strings of open vacancies, stratified by source: a fixed number from Himalayas,
the rest from ATS boards in proportion to each source's count of distinct wordings. Within the Himalayas
share, `--himalayas-no-serbia` and `--no-restrictions` reserve rows for two groups a plain random draw missed
(docs/tasks/0004): country lists without Serbia, and "No location restrictions listed" wordings. Wordings
already labeled (eligibility_labels.csv, every eligibility_heldout*.csv) or in the synthetic challenge set
are skipped. The CSV carries no predictions, and the script prints only counts, never wordings: nobody who
writes a classifier should see the batch before it is frozen. `n_postings` lets the evaluation weight a
wording by how many open postings carry it. The sha256 of rules.py at sampling time goes in a sidecar file:
the rules must not be edited between sampling and evaluation, or the number stops being held-out.
"""

import argparse
import asyncio
import csv
import hashlib
import random
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

from sqlalchemy import func, select

from job_radar.config import get_settings
from job_radar.db import make_engine, make_sessionmaker
from job_radar.eligibility import rules
from job_radar.models import Board, Vacancy


def _norm(s: str) -> str:
    return " ".join(s.split()).strip('"«»“” ').lower()


async def _wordings(database_url: str) -> dict[str, dict[str, int]]:
    engine = make_engine(database_url)
    try:
        async with make_sessionmaker(engine)() as session:
            rows = await session.execute(
                select(Board.source, Vacancy.location_raw, func.count())
                .join(Board, Board.id == Vacancy.board_id)
                .where(Vacancy.closed_at.is_(None), Vacancy.location_raw.is_not(None))
                .group_by(Board.source, Vacancy.location_raw)
            )
            out: dict[str, dict[str, int]] = defaultdict(dict)
            for source, text, n in rows:
                if text.strip():
                    out[source][text] = n
            return out
    finally:
        await engine.dispose()


def _allocate(sizes: dict[str, int], total: int) -> dict[str, int]:
    """Largest-remainder split of `total` across sources in proportion to `sizes`."""
    whole = sum(sizes.values())
    if not 0 <= total <= whole:
        raise ValueError(f"cannot take {total} from pools of {whole} wordings in total")
    if total == 0:
        return {s: 0 for s in sizes}
    exact = {s: total * n / whole for s, n in sizes.items()}
    alloc = {s: int(x) for s, x in exact.items()}
    for s in sorted(exact, key=lambda s: exact[s] - alloc[s], reverse=True)[: total - sum(alloc.values())]:
        alloc[s] += 1
    return alloc


def _dedupe(by_source: dict[str, dict[str, int]]) -> dict[str, dict[str, int]]:
    """One wording seen on several sources is kept once, under the source with most postings; its posting
    count is the total, so per-posting weighting stays right."""
    best: dict[str, tuple[int, str, str]] = {}  # norm -> (postings on best source, source, text)
    totals: Counter[str] = Counter()
    for source, texts in sorted(by_source.items()):
        for text, n in texts.items():
            key = _norm(text)
            totals[key] += n
            if key not in best or n > best[key][0]:
                best[key] = (n, source, text)
    out: dict[str, dict[str, int]] = defaultdict(dict)
    for key, (_, source, text) in best.items():
        out[source][text] = totals[key]
    return out


_SERBIA = re.compile(r"serbia|srbija|србија|сербия", re.IGNORECASE)
_NO_RESTRICTIONS = re.compile(r"no location restrictions", re.IGNORECASE)


def _himalayas_stratum(text: str) -> str:
    if _NO_RESTRICTIONS.search(text):
        return "no_restrictions"
    return "himalayas_serbia" if _SERBIA.search(text) else "himalayas_no_serbia"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=60)
    ap.add_argument("--himalayas", type=int, default=15)
    ap.add_argument("--seed", type=int, default=20261112)
    ap.add_argument("--himalayas-no-serbia", type=int, default=0)
    ap.add_argument("--no-restrictions", type=int, default=0)
    ap.add_argument("--out", default="eligibility_heldout.csv", help="file name inside PRIVATE_DIR")
    ap.add_argument("--dry-run", action="store_true", help="print the plan and pool sizes, write nothing")
    args = ap.parse_args()
    reserved = args.himalayas_no_serbia + args.no_restrictions
    if not 0 <= reserved <= args.himalayas <= args.n:
        print("need 0 <= --himalayas-no-serbia + --no-restrictions <= --himalayas <= --n", file=sys.stderr)
        return 1
    settings = get_settings()
    if settings.private_dir is None:
        print("PRIVATE_DIR is not set", file=sys.stderr)
        return 1
    out = settings.private_dir / args.out
    meta = out.with_suffix(".meta")
    if out.exists() or meta.exists():
        print(f"{out} or its .meta exists, not overwriting (it holds hand labels)", file=sys.stderr)
        return 1

    # Every wording that was ever labeled is excluded: the original set and earlier held-out batches.
    labeled = [
        settings.private_dir / "eligibility_labels.csv",
        *settings.private_dir.glob("eligibility_heldout*.csv"),
    ]
    labeled.append(Path(__file__).resolve().parent.parent / "evals/eligibility_challenge.csv")
    seen = {_norm(r["text"]) for f in labeled if f.exists() for r in csv.DictReader(f.open(encoding="utf-8"))}
    by_source = _dedupe(asyncio.run(_wordings(settings.database_url)))
    pools = {s: sorted(t for t in texts if _norm(t) not in seen) for s, texts in by_source.items()}

    # Himalayas splits into three strata with explicit sizes; ATS sources stay proportional.
    strata: dict[str, list[str]] = defaultdict(list)
    for t in pools.pop("himalayas", []):
        strata[_himalayas_stratum(t)].append(t)
    plan = {
        "himalayas_no_serbia": min(args.himalayas_no_serbia, len(strata["himalayas_no_serbia"])),
        "no_restrictions": min(args.no_restrictions, len(strata["no_restrictions"])),
    }
    plan["himalayas_serbia"] = min(args.himalayas - sum(plan.values()), len(strata["himalayas_serbia"]))
    ats = {s: len(p) for s, p in pools.items() if p}
    pools |= strata
    try:
        plan |= _allocate(ats, args.n - sum(plan.values()))
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1

    if args.dry_run:
        print("plan:", plan, " pool sizes:", {s: len(p) for s, p in pools.items()})
        return 0

    rng = random.Random(args.seed)
    picked = [(s, t) for s, k in sorted(plan.items()) for t in rng.sample(pools[s], k)]
    rng.shuffle(picked)

    digest = hashlib.sha256(Path(rules.__file__).read_bytes()).hexdigest()
    with out.open("x", encoding="utf-8", newline="") as f:  # "x": fails if the file appeared meanwhile
        w = csv.DictWriter(f, fieldnames=["id", "source", "stratum", "n_postings", "text", "label", "note"])
        w.writeheader()
        for i, (stratum, t) in enumerate(picked, 1):
            src = "himalayas" if stratum in strata else stratum
            w.writerow(
                {
                    "id": i,
                    "source": src,
                    "stratum": stratum,
                    "n_postings": by_source[src][t],
                    "text": t,
                    "label": "",
                    "note": "",
                }
            )
    with meta.open("x") as f:
        f.write(f"seed={args.seed}\nplan={plan}\nrules_sha256={digest}\n")
    print(len(picked), "rows ->", out)
    print("plan:", plan, " pool sizes:", {s: len(p) for s, p in pools.items()})
    print("rules.py sha256:", digest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
