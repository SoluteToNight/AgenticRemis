"""Endless Sky entry extraction layer (ported inventory adapter knowledge).

Maps parsed ``.txt`` node trees onto Remis ``Entry`` records: which roots carry
translatable display tokens, which field role each token plays, the token span
used for exact rendering, and the bounded read-only block context review
workflows show.  The declarative root/field specs live in
``endless_sky_specs``; the adapter that exposes discovery/parse/render/validate
lives in ``endless_sky``.

Pure functions over already-parsed nodes: nothing here reads or writes files.
"""
from __future__ import annotations

from .contracts import Entry
from .endless_sky_lexer import Node
from .endless_sky_specs import RootSpec, _key_length, _long_key, match_field, resolve_root


# ---------------------------------------------------------------------------
# Extraction: maps the ported inventory adapter knowledge onto Entries.
# ---------------------------------------------------------------------------
def _extract_entries(nodes: tuple[Node, ...], relative: str
                     ) -> tuple[list[Entry], dict[str, int]]:
    entries: list[Entry] = []
    by_parent: dict[str, list[Node]] = {}
    for node in nodes:
        by_parent.setdefault(node.parent_path, []).append(node)
    roots = by_parent.get("", [])

    summary = {"roots": 0, "translatable_roots": 0,
               "unsupported_roots": 0, "entries": 0}
    for root in roots:
        spec = resolve_root(root)
        summary["roots"] += 1
        if spec is None or spec.extractor == "skip":
            summary["unsupported_roots"] += 1
            continue
        summary["translatable_roots"] += 1
        identity = _root_identity(root, spec)
        root_entries = _EXTRACTORS[spec.extractor](spec, root, nodes, by_parent, relative, identity)
        entries.extend(root_entries)

    entries = _dedupe_entries(entries)
    _attach_block_context(entries)
    summary["entries"] = len(entries)
    return entries, summary


def _root_identity(root: Node, spec: RootSpec) -> str:
    index = spec.identity_index
    if spec.root_type == "ship" and len(root.tokens) <= 2:
        index = 1
    if index is None or len(root.tokens) <= index:
        return spec.root_type
    return root.tokens[index].text


def _make_entry(root: Node, spec: RootSpec, node: Node, value_index: int,
                role: str, relative: str, identity: str,
                *, allow_empty: bool = False) -> Entry | None:
    if not 0 <= value_index < len(node.tokens):
        return None
    token = node.tokens[value_index]
    key = f"{relative}::{node.node_path}::{role}:{value_index}"
    metadata = {
        "relative_path": relative,
        "root_type": spec.root_type,
        "root_node_path": root.node_path,
        "root_identity": identity,
        "node_path": node.node_path,
        "field_role": role,
        "value_index": value_index,
        # Token identity: exact span inside the physical line (indent and
        # quote marks included), so rendering replaces exactly this token and
        # never a same-text lookalike elsewhere on the line.
        "token_start": node.indent + token.token_start,
        "token_end": node.indent + token.token_end,
        "quote": token.quote,
        "closed": token.closed,
        "allow_empty": allow_empty,
        "classification": "translatable",
    }
    return Entry(key, token.text, node.line, metadata)


def _descendants(root: Node, by_parent: dict[str, list[Node]]) -> list[Node]:
    """File-order descendants of ``root``."""
    result: list[Node] = []
    stack = list(reversed(by_parent.get(root.node_path, [])))
    while stack:
        node = stack.pop()
        result.append(node)
        stack.extend(reversed(by_parent.get(node.node_path, [])))
    return result


def _is_descendant(root: Node, node: Node, by_path: dict[str, Node]) -> bool:
    parent = node.parent_path
    while parent:
        if parent == root.node_path:
            return True
        parent_node = by_path.get(parent)
        if parent_node is None:
            return False
        parent = parent_node.parent_path
    return False


def _node_index(nodes: tuple[Node, ...]) -> dict[str, Node]:
    return {node.node_path: node for node in nodes}


_CONTROL_KEYS = frozenset({
    "action", "apply", "branch", "condition", "goto", "label", "scene",
    "on offer", "on accept", "on complete", "on fail", "on visit",
    "to offer", "to display", "to complete", "to fail", "to accept",
})
_ENGINE_COMMANDS = frozenset({
    "accept", "decline", "defer", "depart", "die", "explode", "fail", "flee",
    "launch", "to",
})
_CONTAINERS = frozenset({"dialog", "conversation", "spaceport"})


def _extract_ordinary(spec: RootSpec, root: Node, nodes, by_parent,
                      relative: str, identity: str) -> list[Entry]:
    entries: list[Entry] = []
    for node in _descendants(root, by_parent):
        field = match_field(spec, node)
        if field is not None and field.classification == "translatable":
            index = field.value_index if field.value_index is not None else _key_length(node, field.key)
            entry = _make_entry(root, spec, node, index, field.field_role, relative, identity,
                                allow_empty=field.allow_empty)
            if entry is not None:
                entries.append(entry)
        if _long_key(node) == "substitutions":
            entries.extend(_substitution_entries(spec, root, node, by_parent, relative, identity))
    entries.extend(_sequence_items(spec, root, by_parent, relative, identity, include_all=False))
    return entries


def _extract_mission(spec: RootSpec, root: Node, nodes, by_parent,
                     relative: str, identity: str) -> list[Entry]:
    entries: list[Entry] = []
    for node in by_parent.get(root.node_path, []):
        key = _long_key(node)
        if key == "log":
            field = None
        else:
            field = match_field(spec, node)
        if field is not None and field.classification == "translatable":
            index = field.value_index if field.value_index is not None else _key_length(node, field.key)
            if 0 <= index < len(node.tokens):
                if key == "clearance" and node.tokens[index].text == "auto":
                    continue
                entry = _make_entry(root, spec, node, index, field.field_role, relative, identity)
                if entry is not None:
                    entries.append(entry)
        if key == "substitutions":
            entries.extend(_substitution_entries(spec, root, node, by_parent, relative, identity))

    descendants = _descendants(root, by_parent)
    by_path = _node_index((root, *descendants))
    seen: set[tuple[str, int]] = set()
    for node in descendants:
        key = _long_key(node)
        if key == "conversation":
            if len(node.tokens) > 1:
                continue  # named conversation reference is functional
            entries.extend(_conversation_items(spec, root, node, descendants, by_path,
                                               relative, identity, seen))
        elif key == "dialog":
            if len(node.tokens) >= 2 and node.tokens[1].text == "phrase":
                continue  # dialog phrase reference is functional
            entries.extend(_dialog_items(spec, root, node, descendants, by_path,
                                         relative, identity, seen))
        elif key == "log":
            entry = _log_item(spec, root, node, relative, identity)
            if entry is not None:
                entries.append(entry)
    return entries


def _extract_sequence(spec: RootSpec, root: Node, nodes, by_parent,
                      relative: str, identity: str) -> list[Entry]:
    return _sequence_items(spec, root, by_parent, relative, identity, include_all=True)


def _extract_literal(spec: RootSpec, root: Node, nodes, by_parent,
                     relative: str, identity: str) -> list[Entry]:
    if spec.root_type == "landing message":
        return _landing_message_entries(spec, root, by_parent, relative, identity)
    if spec.root_type in {"message", "display capacities"}:
        children = by_parent.get(root.node_path, [])
        # Message::Load treats "phrase" and "category" values as references.
        # Display capacities use token zero as an outfit attribute key.
        return [
            entry
            for child in children
            if spec.root_type == "display capacities" or child.key == "text"
            if (entry := _make_entry(root, spec, child, 1, "text", relative, identity)) is not None
        ]
    leaves = [node for node in _descendants(root, by_parent)
              if not by_parent.get(node.node_path)]
    entries: list[Entry] = []
    if leaves:
        for leaf in leaves:
            entry = _make_entry(root, spec, leaf, 0, "text", relative, identity)
            if entry is not None:
                entries.append(entry)
    else:
        index = _key_length(root, spec.key)
        entry = _make_entry(root, spec, root, index, "text", relative, identity)
        if entry is not None:
            entries.append(entry)
    return entries


def _extract_phrase(spec: RootSpec, root: Node, nodes, by_parent,
                    relative: str, identity: str) -> list[Entry]:
    return _phrase_container(spec, root, root, by_parent, relative, identity, "phrase", 0)


def _extract_news(spec: RootSpec, root: Node, nodes, by_parent,
                  relative: str, identity: str) -> list[Entry]:
    entries: list[Entry] = []
    for index, node in enumerate(by_parent.get(root.node_path, [])):
        tokens = node.token_texts
        modifier = tokens[0] if tokens and tokens[0] in {"add", "remove"} else "set"
        key_index = 1 if modifier != "set" else 0
        key = tokens[key_index] if len(tokens) > key_index else ""
        if modifier == "remove":
            # `remove name/message` clears the phrase as a whole; nothing to translate.
            continue
        if key in {"name", "message"}:
            entries.extend(_phrase_container(spec, root, node, by_parent, relative, identity,
                                             f"news_{key}", index))
    return entries


def _extract_substitutions(spec: RootSpec, root: Node, nodes, by_parent,
                           relative: str, identity: str) -> list[Entry]:
    entries: list[Entry] = []
    for node in by_parent.get(root.node_path, []):
        if len(node.tokens) < 2:
            continue
        entry = _make_entry(root, spec, node, 1, "replacement", relative, identity)
        if entry is not None:
            entries.append(entry)
    return entries


def _substitution_entries(spec: RootSpec, root: Node, container: Node, by_parent,
                          relative: str, identity: str) -> list[Entry]:
    entries: list[Entry] = []
    for node in by_parent.get(container.node_path, []):
        if len(node.tokens) < 2:
            continue
        entry = _make_entry(root, spec, node, 1, "replacement", relative, identity)
        if entry is not None:
            entries.append(entry)
    return entries


def _phrase_container(spec: RootSpec, root: Node, container: Node, by_parent,
                      relative: str, identity: str, role_prefix: str,
                      definition_index: int) -> list[Entry]:
    entries: list[Entry] = []
    for part in by_parent.get(container.node_path, []):
        part_key = _long_key(part)
        if part_key not in {"word", "phrase", "replace"}:
            continue
        for choice in by_parent.get(part.node_path, []):
            if not choice.tokens:
                continue
            if part_key == "word":
                # Word choices hold the only translatable members; ``phrase``
                # references and ``replace`` rules stay functional data.
                entry = _make_entry(root, spec, choice, 0, f"{role_prefix}_word",
                                    relative, identity, allow_empty=True)
                if entry is not None:
                    entries.append(entry)
    return entries


def _landing_message_entries(spec: RootSpec, root: Node, by_parent,
                             relative: str, identity: str) -> list[Entry]:
    if len(root.tokens) < 2:
        return []
    entry = _make_entry(root, spec, root, 1, "text", relative, identity)
    return [entry] if entry is not None else []


def _conversation_items(spec: RootSpec, root: Node, container: Node,
                        descendants: list[Node], by_path: dict[str, Node],
                        relative: str, identity: str,
                        seen: set[tuple[str, int]]) -> list[Entry]:
    entries: list[Entry] = []
    for node in descendants:
        if not _is_descendant(container, node, by_path):
            continue
        key = _long_key(node)
        if key == "choice" and len(node.tokens) >= 2:
            if (node.node_path, 1) in seen:
                continue
            entry = _make_entry(root, spec, node, 1, "conversation_choice", relative, identity)
            if entry is not None:
                entries.append(entry)
            seen.add((node.node_path, 1))
            continue
        if (len(node.tokens) == 1 and node.tokens[0].quote
                and not _under_control_ancestor(node, container, by_path)
                and (node.node_path, 0) not in seen):
            entry = _make_entry(root, spec, node, 0, "conversation_text", relative, identity,
                                allow_empty=True)
            if entry is not None:
                entries.append(entry)
            seen.add((node.node_path, 0))
    return entries


def _dialog_items(spec: RootSpec, root: Node, container: Node,
                  descendants: list[Node], by_path: dict[str, Node],
                  relative: str, identity: str,
                  seen: set[tuple[str, int]]) -> list[Entry]:
    entries: list[Entry] = []
    if len(container.tokens) >= 2:
        entry = _make_entry(root, spec, container, 1, "dialog_text", relative, identity,
                            allow_empty=True)
        if entry is not None:
            entries.append(entry)
        seen.add((container.node_path, 1))
    for node in descendants:
        if (not _is_descendant(container, node, by_path)
                or len(node.tokens) != 1 or not node.tokens[0].quote
                or _under_control_ancestor(node, container, by_path)
                or (node.node_path, 0) in seen):
            continue
        entry = _make_entry(root, spec, node, 0, "dialog_text", relative, identity,
                            allow_empty=True)
        if entry is not None:
            entries.append(entry)
        seen.add((node.node_path, 0))
    return entries


def _log_item(spec: RootSpec, root: Node, node: Node,
              relative: str, identity: str) -> Entry | None:
    if len(node.tokens) == 2:
        index, role = 1, "log_text"
    elif len(node.tokens) == 4 and node.tokens[1].text != "scene":
        index, role = 3, "log_text"
    else:
        return None
    return _make_entry(root, spec, node, index, role, relative, identity)


def _sequence_items(spec: RootSpec, root: Node, by_parent,
                    relative: str, identity: str, *, include_all: bool) -> list[Entry]:
    entries: list[Entry] = []
    descendants = _descendants(root, by_parent)
    by_path = _node_index(tuple(descendants) + (root,))
    for node in descendants:
        key = _long_key(node)
        if key in _CONTAINERS:
            if key in {"dialog", "spaceport"} and len(node.tokens) >= 2:
                entry = _make_entry(root, spec, node, 1, "sequence_text", relative, identity,
                                    allow_empty=True)
                if entry is not None:
                    entries.append(entry)
            continue
        if not include_all and not _has_ancestor_key(node, _CONTAINERS, by_path):
            continue
        if key in _CONTROL_KEYS:
            continue
        if _has_ancestor_key(node, _CONTROL_KEYS, by_path):
            continue
        if len(node.tokens) == 1:
            if node.tokens[0].quote or (not by_parent.get(node.node_path)
                                        and key not in _ENGINE_COMMANDS):
                entry = _make_entry(root, spec, node, 0, "sequence_text", relative, identity,
                                    allow_empty=True)
                if entry is not None:
                    entries.append(entry)
    return entries


def _under_control_ancestor(node: Node, container: Node,
                            by_path: dict[str, Node]) -> bool:
    parent_path = node.parent_path
    while parent_path and parent_path != container.node_path:
        parent = by_path.get(parent_path)
        if parent is None:
            return True
        if _long_key(parent) in _CONTROL_KEYS:
            return True
        parent_path = parent.parent_path
    return False


def _has_ancestor_key(node: Node, keys: frozenset[str],
                      by_path: dict[str, Node]) -> bool:
    parent_path = node.parent_path
    while parent_path:
        parent = by_path.get(parent_path)
        if parent is None:
            return False
        if _long_key(parent) in keys:
            return True
        parent_path = parent.parent_path
    return False


def _dedupe_entries(entries: list[Entry]) -> list[Entry]:
    """One entry per physical token.

    The reference inventory tolerates the same token appearing under two
    roles (a planet ``spaceport`` is both a field and a sequence container);
    the Remis contract requires unique keys and one translation per token,
    so the first (more specific) extraction wins.
    """
    seen: set[tuple[str, int]] = set()
    result: list[Entry] = []
    for entry in entries:
        identity = (entry.metadata["node_path"], entry.metadata["value_index"])
        if identity in seen:
            continue
        seen.add(identity)
        result.append(entry)
    return result


def _attach_block_context(entries: list[Entry]) -> None:
    """Attach a bounded read-only context of sibling tokens per physical root."""
    groups: dict[tuple[str, str], list[Entry]] = {}
    for entry in entries:
        groups.setdefault(
            (entry.metadata["relative_path"], entry.metadata["root_node_path"]), []
        ).append(entry)
    window = 3
    for siblings in groups.values():
        for position, entry in enumerate(siblings):
            context = []
            for offset in range(-window, window + 1):
                index = position + offset
                if offset == 0 or not 0 <= index < len(siblings):
                    continue
                context.append({"role": siblings[index].metadata["field_role"],
                                "text": siblings[index].value})
            entry.metadata["block_context"] = tuple(context)


_EXTRACTORS = {
    "ordinary": _extract_ordinary,
    "mission": _extract_mission,
    "sequence": _extract_sequence,
    "literal": _extract_literal,
    "phrase": _extract_phrase,
    "news": _extract_news,
    "substitutions": _extract_substitutions,
}
