"""Endless Sky data-tree lexer.

Ported from the read-only reference implementation at
``es_translation/translation_memory/inventory/lexer.py`` (project workspace,
not an upstream import). It preserves the exact lexical knowledge the
migration review calls an asset (remis_migration_review.md §3.2):

- indentation-tree structure with sibling-indexed node paths,
- ``"`` and `` `` `` quoted tokens whose spans exclude the quote marks,
- backslashes as ordinary characters (matching the engine's ``DataFile``),
- ``#`` line comments only when separated by whitespace from previous tokens.

The render path additionally needs the *raw* line layout (indentation text,
line endings), so this module keeps more fidelity information than the
inventory original: every node records its raw line and indentation text, and
:func:`line_spans` maps physical lines to offsets for span-based replacement.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Iterable


def _is_separator(character: str) -> bool:
    """Endless Sky treats every code point up to 0x20 as a separator."""
    return ord(character) <= 0x20


@dataclass(frozen=True)
class Token:
    """One lexical token of a data line.

    ``start``/``end`` are zero-based offsets into the unindented line and
    exclude the surrounding quote marks. ``token_start``/``token_end`` include
    the quote marks (and only when the token is closed), which is the span a
    renderer replaces.
    """

    text: str
    start: int
    end: int
    quote: str = ""
    closed: bool = True

    @property
    def token_start(self) -> int:
        return self.start - 1 if self.quote else self.start

    @property
    def token_end(self) -> int:
        return self.end + int(bool(self.quote and self.closed))


@dataclass(frozen=True)
class LexerIssue:
    code: str
    severity: str
    message: str
    line: int | None = None


@dataclass(frozen=True)
class Node:
    line: int
    indent: int
    indent_text: str
    raw: str
    raw_line: str
    tokens: tuple[Token, ...]
    node_path: str
    parent_path: str = ""
    child_paths: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return self.tokens[0].text if self.tokens else ""

    @property
    def token_texts(self) -> tuple[str, ...]:
        return tuple(token.text for token in self.tokens)


def tokenize(line: str) -> tuple[tuple[Token, ...], tuple[LexerIssue, ...]]:
    """Tokenize one unindented data line, preserving content spans."""
    tokens: list[Token] = []
    issues: list[LexerIssue] = []
    index = 0
    separated = True
    while index < len(line):
        whitespace_start = index
        while index < len(line) and _is_separator(line[index]):
            index += 1
        separated = index > whitespace_start or not tokens
        if index >= len(line):
            break
        if line[index] == "#" and separated:
            break
        quote = line[index]
        if quote in {'"', "`"}:
            content_start = index + 1
            cursor = content_start
            while cursor < len(line) and line[cursor] != quote:
                cursor += 1
            closed = cursor < len(line)
            content_end = cursor
            tokens.append(Token(line[content_start:content_end], content_start,
                                content_end, quote, closed))
            if not closed:
                issues.append(LexerIssue(
                    "missing_closing_quote", "warning",
                    f"closing {quote} is missing"))
                break
            index = cursor + 1
            separated = False
            continue
        token_start = index
        while index < len(line) and not _is_separator(line[index]):
            index += 1
        tokens.append(Token(line[token_start:index], token_start, index))
        separated = False
    return tuple(tokens), tuple(issues)


def parse_lines(lines: Iterable[str]) -> tuple[tuple[Node, ...], tuple[LexerIssue, ...]]:
    """Parse unindented-split lines into an indentation tree.

    Line numbers are 1-based over the *original* file order, so callers must
    pass lines exactly as they appear in the document (``splitlines`` on the
    raw text is sufficient; the trailing ``\\r`` is stripped by the caller
    only if it wants the content form).
    """
    drafts: list[dict] = []
    issues: list[LexerIssue] = []
    children: dict[str, list[str]] = defaultdict(list)
    stack: list[tuple[int, str]] = []
    sibling_counts: Counter[str] = Counter()

    for line_number, raw_line in enumerate(lines, 1):
        line = raw_line.rstrip("\r\n")
        if line_number == 1 and line.startswith("\ufeff"):
            line = line[1:]

        indent_end = 0
        while indent_end < len(line) and line[indent_end] in {" ", "\t"}:
            indent_end += 1
        indent_text = line[:indent_end]
        if indent_text and any(character != indent_text[0] for character in indent_text):
            issues.append(LexerIssue(
                "mixed_indentation", "warning",
                "line indentation mixes tabs and spaces", line_number))

        content = line[indent_end:]
        parsed_tokens, token_issues = tokenize(content)
        issues.extend(LexerIssue(i.code, i.severity, i.message, line_number)
                      for i in token_issues)
        if not parsed_tokens:
            continue

        indent = len(indent_text)
        while stack and stack[-1][0] >= indent:
            stack.pop()
        parent_path = stack[-1][1] if stack else ""
        sibling_index = sibling_counts[parent_path]
        sibling_counts[parent_path] += 1
        node_path = f"{parent_path}/{sibling_index}" if parent_path else f"/{sibling_index}"
        children[parent_path].append(node_path)
        drafts.append({
            "line": line_number, "indent": indent, "indent_text": indent_text,
            "raw": content, "raw_line": raw_line, "tokens": parsed_tokens,
            "node_path": node_path, "parent_path": parent_path,
        })
        stack.append((indent, node_path))

    nodes = tuple(Node(child_paths=tuple(children.get(d["node_path"], ())), **d)
                  for d in drafts)
    return nodes, tuple(issues)


def parse_text(text: str) -> tuple[tuple[Node, ...], tuple[LexerIssue, ...]]:
    """Parse document text while keeping original line numbering."""
    return parse_lines(text.splitlines())


def line_offsets(text: str) -> tuple[int, ...]:
    """Absolute offset at which each physical line starts (index 0 = line 1)."""
    offsets = [0]
    for index, character in enumerate(text):
        if character == "\n":
            offsets.append(index + 1)
    return tuple(offsets)


def absolute_span(text: str, line_number: int, start: int, end: int, *,
                  offsets: tuple[int, ...] | None = None) -> tuple[int, int]:
    """Convert a within-line span into absolute offsets in ``text``.

    Line-1 spans are in BOM-stripped coordinates when ``text`` starts with a
    UTF-8 BOM character: :func:`parse_lines` strips that character from the
    first line before tokenizing, so converting back into raw-text offsets
    must add it again (otherwise a renderer would cut one character ahead of
    the token it meant to replace).
    """
    if offsets is None:
        offsets = line_offsets(text)
    if line_number < 1 or line_number > len(offsets):
        raise ValueError(f"line {line_number} does not exist in document")
    base = offsets[line_number - 1]
    if line_number == 1 and text.startswith("\ufeff"):
        base += 1
    return base + start, base + end


__all__ = [
    "Token", "Node", "LexerIssue", "tokenize", "parse_lines", "parse_text",
    "line_offsets", "absolute_span",
]
