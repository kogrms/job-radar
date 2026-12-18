"""The letter commands end to end with the real agent and a fake provider (docs/specs/week-4.md, PRs 19c and
19d): `letter write`, `letter pool [--freeze]`, `letter eval`, `letter judge-check [--score]`."""

import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from job_radar import cli
from job_radar.config import Settings
from job_radar.fit.prompt import profile_sha
from job_radar.letters.judge import JudgeAnswer
from job_radar.llm.client import LLM
from job_radar.llm.ledger import Ledger
from job_radar.llm.provider import FunctionOutput, RawTurn
from tests.letter_fakes import AgentProvider, good_letter, index_corpus, letters_corpus, reset, search
from tests.llm_fakes import answer
from tests.test_letter_eval import pool_vacancy
from tests.test_rag_index import engine_for

PROFILE = "Target roles: fullstack and frontend engineer."
VACANCY = "We build a React dashboard over a Python backend."


@dataclass
class EvalProvider(AgentProvider):
    """Each run searches once, then writes the good letter; the judge calls cited lines supported."""

    async def turn(self, **kw: Any) -> RawTurn:
        searched = any(isinstance(i, FunctionOutput) for i in kw["items"])
        self.script.append(good_letter if searched else search("react dashboard python backend"))
        return await super().turn(**kw)

    async def complete(self, **kw: Any) -> Any:
        if kw["schema"] is JudgeAnswer:
            prompt = kw["messages"][0].content
            found = re.findall(
                r'<line number="(\d+)">\n<text>\n.*?\n</text>\n(<passage|<no_passages)', prompt, re.S
            )
            labels = [
                {"line": int(n), "label": "supported" if k == "<passage" else "no_claim"} for n, k in found
            ]
            return answer({"lines": labels})
        return await super().complete(**kw)


def test_the_letter_commands_freeze_a_list_run_the_eval_and_check_the_judge(
    db_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = letters_corpus(tmp_path)
    apps = tmp_path / "applications"
    (apps / "contoso-frontend").mkdir(parents=True)
    profile = tmp_path / "profile.md"
    profile.write_text(PROFILE + "\n")
    eval_dir = tmp_path / "letter-eval"
    settings = Settings(
        _env_file=None,
        database_url=db_url,
        rag_sources_file=cfg,
        profile_file=profile,
        letter_eval_dir=eval_dir,
        letter_applications_dir=apps,
        llm_daily_cap_usd=2.0,
    )
    provider = EvalProvider()
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "make_llm", lambda _settings, sm: LLM(provider, Ledger(sm)))
    ids: dict[str, int] = {}

    async def prepare() -> None:
        db = engine_for(db_url)
        try:
            await reset(db)
            await index_corpus(db, cfg)
            sha = profile_sha(PROFILE)
            ids["northwind"] = await pool_vacancy(db, "Northwind", 1, sha=sha, raw=VACANCY)
            ids["contoso"] = await pool_vacancy(db, "Contoso", 2, sha=sha, raw=VACANCY)  # has a folder
            ids["fabrikam"] = await pool_vacancy(db, "Fabrikam", 3, sha=sha, raw=VACANCY)
            ids["initech"] = await pool_vacancy(db, "Initech", 4, sha=sha, raw=VACANCY)
            async with db.begin() as conn:
                await conn.execute(text("TRUNCATE llm_calls"))
        finally:
            await db.dispose()

    asyncio.run(prepare())

    def run(*argv: str) -> tuple[int, str]:
        code = asyncio.run(cli._run(cli._parser().parse_args(["letter", *argv])))
        out = capsys.readouterr()
        return code, out.out + out.err

    code, out = run("eval", "--budget-usd", "1")
    assert code == 2 and "letter pool --freeze" in out

    code, out = run("pool", "--size", "2")
    assert code == 0 and "pool: 4 vacancies" in out and "1 have an application folder" in out
    assert "Contoso" not in out and not (eval_dir / "vacancies.json").exists()

    code, out = run("pool", "--size", "2", "--freeze", "--exclude", str(ids["fabrikam"]))
    assert code == 0 and "frozen:" in out
    frozen = json.loads((eval_dir / "vacancies.json").read_text())
    assert frozen["vacancy_ids"] == [ids["northwind"], ids["initech"]] and frozen["excluded"] == [
        ids["fabrikam"]
    ]
    code, out = run("pool", "--freeze")
    assert code == 2 and "the list is frozen" in out

    code, out = run("eval", "--budget-usd", "1")
    assert code == 0, out
    assert "complete pairs (both letters written and judged): 2" in out and "partial" not in out
    assert "stops once today's spend, pipeline included, reaches $1.00 (50% of the daily cap)" in out
    assert "gpt-6-luna: 2 letters" in out and "gpt-6.1-sol: 2 letters" in out
    assert "final rate 0.0%" in out and "model rule (final rate, then cost): gpt-6-luna" in out
    assert list((eval_dir / "results").glob("letter-eval-*.jsonl"))

    async def ledger() -> tuple[set[str], int]:
        db = engine_for(db_url)
        try:
            async with db.connect() as conn:
                purposes = {r[0] for r in await conn.execute(text("SELECT DISTINCT purpose FROM llm_calls"))}
                runs = await conn.scalar(text("SELECT count(*) FROM letter_runs WHERE status = 'done'"))
            return purposes, int(runs or 0)
        finally:
            await db.dispose()

    purposes, runs = asyncio.run(ledger())
    assert purposes == {"eval:letter", "eval:rag:embed", "eval:rag:rerank", "eval:judge"} and runs == 4

    turns = len(provider.turns)
    code, out = run("eval", "--budget-usd", "1")  # everything is in the slots and the label file
    assert code == 0 and len(provider.turns) == turns and "this run: 0 letters written, 0 lines judged" in out

    code, out = run("judge-check")
    assert code == 0 and "4 letters" in out  # fewer than 5 letters exist
    sheet = next((eval_dir / "results").glob("letter-check-*.md"))
    key = json.loads(sheet.with_suffix(".json").read_text())
    answers = iter("s" if x["cited"] else "n" for x in key["lines"])
    filled = re.sub(r"^answer:$", lambda _m: f"answer: {next(answers)}", sheet.read_text(), flags=re.M)
    sheet.write_text(filled)
    code, out = run("judge-check", "--score", str(sheet))
    n = len(key["lines"])
    assert code == 0 and f"{n} of {n} lines answered; gpt-6.1-sol agrees on {n} of {n} (100%)" in out


def test_a_budget_must_be_a_positive_finite_amount() -> None:
    parser = cli._parser()
    for bad in ("nan", "inf", "0", "-1"):
        with pytest.raises(SystemExit):
            parser.parse_args(["letter", "eval", "--budget-usd", bad])
    assert parser.parse_args(["letter", "eval", "--budget-usd", "0.5"]).budget_usd == 0.5
    assert parser.parse_args(["rag", "eval", "--budget-usd", "1"]).budget_usd == 1.0


def test_letter_write_drafts_one_letter(
    db_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = letters_corpus(tmp_path)
    settings = Settings(_env_file=None, database_url=db_url, rag_sources_file=cfg, llm_daily_cap_usd=2.0)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "make_llm", lambda _settings, sm: LLM(EvalProvider(), Ledger(sm)))
    vacancy: dict[str, int] = {}

    async def prepare(db: AsyncEngine) -> None:
        await reset(db)
        await index_corpus(db, cfg)
        vacancy["id"] = await pool_vacancy(db, "Northwind", 1, raw=VACANCY)

    async def run_prepare() -> None:
        db = engine_for(db_url)
        try:
            await prepare(db)
        finally:
            await db.dispose()

    asyncio.run(run_prepare())
    code = asyncio.run(cli._run(cli._parser().parse_args(["letter", "write", str(vacancy["id"])])))
    out = capsys.readouterr().out
    assert code == 0 and ": done; 1 searches;" in out and "I build product interfaces end to end." in out
    code = asyncio.run(cli._run(cli._parser().parse_args(["letter", "write", "999999"])))
    assert code == 2 and "no vacancy 999999" in capsys.readouterr().err
