"""Output governance for Endless Sky translations produced by a model.

The job service owns orchestration (scan → candidates → prompts → transport →
controlled save); this module owns the pure text rules applied to every model
reply before it can be prechecked and saved.  Keeping them separate keeps the
rules testable in isolation and keeps the service module inside the
architecture limits.

Two fidelity requirements come from the ES data itself and cannot be guessed
from the English source alone:

- **quotes**: when the source value is a quotation (``"Hail, captain!"``), the
  quote marks are translated content — the game prints the value verbatim.
  The existing Chinese corpus renders them with Chinese quotation marks (of
  8,670 quote-wrapped source entries, 7,659 existing translations use ``“”``,
  982 keep ASCII ``"``, and 29 drop the wrapper), so a reply is normalised to
  exactly one ``“…”`` pair when the source is quote-wrapped.  A reply that
  already closes its own quotation (``她解释道：“…”``) is left alone instead of
  being wrapped a second time, and a reply that is merely wrapped in noise
  (``「…」``, ``“…”``, ``` `…` ```) is unwrapped first.
- **edge whitespace**: dialogue and log values often start with a tab and some
  hail fragments end with a space, which the engine concatenates verbatim.
  The reply's surrounding noise is trimmed, but the source entry's own leading
  and trailing whitespace is mirrored back; otherwise
  ``es.whitespace_anomaly`` (the same rule group as the save precheck) would
  record what the pipeline itself introduced and the display would lose its
  indent.
"""
from __future__ import annotations

from typing import Optional, Tuple

# Quote pairs a model reply may arrive wrapped in.  Such a wrapper is display
# noise and is removed once; the wrapper that matters is the source entry's own.
_REPLY_WRAPPER_PAIRS: Tuple[Tuple[str, str], ...] = (
    ('"', '"'), ("\u201c", "\u201d"), ("\u2018", "\u2019"),
    ("\u300c", "\u300d"), ("`", "`"),
)

# Quote pairs that mark a *quoted source value* (dialogue / log lines).  The
# English tree writes ASCII quotes; the Chinese corpus renders them as “”.
_SOURCE_QUOTE_PAIRS: Tuple[Tuple[str, str], ...] = (
    ('"', '"'), ("\u201c", "\u201d"),
)
_CANONICAL_QUOTE_OPEN = "\u201c"
_CANONICAL_QUOTE_CLOSE = "\u201d"


def source_quote_wrapper(source: str) -> Optional[Tuple[str, str]]:
    """The wrapper pair of the source value's body, ignoring edge whitespace.

    Comparing against the raw source would miss the common ES shape
    ``'\\t"…"'`` (tab-indented dialogue): the value does not *start* with a
    quote, so the quote pair looked like model noise and was stripped.
    """
    body = (source or "").strip()
    for left, right in _SOURCE_QUOTE_PAIRS:
        if len(body) >= 2 and body.startswith(left) and body.endswith(right):
            return left, right
    return None


def ends_its_own_quotation(text: str, source_pair: Tuple[str, str]) -> bool:
    """True when the value already closes a quotation of its own.

    Only then does wrapping the whole value nest quotes wrongly: the value ends
    on a closing mark without opening one (``她解释道：“…”``).  A value that
    merely *contains* quotes (``“A，”她说。“B。”``) is still one quotation and
    must keep its outer pair.
    """
    closes = (_CANONICAL_QUOTE_CLOSE, source_pair[1])
    opens = (_CANONICAL_QUOTE_OPEN, source_pair[0])
    if not any(text.endswith(mark) for mark in closes):
        return False
    return not any(text.startswith(mark) for mark in opens)


def strip_edge_marks(text: str, source_pair: Tuple[str, str]) -> str:
    """Drop the quote characters hugging the edges, keeping inner spacing."""
    for marks in ((_CANONICAL_QUOTE_OPEN, _CANONICAL_QUOTE_CLOSE), source_pair):
        left, right = marks
        if text.startswith(left):
            text = text[len(left):]
        if text.endswith(right):
            text = text[: -len(right)]
    return text


def normalize_translation(value: str, source: str) -> str:
    """Trim the reply's noise, then restore the source value's shape."""
    text = (value or "").strip()
    for left, right in _REPLY_WRAPPER_PAIRS:
        if len(text) >= 2 and text.startswith(left) and text.endswith(right):
            text = text[len(left): len(text) - len(right)]
            break
    if not text.strip():
        return ""
    wrapper = source_quote_wrapper(source)
    if wrapper is None:
        text = text.strip()
    elif ends_its_own_quotation(text, wrapper):
        text = text.strip()
    else:
        text = strip_edge_marks(text, wrapper)
        if not text.strip():
            return ""
        text = f"{_CANONICAL_QUOTE_OPEN}{text}{_CANONICAL_QUOTE_CLOSE}"
    leading = source[: len(source) - len(source.lstrip())]
    trailing = source[len(source.rstrip()):]
    return leading + text + trailing


__all__ = [
    "normalize_translation",
    "source_quote_wrapper",
    "ends_its_own_quotation",
    "strip_edge_marks",
]
