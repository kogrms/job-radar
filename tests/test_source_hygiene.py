"""No invisible characters in code, docs or config.

A bidi override or a zero-width character in source reads differently from how it runs (Trojan Source), and
the agent's file tools have twice turned `\\u` escapes into the characters themselves (agent-log,
2026-12-07). Data fixtures under `evals/` hold such characters on purpose (injection cases) and are
skipped.
"""

import subprocess
import unicodedata
from pathlib import Path

HIDDEN = {"Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp"}
CHECKED = {".py", ".md", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".txt", ".example", ""}
SKIPPED_DIRS = ("evals/",)


def tracked_files() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "-co", "--exclude-standard"], capture_output=True, text=True, check=True
    ).stdout
    return [
        Path(name)
        for name in out.splitlines()
        if Path(name).suffix in CHECKED and not name.startswith(SKIPPED_DIRS) and Path(name).name != ".env"
    ]


def test_no_invisible_characters_in_tracked_text_files() -> None:
    found = []
    files = tracked_files()
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError):
            continue
        for number, line in enumerate(text.split("\n"), 1):
            for ch in line:
                if ch not in "\t\r" and unicodedata.category(ch) in HIDDEN:
                    found.append(f"{path}:{number}: U+{ord(ch):04X} {unicodedata.name(ch, '?')}")
    assert any(p.name == "render.py" for p in files)
    assert not found, "write these as \\u escapes:\n" + "\n".join(found)
