"""The letter's hard checks on hand-built letters (docs/specs/week-4.md, PR 19c, "Hard checks", "Verify")."""

import pytest

from job_radar.letters.checks import Number, check, found_in, numbers, parse, sentence_breaks, strip_markers

CHUNKS = {
    1: "Built a React dashboard used by 40 support agents.",
    2: "Cut report generation time 3.2× by caching the totals.",
    3: "Backend in Python since 2010; led a team of 4.",
    4: "Worked there 2021–2026, export 2,5x faster.",
}
VACANCY = "We are a 10-person team. Apply to jobs@example.com. Stack: React, Python."


def letter(*lines: str) -> str:
    return "\n".join(lines)


GOOD = letter(
    "I build product interfaces end to end. [c:1]",
    "I cut report generation time 3.2× by caching the totals. [c:2]",
    "I have written Python backends for years. [c:3]",
    "Your stack is the one I use every day.",
)


def errors(text: str, allowed: set[int] | None = None, vacancy: str = VACANCY) -> list[str]:
    return check(
        text, allowed=CHUNKS if allowed is None else allowed, chunk_texts=CHUNKS, vacancy_text=vacancy
    )


def test_a_good_letter_passes_and_strips_its_markers() -> None:
    assert errors(GOOD) == []
    lines = parse(GOOD)
    assert [line.markers for line in lines] == [(1,), (2,), (3,), ()]
    assert lines[0].stripped == "I build product interfaces end to end."
    assert strip_markers("Done. [c:1] [c:22]") == "Done."


def test_a_marker_must_be_a_chunk_this_run_returned() -> None:
    found = errors(GOOD, allowed={1, 2})
    assert len(found) == 1 and "[c:3]" in found[0] and "no search of this run returned" in found[0]


def test_at_least_two_lines_cite() -> None:
    one = letter(
        "I build interfaces. [c:1]", "I like your product.", "I enjoy hard problems.", "Let us talk."
    )
    assert any("1 lines cite a chunk" in e for e in errors(one))


@pytest.mark.parametrize("n", [3, 7])
def test_three_or_seven_lines_fail(n: int) -> None:
    lines = ["I build interfaces. [c:1]", "I write Python. [c:3]"] + ["I like this role."] * (n - 2)
    assert any(f"has {n} lines" in e for e in errors(letter(*lines)))


def test_blank_lines_do_not_count() -> None:
    assert errors(GOOD.replace("\n", "\n\n")) == []


@pytest.mark.parametrize(
    "line",
    [
        "I shipped the dashboard. Then I rewrote the backend. [c:1]",
        "Я сделал дашборд. Потом переписал бэкенд. [c:1]",
        "It worked! Users noticed. [c:1]",
        'I said "done." Then we shipped. [c:1]',
    ],
)
def test_a_line_with_two_sentences_fails(line: str) -> None:
    text = letter(line, *GOOD.split("\n")[1:])
    assert any("more than one sentence" in e for e in errors(text))


@pytest.mark.parametrize(
    "line",
    [
        "I cut report generation time 3.2× by caching the totals. [c:2]",
        "I used Node.js for a study project and React at work. [c:1]",
        "I like small tools, e.g. React components, done well. [c:1]",
        "I worked with Alex V. Smith on the dashboard. [c:1]",
        "I learned from Dr. Lee how to read a profile. [c:1]",
        "Я знаю React, т.е. Это не новая для меня область. [c:1]",
    ],
)
def test_decimals_initials_and_abbreviations_are_not_sentence_ends(line: str) -> None:
    assert sentence_breaks(parse(line)[0].stripped) == []


def test_a_number_must_come_from_the_cited_chunks() -> None:
    invented = GOOD.replace("3.2×", "4.5×")
    assert any("4.5× is not in the chunks it cites" in e for e in errors(invented))
    wrong_chunk = GOOD.replace("by caching the totals. [c:2]", "by caching the totals. [c:1]")
    assert any("3.2× is not in the chunks it cites" in e for e in errors(wrong_chunk))


def test_a_number_inside_another_number_does_not_count() -> None:
    # chunk 3 holds "2010" and "4"; "10" and "201" are only substrings of 2010
    for n in ("10", "201"):
        text = GOOD.replace(
            "I have written Python backends for years. [c:3]", f"I wrote Python for {n} years. [c:3]"
        )
        assert any(f"{n} is not in the chunks it cites" in e for e in errors(text, vacancy="no numbers here"))


def test_marker_digits_never_count_as_numbers() -> None:
    assert errors(GOOD.replace("[c:1]", "[c:4] [c:1]")) == []  # 4 is a chunk id, not a claim


def test_an_uncited_number_must_be_in_the_vacancy() -> None:
    from_vacancy = GOOD.replace("Your stack is the one I use every day.", "A 10-person team suits me.")
    assert errors(from_vacancy) == []
    invented = GOOD.replace("Your stack is the one I use every day.", "I have led 12 people.")
    assert any("12 has no citation and is not in the vacancy" in e for e in errors(invented))


def test_numbers_are_normalized_and_ranges_are_two_numbers() -> None:
    assert numbers("2,5x and 2.5× and 50 %") == {Number("2.5", "×"), Number("50", "%")}
    assert numbers("2021–2026") == {Number("2021", ""), Number("2026", "")}
    comma = GOOD.replace("I have written Python backends for years. [c:3]", "Export ran 2.5× faster. [c:4]")
    assert errors(comma) == []
    both = GOOD.replace("I have written Python backends for years. [c:3]", "I was there 2021–2026. [c:4]")
    assert errors(both) == []
    one_wrong = GOOD.replace(
        "I have written Python backends for years. [c:3]", "I was there 2021–2027. [c:4]"
    )
    assert any("2027 is not in the chunks" in e for e in errors(one_wrong))


def test_a_suffix_must_match_unless_the_letter_omits_it() -> None:
    pool = {Number("6.5", "×")}
    assert found_in(Number("6.5", ""), pool)  # "6.5 times"
    assert not found_in(Number("6.5", "%"), pool)
    assert not found_in(Number("6.5", "×"), {Number("6.5", "")})


@pytest.mark.parametrize(
    "leak", ["[email]", "[phone]", "[handle]", "[url]", "me@personal.example.dev", "+381 64 123 4567"]
)
def test_masked_tokens_and_contacts_fail(leak: str) -> None:
    text = GOOD.replace("Your stack is the one I use every day.", f"Write to {leak} any time.")
    found = errors(text, vacancy="Apply to jobs@example.com. A 381 64 team.")
    assert any("masked token" in e or "email address or a phone number" in e for e in found), found


def test_the_vacancys_own_email_may_appear() -> None:
    text = GOOD.replace(
        "Your stack is the one I use every day.", "I am applying through jobs@example.com today."
    )
    assert errors(text) == []


def test_markers_belong_at_the_end_of_the_line() -> None:
    text = GOOD.replace(
        "I build product interfaces end to end. [c:1]", "I build [c:1] product interfaces end to end."
    )
    assert any("markers go at the end of the line" in e for e in errors(text))


def test_an_empty_letter_fails() -> None:
    assert errors("") == ["the letter is empty"]
    assert errors("  \n \n") == ["the letter is empty"]


def test_magnitudes_and_thousands_keep_the_real_value() -> None:
    assert numbers("2.5K users, 20k, 2.5M, 2B") == {
        Number("2.5", "K"),
        Number("20", "K"),
        Number("2.5", "M"),
        Number("2", "B"),
    }
    assert numbers("1,000 and 1,000,000") == {Number("1000", ""), Number("1000000", "")}
    assert numbers("70 тыс. и 5 млн") == {Number("70", "тыс"), Number("5", "млн")}
    assert numbers("3 Mbps") == {Number("3", "")}  # a unit is not a magnitude
    assert numbers("v1.5.2") == {Number("1.5", "")}  # no token starts inside another number
    chunks = {1: "Grew it to 2.5M users and 1,000 customers."}

    def errs(line: str) -> list[str]:
        text = "\n".join([line, "I wrote Python. [c:1]", "I like the role.", "Let us talk."])
        return check(text, allowed={1}, chunk_texts=chunks, vacancy_text="")

    assert any("2.5K is not in the chunks" in e for e in errs("Grew it to 2.5K users. [c:1]"))
    assert errs("Grew it to 2.5M users and 1000 customers. [c:1]") == []
    assert any("1000000 is not" in e for e in errs("Grew it to 1,000,000 customers. [c:1]"))


def test_a_marker_inside_the_line_fails_even_with_one_at_the_end() -> None:
    text = GOOD.replace(
        "I build product interfaces end to end. [c:1]", "I build [c:1] product interfaces. [c:1]"
    )
    assert any("markers go at the end of the line" in e for e in errors(text))


def test_a_vacancy_number_passes_in_any_line_a_known_limit() -> None:
    """The numbers check cannot tell "your 10-person team" from an injected "10 years of Rust": both take
    10 from the vacancy. The judge (19d) and the owner catch the second (card 0017)."""
    text = GOOD.replace("Your stack is the one I use every day.", "I have 10 years of Rust experience.")
    assert errors(text) == []
