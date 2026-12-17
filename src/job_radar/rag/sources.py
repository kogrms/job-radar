"""The private sources file and the files it selects (docs/specs/week-4.md, PR 19a).

The file (`RAG_SOURCES_FILE`, YAML) names one or more roots, each with include globs, and the owner's own
handles, which the masker keeps:

    roots:
      private: {path: /path/to/job-search, include: [cv.md, "_support/applications/*/application.md"]}
      project: {path: /path/to/repo, include: [docs/index.md]}
    owner_handles: [github.com/someone]

A document's path is `root_name/relative`. Nothing is indexed by default.
"""

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import yaml

MAX_BYTES = 2_000_000
_ROOT_NAME = re.compile(r"^[a-z0-9_-]+$")


class SourcesError(ValueError):
    """The sources file is malformed. The message names the problem, never file contents."""


@dataclass(frozen=True)
class Root:
    name: str
    path: Path
    include: tuple[str, ...]


@dataclass(frozen=True)
class SourcesConfig:
    roots: tuple[Root, ...]
    owner_handles: tuple[str, ...] = ()


def load_config(path: Path) -> SourcesConfig:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SourcesError(f"cannot read the sources file: {type(exc).__name__}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("roots"), dict) or not data["roots"]:
        raise SourcesError("the sources file needs a non-empty `roots` mapping")
    roots = []
    for name, spec in data["roots"].items():
        if not isinstance(name, str) or not _ROOT_NAME.match(name):
            raise SourcesError(f"root name {name!r}: use lowercase letters, digits, '-' or '_'")
        if not isinstance(spec, dict) or not isinstance(spec.get("path"), str):
            raise SourcesError(f"root {name}: needs `path`")
        include = spec.get("include")
        if not isinstance(include, list) or not include or not all(isinstance(g, str) for g in include):
            raise SourcesError(f"root {name}: needs a non-empty `include` list of globs")
        for glob in include:
            if glob.startswith("/") or ".." in Path(glob).parts:
                raise SourcesError(f"root {name}: glob {glob!r} must stay inside the root")
        roots.append(Root(name, Path(spec["path"]).expanduser(), tuple(include)))
    handles = data.get("owner_handles") or []
    if not isinstance(handles, list) or not all(isinstance(h, str) for h in handles):
        raise SourcesError("`owner_handles` must be a list of strings")
    return SourcesConfig(tuple(roots), tuple(handles))


@dataclass(frozen=True)
class SourceFile:
    key: str  # root_name/relative
    path: Path
    text: str  # as read, before normalization


@dataclass
class Collected:
    files: list[SourceFile] = field(default_factory=list)
    skipped: Counter[str] = field(default_factory=Counter)
    # Files that matched but were skipped: their documents stay as they were, they are not "gone" (a file
    # truncated mid-save must not lose its document).
    skipped_keys: set[str] = field(default_factory=set)
    missing_roots: list[str] = field(default_factory=list)
    empty_globs: list[str] = field(default_factory=list)  # "root: glob", for the deletion guard


def collect(cfg: SourcesConfig, max_bytes: int = MAX_BYTES) -> Collected:
    out = Collected()
    seen: set[str] = set()
    for root in cfg.roots:
        if not root.path.is_dir():
            out.missing_roots.append(root.name)
            continue
        real_root = root.path.resolve()
        for glob in root.include:
            matches = sorted(p for p in root.path.glob(glob) if p.is_file() or p.is_symlink())
            if not matches:
                out.empty_globs.append(f"{root.name}: {glob}")
            for p in matches:
                key = f"{root.name}/{p.relative_to(root.path).as_posix()}"
                if key in seen:
                    continue
                seen.add(key)
                reason, text = _read(p, real_root, max_bytes)
                if reason:
                    out.skipped[reason] += 1
                    out.skipped_keys.add(key)
                    continue
                out.files.append(SourceFile(key, p, text))
    return out


def _read(p: Path, real_root: Path, max_bytes: int) -> tuple[str | None, str]:
    """The file's text, or why it is skipped."""
    try:
        real = p.resolve(strict=True)
    except OSError:
        return "broken_link", ""
    if not real.is_relative_to(real_root):
        return "outside_root", ""
    if real.stat().st_size > max_bytes:
        return "too_large", ""
    try:
        text = real.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return "not_utf8", ""
    if "\x00" in text:  # Postgres text cannot hold it
        return "nul_byte", ""
    if not text.strip():
        return "empty", ""
    return None, text
