"""The eval-set loader (docs/specs/week-4.md, PR 19b): gold quotes become source ranges; a bad quote is
refused with the file and the line, never the quoted text."""

import json
from pathlib import Path

import pytest

from job_radar.rag.evalset import EvalSetError, load_eval_set
from tests.rag_fakes import FIXTURES, copy_corpus, fixture_docs


@pytest.fixture
def docs(tmp_path: Path) -> dict[str, str]:
    return fixture_docs(copy_corpus(tmp_path))


def test_the_fixture_set_loads_with_ranges_on_the_source(docs: dict[str, str]) -> None:
    questions = load_eval_set(FIXTURES / "questions.yml", docs)
    assert [q.id for q in questions] == ["fq1", "fq2", "fq3", "fq4"]
    assert [q.lang for q in questions] == ["en", "en", "en", "ru"]
    for q in questions:
        for fact in q.facts:
            for quote in fact.quotes:
                assert docs[quote.path][quote.start : quote.end]
    row = questions[2].facts[0].quotes[0]
    assert docs[row.path][row.start : row.end] == "| Backend | Python, FastAPI, Postgres | 5 |"
    assert len(questions[3].facts) == 2


def write(tmp: Path, body: str) -> Path:
    path = tmp / "set.yml"
    path.write_text(body)
    return path


def one(quote: str, path: str = "fx/profile.md", extra: str = "") -> str:
    return (
        "questions:\n  - id: a\n    lang: en\n    question: q?\n    facts:\n      - quotes:\n"
        f"          - {{path: {path}, quote: {json.dumps(quote)}}}\n{extra}"
    )


@pytest.mark.parametrize(
    ("quote", "path", "message"),
    [
        ("Not in the source at all", "fx/profile.md", "occurs 0 times"),
        ("Cut report", "fx/missing.md", "not an indexed document"),
        ("x" * 401, "fx/profile.md", "over 400"),
        ("Synthetic fixture for the RAG index tests.", "fx/profile.md", None),
    ],
)
def test_a_bad_quote_names_the_file_and_line_but_not_the_text(
    tmp_path: Path, docs: dict[str, str], quote: str, path: str, message: str | None
) -> None:
    file = write(tmp_path, one(quote, path))
    if message is None:
        assert load_eval_set(file, docs)
        return
    with pytest.raises(EvalSetError) as err:
        load_eval_set(file, docs)
    assert message in str(err.value) and f"{file}:7" in str(err.value)
    assert quote[:20] not in str(err.value)


def test_a_repeated_quote_is_refused(tmp_path: Path, docs: dict[str, str]) -> None:
    docs = {**docs, "fx/twice.md": "same line\n\nsame line\n"}
    with pytest.raises(EvalSetError, match="occurs 2 times"):
        load_eval_set(write(tmp_path, one("same line", "fx/twice.md")), docs)


def test_a_quote_across_a_paragraph_or_a_table_row_is_refused(tmp_path: Path, docs: dict[str, str]) -> None:
    with pytest.raises(EvalSetError, match="crosses a paragraph"):
        load_eval_set(write(tmp_path, one("real person.\n\n## Experience")), docs)
    with pytest.raises(EvalSetError, match="crosses a table row"):
        load_eval_set(write(tmp_path, one("| 5 |\n| Frontend")), docs)


@pytest.mark.parametrize(
    "body",
    [
        "questions: []",
        "questions:\n  - id: a\n    lang: de\n    question: q?\n    facts: []",
        "questions:\n  - id: a\n    lang: en\n    question: q?\n    facts: []",
        "questions:\n  - {id: a, lang: en, question: q?, facts: [{quotes: []}]}",
        "questions:\n  - {id: a, lang: en, question: q?, facts: [{quotes: [{quote: x}]}]}",
    ],
)
def test_malformed_sets_are_refused(tmp_path: Path, docs: dict[str, str], body: str) -> None:
    with pytest.raises(EvalSetError):
        load_eval_set(write(tmp_path, body), docs)


def test_repeated_ids_are_refused(tmp_path: Path, docs: dict[str, str]) -> None:
    block = one("Cut report generation time").split("questions:\n")[1]
    with pytest.raises(EvalSetError, match="repeated id"):
        load_eval_set(write(tmp_path, "questions:\n" + block + block), docs)


@pytest.mark.parametrize(
    ("text_", "quote", "message"),
    [
        ("intro line\n## Heading\nbody line\n", "intro line\n## Heading\nbody", "heading"),
        ("- an item\n| a | b |\n", "an item\n| a", "table row"),
        ("first a\n  \nsecond b\n", "a\n  \nsecond", "paragraph"),
        ("text\n```\ncode\n", "text\n```", "code fence"),
    ],
)
def test_a_multi_line_quote_must_stay_in_one_paragraph(
    tmp_path: Path, docs: dict[str, str], text_: str, quote: str, message: str
) -> None:
    docs = {**docs, "fx/edge.md": text_}
    with pytest.raises(EvalSetError, match=message):
        load_eval_set(write(tmp_path, one(quote, "fx/edge.md")), docs)


def test_overlapping_occurrences_count(tmp_path: Path, docs: dict[str, str]) -> None:
    docs = {**docs, "fx/edge.md": "xaaay\n"}
    with pytest.raises(EvalSetError, match="occurs 2 times"):
        load_eval_set(write(tmp_path, one("aa", "fx/edge.md")), docs)


def test_a_non_utf8_file_and_repeated_keys_are_refused(tmp_path: Path, docs: dict[str, str]) -> None:
    bad = tmp_path / "bad.yml"
    bad.write_bytes(b"\xff\xfe questions")
    with pytest.raises(EvalSetError, match="cannot read"):
        load_eval_set(bad, docs)
    body = one("Cut report generation time").replace("    lang: en\n", "    lang: en\n    lang: ru\n")
    with pytest.raises(EvalSetError, match="repeated key 'lang'"):
        load_eval_set(write(tmp_path, body), docs)


def test_at_most_three_facts_and_three_quotes(tmp_path: Path, docs: dict[str, str]) -> None:
    quote = '{path: fx/profile.md, quote: "Cut report generation time"}'
    four_quotes = (
        "questions:\n  - id: a\n    lang: en\n    question: q?\n    facts:\n      - quotes: ["
        + ", ".join([quote] * 4)
        + "]\n"
    )
    with pytest.raises(EvalSetError, match="1-3 quotes"):
        load_eval_set(write(tmp_path, four_quotes), docs)
    fact = f"      - quotes: [{quote}]\n"
    four_facts = "questions:\n  - id: a\n    lang: en\n    question: q?\n    facts:\n" + fact * 4
    with pytest.raises(EvalSetError, match="1-3 facts"):
        load_eval_set(write(tmp_path, four_facts), docs)


def test_question_and_quote_are_normalized(tmp_path: Path, docs: dict[str, str]) -> None:
    import unicodedata

    docs = {**docs, "fx/edge.md": "Café menu\n"}
    nfd_quote = unicodedata.normalize("NFD", "Café menu")
    body = one(nfd_quote, "fx/edge.md").replace(
        "question: q?", f"question: '  {unicodedata.normalize('NFD', 'Café?')}  '"
    )
    [q] = load_eval_set(write(tmp_path, body), docs)
    assert q.text == "Café?" and docs["fx/edge.md"][q.facts[0].quotes[0].start :].startswith("Café menu")
