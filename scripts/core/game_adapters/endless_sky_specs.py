"""Endless Sky root/field registry and variable rules (ported reference data).

This is the *declarative* half of the adapter: the root and field specs ported
from ``es_translation/translation_memory/inventory/registry.py`` plus the
variable/quote token rules ported from ``inventory/adapters.py``
``FORMAT_PATTERN`` (the multiset rule is review §4.1).  The extraction layer
that consumes these specs lives in ``endless_sky_entries``; the adapter that
exposes them as the four Remis responsibilities lives in ``endless_sky``.

Nothing here reads or writes game data: the tables are pure module constants.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .endless_sky_lexer import Node


# ---------------------------------------------------------------------------
# Root and field registry, ported from inventory/registry.py.
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class FieldSpec:
    key: tuple[str, ...]
    field_role: str
    classification: str = "translatable"
    value_index: int | None = None
    allow_empty: bool = False


@dataclass(frozen=True)
class RootSpec:
    key: tuple[str, ...]
    extractor: str
    identity_index: int | None = 1
    fields: tuple[FieldSpec, ...] = ()

    @property
    def root_type(self) -> str:
        return " ".join(self.key)


def _field(key: str, role: str, **kwargs) -> FieldSpec:
    return FieldSpec(tuple(key.split()), role, **kwargs)


COMMON_OBJECT_FIELDS = (
    _field("description", "description"),
    _field("display name", "display_name"),
    _field("noun", "noun"),
    _field("plural", "plural"),
)

MISSION_FIELDS = (
    _field("name", "name"),
    _field("description", "description"),
    _field("blocked", "blocked_message"),
    _field("clearance", "clearance_message"),
    _field("illegal", "illegal_message", value_index=2),
    _field("landing message", "landing_message"),
)

INTERFACE_FIELDS = (
    _field("label", "label", value_index=1),
    _field("wrapped label", "wrapped_label", value_index=1),
    _field("button", "button", value_index=2),
    _field("wrapped button", "wrapped_button", value_index=2),
    _field("string", "string_key", classification="functional_reference"),
    _field("wrapped string", "wrapped_string_key", classification="functional_reference"),
    _field("dynamic button", "dynamic_button_key", value_index=2, classification="functional_reference"),
    _field("wrapped dynamic button", "wrapped_dynamic_button_key", value_index=2,
           classification="functional_reference"),
)

# ``skip`` covers roots the reference inventory classifies as functional,
# lexical cache or control data: they carry no translatable display token.
_ROOT_SPECS = (
    RootSpec(("color",), "skip"),
    RootSpec(("conversation",), "sequence"),
    RootSpec(("display capacities",), "literal", identity_index=None),
    RootSpec(("effect",), "ordinary", fields=COMMON_OBJECT_FIELDS),
    RootSpec(("event",), "ordinary", fields=COMMON_OBJECT_FIELDS),
    RootSpec(("fleet",), "ordinary", fields=COMMON_OBJECT_FIELDS),
    RootSpec(("formation",), "ordinary", fields=COMMON_OBJECT_FIELDS),
    RootSpec(("galaxy",), "ordinary", fields=COMMON_OBJECT_FIELDS),
    RootSpec(("government",), "ordinary", fields=COMMON_OBJECT_FIELDS),
    RootSpec(("hazard",), "ordinary", fields=COMMON_OBJECT_FIELDS),
    RootSpec(("help",), "literal"),
    RootSpec(("interface",), "ordinary", fields=INTERFACE_FIELDS),
    RootSpec(("landing message",), "literal", identity_index=None),
    RootSpec(("message",), "literal"),
    RootSpec(("message category",), "ordinary", fields=COMMON_OBJECT_FIELDS),
    RootSpec(("minable",), "ordinary", fields=COMMON_OBJECT_FIELDS),
    RootSpec(("mission",), "mission", fields=MISSION_FIELDS),
    RootSpec(("news",), "news"),
    RootSpec(("outfit",), "ordinary", fields=COMMON_OBJECT_FIELDS + (
        _field("category", "category", classification="functional_reference"),)),
    RootSpec(("outfitter",), "skip"),
    RootSpec(("person",), "ordinary", fields=COMMON_OBJECT_FIELDS),
    RootSpec(("phrase",), "phrase"),
    RootSpec(("planet",), "ordinary", fields=COMMON_OBJECT_FIELDS + (
        _field("spaceport", "spaceport", allow_empty=True),)),
    RootSpec(("planet mass",), "skip"),
    RootSpec(("confusion",), "skip"),
    RootSpec(("rating",), "literal"),
    RootSpec(("ship",), "ordinary", identity_index=2, fields=COMMON_OBJECT_FIELDS),
    RootSpec(("shipyard",), "skip"),
    RootSpec(("star",), "ordinary", fields=COMMON_OBJECT_FIELDS),
    RootSpec(("start",), "ordinary", fields=(
        _field("name", "name"), _field("description", "description"))),
    RootSpec(("substitutions",), "substitutions", identity_index=None),
    RootSpec(("swizzle",), "skip"),
    RootSpec(("system",), "ordinary", fields=COMMON_OBJECT_FIELDS),
    RootSpec(("test",), "skip"),
    RootSpec(("test-data",), "skip"),
    RootSpec(("tip",), "literal"),
    RootSpec(("trade",), "skip"),
    RootSpec(("wormhole",), "ordinary", fields=COMMON_OBJECT_FIELDS),
    RootSpec(("category",), "skip"),
    RootSpec(("gamerules preset",), "ordinary", fields=COMMON_OBJECT_FIELDS),
    RootSpec(("gamerules",), "skip"),
    RootSpec(("disable",), "skip"),
    RootSpec(("overwrite",), "skip"),
    RootSpec(("link",), "skip"),
    RootSpec(("unlink",), "skip"),
)

ROOT_SPECS_BY_KEY = {spec.key: spec for spec in _ROOT_SPECS}

_KNOWN_COMPOUND_KEYS = frozenset({
    "display name", "landing message", "message category", "dynamic button",
    "wrapped label", "wrapped string", "wrapped button", "wrapped dynamic button",
    "on offer", "on accept", "on complete", "on fail", "on visit",
    "to offer", "to display", "to complete", "to fail", "to accept",
})


def _longest_match(tokens: tuple[str, ...], choices: dict[tuple[str, ...], object]):
    for size in range(len(tokens), 0, -1):
        match = choices.get(tokens[:size])
        if match is not None:
            return match
    compound = [value for key, value in choices.items()
                if tokens and tokens[0] == " ".join(key)]
    return max(compound, key=lambda spec: len(spec.key)) if compound else None


def resolve_root(node: Node) -> RootSpec | None:
    return _longest_match(node.token_texts, ROOT_SPECS_BY_KEY)


def match_field(spec: RootSpec, node: Node) -> FieldSpec | None:
    return _longest_match(node.token_texts, {field.key: field for field in spec.fields})


def _long_key(node: Node) -> str:
    tokens = node.token_texts
    if len(tokens) >= 2 and " ".join(tokens[:2]) in _KNOWN_COMPOUND_KEYS:
        return " ".join(tokens[:2])
    return tokens[0] if tokens else ""


def _key_length(node: Node, key: tuple[str, ...]) -> int:
    if node.tokens and node.tokens[0].text == " ".join(key):
        return 1
    return len(key)


# ---------------------------------------------------------------------------
# Variable and quote rules (ported from inventory/adapters.py FORMAT_PATTERN
# and shadow.py quoting; the multiset rule is review §4.1).
# ---------------------------------------------------------------------------
_VARIABLE_PATTERN = re.compile(
    r"\$\{[^}]*\}|&\{[^}]*\}|&\[[^]]*\]|<[^>\r\n]*>|\{[^}\r\n]*\}|%s|\\."
)


def variable_tokens(text: str) -> tuple[str, ...]:
    return tuple(match.group(0) for match in _VARIABLE_PATTERN.finditer(text))


__all__ = [
    "FieldSpec", "RootSpec", "COMMON_OBJECT_FIELDS", "MISSION_FIELDS",
    "INTERFACE_FIELDS", "ROOT_SPECS_BY_KEY", "resolve_root", "match_field",
    "variable_tokens",
]
