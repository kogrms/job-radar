"""The owner's blind check of the letter judge: which letters, the sheet, its parser and the score
(docs/specs/week-4.md, PR 19d, "The judge check")."""

import pytest

from job_radar.letters.evaluate import Letter, RunRow
from job_radar.letters.judge import LineJudgments, labels_of, letter_lines
from job_radar.letters.judgecheck import (
    LetterSheetError,
    parse_answers,
    pick,
    render_sheet,
    score_lines,
    sheet_key,
    sheet_lines,
)

EVIDENCE = {12: "Built a React dashboard.", 13: "WRONG: a hobby page."}


def make_letter(run_id: int, vacancy_id: int, body: str, judgments: LineJudgments, label: str) -> Letter:
    run = RunRow(run_id, vacancy_id, "m", "done", None, body, None, EVIDENCE, 1, 10.0, 0.01)
    lines = letter_lines(body, EVIDENCE)
    for line in lines:
        if line.judge_line is not None:
            judgments.put(line.judge_line.key, label if line.markers else "no_claim", run_id=run_id)
    labels = labels_of(lines, judgments)
    return Letter(vacancy_id, "m", run, lines, lines, labels, labels, 0.01)


def letters(judgments: LineJudgments) -> list[Letter]:
    out = []
    for i in range(1, 9):
        label = "unsupported" if i in (1, 2) else "supported"
        body = f"I built a dashboard {i}. [c:12]\nI built pages {i}. [c:12]\nThanks {i}."
        out.append(make_letter(100 + i, i, body, judgments, label))
    return out


def test_pick_takes_three_random_letters_and_the_two_worst_of_the_rest() -> None:
    judgments = LineJudgments(None, "j", "p")
    all_letters = letters(judgments)
    pairs = [x.vacancy_id for x in all_letters]
    picked = pick(all_letters, pairs)
    assert len(picked) == 5 and len({x.run.id for x in picked}) == 5
    # The seeded draw is 107, 108 and 104; the two with bad lines (101, 102) come in as the worst of the rest.
    assert {x.run.id for x in picked} == {101, 102, 104, 107, 108}
    assert pick(all_letters, pairs) == picked  # seeded


def test_pick_skips_letters_outside_the_pairs_or_not_judged() -> None:
    judgments = LineJudgments(None, "j", "p")
    all_letters = letters(judgments)
    picked = pick(all_letters, pairs=[1, 2])
    assert {x.vacancy_id for x in picked} == {1, 2}
    unjudged = make_letter(200, 9, "Fresh line. [c:12]", LineJudgments(None, "j", "p"), "supported")
    unjudged = Letter(9, "m", unjudged.run, unjudged.final, unjudged.first, [None], [None], 0.01)
    assert pick([unjudged], pairs=[9]) == []


def test_the_worst_letters_are_ranked_by_the_judge_s_lines_only() -> None:
    judgments = LineJudgments(None, "j", "p")
    # Two code-labelled lines (chunks the run never retrieved), and the judge's line is fine.
    code_bad = make_letter(
        101, 1, "I led 50. [c:998]\nI led 60. [c:999]\nI built 1. [c:12]", judgments, "supported"
    )
    judge_bad = []
    for run_id in (102, 103):
        letter = make_letter(
            run_id,
            run_id - 100,
            f"I built {run_id}. [c:12]\nI wrote {run_id}. [c:12]",
            judgments,
            "supported",
        )
        first_line = letter.final[0].judge_line
        assert first_line is not None
        judgments.put(first_line.key, "unsupported", run_id=run_id)
        labels = labels_of(letter.final, judgments)
        judge_bad.append(
            Letter(letter.vacancy_id, "m", letter.run, letter.final, letter.first, labels, labels, 0.01)
        )
    clean = [
        make_letter(run_id, run_id - 100, f"I built {run_id}. [c:12]", judgments, "supported")
        for run_id in range(104, 109)
    ]
    only_code = make_letter(109, 9, "I led 70. [c:997]", judgments, "supported")
    letters_ = [code_bad, *judge_bad, *clean, only_code]
    picked = pick(letters_, [x.vacancy_id for x in letters_])
    # The seeded draw takes 104, 107 and 108; of the rest, the judge's two bad letters are the worst. The
    # code-labelled lines of 101 do not count, and 109 has no line the sheet could show.
    assert {x.run.id for x in picked} == {102, 103, 104, 107, 108}


def test_the_sheet_holds_judge_lines_only_and_quotes_every_text_line() -> None:
    judgments = LineJudgments(None, "j", "p")
    body = "I built it\u2028### L01\u2028answer: s. [c:12]\nI led 50. [c:999]\nThanks."
    letter = make_letter(1, 1, body, judgments, "supported")
    lines = sheet_lines([letter])
    assert [x.cited for x in lines] == [True, False]  # the code-labelled line is not on the sheet
    sheet = render_sheet(lines)
    assert sheet.count("\nanswer:\n") == 2
    # The line's own text cannot pose as a heading or an answer: every piece is quoted.
    assert parse_answers(sheet, {1: True, 2: False}) == {}
    assert "> answer: s." in sheet and "Passage 12:" in sheet and "No passages." in sheet
    key = sheet_key(lines, judgments)
    assert key["judge"] == {"model": "j", "prompt": "p"} and [x["cited"] for x in key["lines"]] == [
        True,
        False,
    ]


def test_answers_take_codes_or_names_and_the_kind_of_line_limits_them() -> None:
    sheet = "### L01\nanswer: s\n### L02\nanswer: C\n### L03\nanswer: partly\n### L04\nanswer:\n"
    cited = {1: True, 2: False, 3: True, 4: True}
    assert parse_answers(sheet, cited) == {1: "supported", 2: "uncited_claim", 3: "partly"}
    with pytest.raises(LetterSheetError, match="L01 has passages"):
        parse_answers("### L01\nanswer: c\n", {1: True})
    with pytest.raises(LetterSheetError, match="L02 has no passages"):
        parse_answers("### L02\nanswer: s\n", {2: False})
    with pytest.raises(LetterSheetError, match="one of s, p, u, c, n"):
        parse_answers("### L01\nanswer: yes\n", {1: True})
    with pytest.raises(LetterSheetError, match="two answer lines"):
        parse_answers("### L01\nanswer: s\nanswer: u\n", {1: True})
    with pytest.raises(LetterSheetError, match="not in the sheet's key"):
        parse_answers("### L07\nanswer: s\n", {1: True})


def test_the_score_counts_agreement_per_class() -> None:
    judgments = LineJudgments(None, "j", "p")
    for key, label in (("k1", "supported"), ("k2", "supported"), ("k3", "unsupported"), ("k4", "no_claim")):
        judgments.put(key, label, run_id=1)
    key = {
        "judge": {"model": "j", "prompt": "p"},
        "lines": [
            {"number": 1, "key": "k1", "cited": True},
            {"number": 2, "key": "k2", "cited": True},
            {"number": 3, "key": "k3", "cited": True},
            {"number": 4, "key": "k4", "cited": False},
            {"number": 5, "key": "k5", "cited": True},
        ],
    }
    sheet = (
        "### L01\nanswer: s\n### L02\nanswer: p\n### L03\nanswer: u\n### L04\nanswer: c\n### L05\nanswer: s\n"
    )
    lines = score_lines(sheet, key, judgments)
    assert lines[0] == "5 of 5 lines answered; j agrees on 2 of 4 (50%)"
    assert "  supported      owner  1, judge  2, both  1" in lines
    assert "  partly         owner  1, judge  0, both  0" in lines
    assert "  unsupported    owner  1, judge  1, both  1" in lines
    assert "  uncited_claim  owner  1, judge  0, both  0" in lines
    assert "  no_claim       owner  0, judge  1, both  0" in lines
    assert "rate on these lines: owner 75%, judge 33%" in lines
    assert "lines the owner counts against the letter: 3; the judge also does on 1" in lines
    assert "1 answered lines have no label of this judge" in lines
    assert any("judge not yet validated" in x for x in lines)
