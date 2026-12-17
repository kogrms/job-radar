"""The two chunking strategies (docs/specs/week-4.md, PR 19a): offsets, headings, table rows, the cap."""

import itertools
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from job_radar.rag.chunkers import CAP, SEP, chunk_fixed, chunk_structure
from job_radar.rag.index import embed_sha
from job_radar.rag.text import mask, normalize

FIXTURES = Path(__file__).parent / "fixtures" / "rag"

words = st.text(alphabet="abcdefghij ", min_size=0, max_size=300)
blocks = st.one_of(
    words,
    words.map(lambda w: f"# {w.strip() or 'h'}"),
    words.map(lambda w: f"## {w.strip() or 'h'}"),
    words.map(lambda w: f"- {w}"),
    st.just("| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |"),
    st.just("```\ncode @x\n```"),
    st.just(""),
    st.just("word " * 400),
)
documents = st.lists(blocks, max_size=12).map("\n".join)


@settings(max_examples=200)
@given(documents)
def test_every_chunk_is_an_exact_slice_under_the_cap(doc: str) -> None:
    for chunks in (chunk_fixed(doc, "d.md"), chunk_structure(doc, "d.md")):
        for c in chunks:
            assert doc[c.start : c.end] == c.text
            assert 0 < len(c.text) <= CAP
            assert c.text == c.text.strip()
        assert [c.ord for c in chunks] == list(range(len(chunks)))


@settings(max_examples=200)
@given(documents)
def test_a_structure_chunk_never_crosses_a_heading(doc: str) -> None:
    for c in chunk_structure(doc, "d.md"):
        assert not any(line.lstrip().startswith("#") and " " in line for line in c.text.split("\n")[1:]) or (
            c.text.startswith("```")
        )


def test_fixed_windows_overlap_and_cover_the_text() -> None:
    doc = " ".join(f"w{i}" for i in range(600))
    chunks = chunk_fixed(doc, "d.md")
    assert len(chunks) > 2
    for a, b in itertools.pairwise(chunks):
        assert b.start < a.end  # overlap
    assert chunks[0].start == 0 and chunks[-1].end == len(doc)


def test_a_row_chunk_holds_the_row_only_and_its_header_goes_to_embed_text() -> None:
    doc = "# T\n\n| Area | Years |\n|---|---|\n| Backend | 5 |\n| Frontend | 4 |\n"
    rows = [c for c in chunk_structure(doc, "d.md") if c.text.startswith("|")]
    assert [c.text for c in rows] == ["| Backend | 5 |", "| Frontend | 4 |"]
    for c in rows:
        assert doc[c.start : c.end] == c.text
        assert c.embed_text == f"d.md{SEP}T\n| Area | Years |\n{c.text}"


def test_identical_rows_under_different_headings_get_different_embed_shas() -> None:
    doc = "# One\n\n| k | v |\n|---|---|\n| same | 1 |\n\n# Two\n\n| k | v |\n|---|---|\n| same | 1 |\n"
    rows = [c for c in chunk_structure(doc, "d.md") if c.text == "| same | 1 |"]
    assert len(rows) == 2 and embed_sha(rows[0]) != embed_sha(rows[1])


def test_heading_paths_follow_the_levels() -> None:
    doc = "# A\n\npara a\n\n## B\n\npara b\n\n### C\n\npara c\n\n## D\n\npara d\n"
    paths = {c.text: c.heading_path for c in chunk_structure(doc, "f.md")}
    assert paths == {
        "para a": f"f.md{SEP}A",
        "para b": f"f.md{SEP}A{SEP}B",
        "para c": f"f.md{SEP}A{SEP}B{SEP}C",
        "para d": f"f.md{SEP}A{SEP}D",
    }


def test_a_heading_inside_a_code_block_is_not_a_heading() -> None:
    doc = "# Real\n\n```\n# not a heading\n```\n\nafter\n"
    chunks = chunk_structure(doc, "f.md")
    assert all(c.heading_path == f"f.md{SEP}Real" for c in chunks)


def test_a_long_paragraph_is_split_under_the_cap() -> None:
    doc = "# H\n\n" + "A sentence that ends here. " * 120
    chunks = chunk_structure(doc, "f.md")
    assert len(chunks) > 1 and all(len(c.text) <= CAP for c in chunks)


def test_the_fixture_profile_chunks_as_expected() -> None:
    doc = mask(normalize((FIXTURES / "profile.md").read_text())).text
    structure = chunk_structure(doc, "fx/profile.md")
    rows = [c for c in structure if c.text.startswith("| Backend")]
    assert len(rows) == 1 and "| Area | Tools | Years |" in rows[0].embed_text
    assert all(doc[c.start : c.end] == c.text for c in chunk_fixed(doc, "fx/profile.md"))


def test_an_unclosed_fence_does_not_swallow_the_headings_after_it() -> None:
    doc = "# A\n\n```\ncode\n\n## B\ntext\n"
    paths = {c.text: c.heading_path for c in chunk_structure(doc, "f.md")}
    assert paths["text"] == f"f.md{SEP}A{SEP}B"
    assert not any("## B" in t for t in paths)


def test_a_longer_fence_holds_shorter_ones_and_an_info_line_never_closes() -> None:
    doc = "# A\n\n````md\n```py\nx = 1\n```\n````\n\n## B\n\nafter\n"
    chunks = chunk_structure(doc, "f.md")
    code = [c for c in chunks if c.text.startswith("````")]
    assert len(code) == 1 and code[0].text.endswith("````") and code[0].heading_path == f"f.md{SEP}A"
    assert [c.heading_path for c in chunks if c.text == "after"] == [f"f.md{SEP}A{SEP}B"]


def test_an_unbroken_string_is_cut_at_1200_characters() -> None:
    doc = "x" * 5000
    for chunks in (chunk_fixed(doc, "f.md"), chunk_structure(doc, "f.md")):
        assert max(len(c.text) for c in chunks) <= 1200  # the spec's cap, written out
        assert "".join(c.text for c in chunk_structure(doc, "f.md")) == doc


def test_short_paragraphs_are_grouped_up_to_about_800_characters() -> None:
    doc = "# H\n\n" + "\n\n".join("p" * 99 for _ in range(50))
    chunks = chunk_structure(doc, "f.md")
    assert all(len(c.text) <= 800 for c in chunks)
    assert len(chunks) < 10  # grouped, not one chunk per paragraph


def test_two_paragraphs_that_together_pass_800_stay_apart() -> None:
    doc = "# H\n\n" + "a" * 500 + "\n\n" + "b" * 500 + "\n"
    assert [len(c.text) for c in chunk_structure(doc, "f.md")] == [500, 500]
