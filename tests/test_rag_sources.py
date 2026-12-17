"""The sources file and file selection (docs/specs/week-4.md, PR 19a)."""

from pathlib import Path

import pytest

from job_radar.rag.sources import SourcesError, collect, load_config


def write_cfg(tmp: Path, body: str) -> Path:
    path = tmp / "sources.yml"
    path.write_text(body)
    return path


def test_several_roots_and_owner_handles(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "cv.md").write_text("# CV\n")
    (tmp_path / "b" / "docs").mkdir(parents=True)
    (tmp_path / "b" / "docs" / "index.md").write_text("# Docs\n")
    cfg = load_config(
        write_cfg(
            tmp_path,
            f"roots:\n  private: {{path: {tmp_path / 'a'}, include: ['*.md']}}\n"
            f"  repo: {{path: {tmp_path / 'b'}, include: [docs/index.md]}}\nowner_handles: ['@me_here']\n",
        )
    )
    got = collect(cfg)
    assert [f.key for f in got.files] == ["private/cv.md", "repo/docs/index.md"]
    assert cfg.owner_handles == ("@me_here",)
    assert not got.missing_roots and not got.empty_globs


@pytest.mark.parametrize(
    "body",
    [
        "roots: {}",
        "roots:\n  Bad Name: {path: /x, include: ['*']}",
        "roots:\n  a: {include: ['*']}",
        "roots:\n  a: {path: /x, include: []}",
        "roots:\n  a: {path: /x, include: ['../*.md']}",
        "roots:\n  a: {path: /x, include: ['/etc/*']}",
        "roots:\n  a: {path: /x, include: ['*']}\nowner_handles: 5",
        "[not, a, mapping]",
    ],
)
def test_malformed_files_are_refused(tmp_path: Path, body: str) -> None:
    with pytest.raises(SourcesError):
        load_config(write_cfg(tmp_path, body))


def test_bad_inputs_are_skipped_and_counted(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "secret.md"
    outside.write_text("outside the root\n")
    (root / "ok.md").write_text("fine\n")
    (root / "empty.md").write_text("  \n")
    (root / "binary.md").write_bytes(b"\xff\xfe\x80 not utf-8")
    (root / "big.md").write_text("x" * 200)
    (root / "link.md").symlink_to(outside)
    (root / "dangling.md").symlink_to(tmp_path / "missing.md")
    (root / "nul.md").write_text("valid utf-8 with a \x00 byte\n")
    cfg = load_config(write_cfg(tmp_path, f"roots:\n  r: {{path: {root}, include: ['*.md']}}\n"))
    got = collect(cfg, max_bytes=100)
    assert [f.key for f in got.files] == ["r/ok.md"]
    assert got.skipped == {
        "empty": 1,
        "not_utf8": 1,
        "too_large": 1,
        "outside_root": 1,
        "broken_link": 1,
        "nul_byte": 1,
    }
    assert got.skipped_keys == {f"r/{n}.md" for n in ("empty", "binary", "big", "link", "dangling", "nul")}


def test_a_missing_root_and_an_empty_glob_are_reported(tmp_path: Path) -> None:
    (tmp_path / "r").mkdir()
    cfg = load_config(
        write_cfg(
            tmp_path,
            f"roots:\n  r: {{path: {tmp_path / 'r'}, include: ['*.md']}}\n"
            f"  gone: {{path: {tmp_path / 'nope'}, include: ['*.md']}}\n",
        )
    )
    got = collect(cfg)
    assert got.missing_roots == ["gone"] and got.empty_globs == ["r: *.md"]


def test_overlapping_globs_yield_each_file_once(tmp_path: Path) -> None:
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "cv.md").write_text("# CV\n")
    cfg = load_config(
        write_cfg(tmp_path, f"roots:\n  r: {{path: {tmp_path / 'r'}, include: ['*.md', cv.md]}}\n")
    )
    assert [f.key for f in collect(cfg).files] == ["r/cv.md"]
