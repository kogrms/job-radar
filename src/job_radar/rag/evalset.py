"""The retrieval eval set (docs/specs/week-4.md, PR 19b, "Eval set"). Private: `RAG_EVAL_FILE`.

    questions:
      - id: q01
        lang: en            # or ru
        question: ...
        facts:              # 1-3 gold facts
          - quotes:         # 1-3 equivalent quotes; finding any one finds the fact
              - {path: root/relative.md, quote: "..."}

Gold lives on the source text, not on chunks, so both chunking strategies are judged on the same gold. A quote
must occur exactly once in its normalized, masked source, be at most `MAX_QUOTE` characters and stay inside
one paragraph or one table row. Errors name the file and the line, never the quoted text.
"""

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

MAX_QUOTE = 400
LANGS = ("en", "ru")


class EvalSetError(ValueError):
    pass


@dataclass(frozen=True)
class Quote:
    path: str
    start: int
    end: int


@dataclass(frozen=True)
class Fact:
    quotes: tuple[Quote, ...]


@dataclass(frozen=True)
class Question:
    id: str
    lang: str
    text: str
    facts: tuple[Fact, ...]


def _value(node: yaml.Node) -> Any:
    return yaml.safe_load(yaml.serialize(node))


def _get(node: yaml.MappingNode, key: str) -> yaml.Node | None:
    for k, v in node.value:
        if k.value == key:
            found: yaml.Node = v
            return found
    return None


def _duplicate_key(node: yaml.Node) -> str | None:
    """A key repeated in any mapping under `node` (YAML would silently keep one of them)."""
    if isinstance(node, yaml.MappingNode):
        keys = [k.value for k, _ in node.value]
        for key in keys:
            if keys.count(key) > 1:
                return str(key)
        children = [v for _, v in node.value]
    elif isinstance(node, yaml.SequenceNode):
        children = list(node.value)
    else:
        return None
    for child in children:
        if dup := _duplicate_key(child):
            return dup
    return None


def _where(file: Path, node: yaml.Node) -> str:
    return f"{file}:{node.start_mark.line + 1}"


_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]")
_FENCE = re.compile(r"^ {0,3}(```|~~~)")


def quote_problem(text: str, quote: str) -> str | None:
    """Why a quote cannot be gold in `text`, or None. Never includes the quote itself.

    A quote spanning several lines must stay in one paragraph: no blank or whitespace-only line, heading,
    code fence or table row among the lines it covers. The `structure` chunker cuts at each of those, so a
    quote across one would be unreachable for it and fair game for `fixed`."""
    if not quote:
        return "empty quote"
    if len(quote) > MAX_QUOTE:
        return f"quote is {len(quote)} characters, over {MAX_QUOTE}"
    n = len(re.findall(f"(?={re.escape(quote)})", text))  # overlapping occurrences count too
    if n != 1:
        return f"quote occurs {n} times in its source, needs exactly 1"
    if "\n" in quote:
        start = text.index(quote)
        first = text.rfind("\n", 0, start) + 1
        last = text.find("\n", start + len(quote))
        lines = text[first : len(text) if last == -1 else last].split("\n")
        if any(not line.strip() for line in lines):
            return "quote crosses a paragraph"
        if any(line.lstrip().startswith("|") for line in lines):
            return "quote crosses a table row"
        if any(_HEADING.match(line) or _FENCE.match(line) for line in lines):
            return "quote crosses a heading or a code fence"
    return None


def load_eval_set(file: Path, docs: dict[str, str]) -> list[Question]:
    """`docs` maps a document path to its normalized, masked text (what the index holds)."""
    try:
        root = yaml.compose(file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise EvalSetError(f"{file}: cannot read the eval set ({type(exc).__name__})") from exc
    questions_node = _get(root, "questions") if isinstance(root, yaml.MappingNode) else None
    if not isinstance(questions_node, yaml.SequenceNode) or not questions_node.value:
        raise EvalSetError(f"{file}: needs a non-empty `questions` list")
    out: list[Question] = []
    seen: set[str] = set()
    for qnode in questions_node.value:
        if not isinstance(qnode, yaml.MappingNode):
            raise EvalSetError(f"{_where(file, qnode)}: a question must be a mapping")
        if dup := _duplicate_key(qnode):
            raise EvalSetError(f"{_where(file, qnode)}: repeated key {dup!r}")
        q = _value(qnode)
        qid, lang, text = q.get("id"), q.get("lang"), q.get("question")
        if not isinstance(qid, str) or qid in seen:
            raise EvalSetError(f"{_where(file, qnode)}: missing or repeated id")
        seen.add(qid)
        if lang not in LANGS or not isinstance(text, str) or not text.strip():
            raise EvalSetError(f"{_where(file, qnode)}: {qid} needs lang ({'/'.join(LANGS)}) and a question")
        facts_node = _get(qnode, "facts")
        if not isinstance(facts_node, yaml.SequenceNode) or not 1 <= len(facts_node.value) <= 3:
            raise EvalSetError(f"{_where(file, qnode)}: {qid} needs 1-3 facts")
        facts = []
        for fnode in facts_node.value:
            quotes_node = _get(fnode, "quotes") if isinstance(fnode, yaml.MappingNode) else None
            if not isinstance(quotes_node, yaml.SequenceNode) or not 1 <= len(quotes_node.value) <= 3:
                raise EvalSetError(f"{_where(file, fnode)}: {qid}: a fact needs 1-3 quotes")
            quotes = []
            for item_node in quotes_node.value:
                item = _value(item_node)
                where = _where(file, item_node)
                if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                    raise EvalSetError(f"{where}: {qid}: a quote needs `path` and `quote`")
                path = item["path"]
                if path not in docs:
                    raise EvalSetError(f"{where}: {qid}: {path} is not an indexed document")
                quote = unicodedata.normalize("NFC", str(item.get("quote") or ""))
                if problem := quote_problem(docs[path], quote):
                    raise EvalSetError(f"{where}: {qid}: {problem}")
                start = docs[path].index(quote)
                quotes.append(Quote(path, start, start + len(quote)))
            facts.append(Fact(tuple(quotes)))
        out.append(Question(qid, lang, unicodedata.normalize("NFC", text.strip()), tuple(facts)))
    return out
