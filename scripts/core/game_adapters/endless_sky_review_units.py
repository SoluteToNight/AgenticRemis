"""Complete physical review units and immutable bilingual context evidence."""
from __future__ import annotations

from collections import defaultdict

from scripts.core.batch_artifacts import fingerprint
from scripts.core.game_adapters.endless_sky_lexer import parse_text

REVIEW_CONTEXT_VERSION = "es-review-context-v1"


def _ancestor(entry, nodes, names):
    path = entry.metadata["node_path"]
    while path:
        node = nodes[path]
        if node.key in names:
            return path
        path = node.parent_path
    return entry.metadata["root_node_path"]


def _group(entry, nodes):
    metadata = entry.metadata
    root_type = metadata["root_type"]
    role = metadata["field_role"]
    root = metadata["root_node_path"]
    if root_type in {"phrase", "news"}:
        return root_type, root
    if role == "replacement":
        return "substitutions", _ancestor(entry, nodes, {"substitutions"})
    if role == "description":
        return "description", nodes[metadata["node_path"]].parent_path
    if role == "spaceport":
        return "spaceport", metadata["node_path"]
    if role in {"conversation_text", "conversation_choice", "dialog_text"}:
        return "conversation", _ancestor(entry, nodes, {"conversation", "dialog"})
    if role == "sequence_text":
        path = _ancestor(entry, nodes, {"conversation", "dialog", "spaceport"})
        return ("spaceport" if nodes[path].key == "spaceport" else "sequence"), path
    return "text", entry.key


def build_review_units(source_doc, target_doc):
    source_nodes, source_errors = parse_text(source_doc.source_text)
    target_nodes, target_errors = parse_text(target_doc.source_text)
    if any(issue.severity == "error" for issue in (*source_errors, *target_errors)):
        raise ValueError("A review file has lexer errors; repair structure before freezing tasks.")
    by_path = {node.node_path: node for node in source_nodes}
    targets = {entry.key: entry for entry in target_doc.entries}
    if len(targets) != len(target_doc.entries):
        raise ValueError("Target review entries are ambiguous.")
    source_keys = {entry.key for entry in source_doc.entries}
    if len(source_keys) != len(source_doc.entries) or set(targets) != source_keys:
        raise ValueError("Review source and target do not have a complete, unique member binding.")
    groups = defaultdict(list)
    for entry in source_doc.entries:
        if entry.key not in targets:
            raise ValueError("Source review entry has no target binding: " + entry.key)
        groups[_group(entry, by_path)].append(entry)
    contexts = {}
    by_root = defaultdict(list)
    for entry in source_doc.entries:
        by_root[entry.metadata["root_node_path"]].append(entry)
    context_ids = {}
    source_roots = _nodes_by_root(source_nodes)
    target_roots = _nodes_by_root(target_nodes)
    for root, root_entries in by_root.items():
        evidence = {"source_topology": _root_context(source_roots[root], root_entries, {root}),
                    "target_topology": _root_context(target_roots[root], [targets[item.key] for item in root_entries], {root}),
                    "members": [{"key": entry.key, "source": entry.value, "target": targets[entry.key].value,
                                 "field_role": entry.metadata["field_role"]} for entry in root_entries]}
        digest = fingerprint(evidence)
        contexts[digest] = evidence
        context_ids[root] = digest
    units = []
    for (kind, address), entries in groups.items():
        members = [{"key": entry.key, "source": entry.value, "target": targets[entry.key].value,
                    "field_role": entry.metadata["field_role"], "source_line": entry.line_number,
                    "target_line": targets[entry.key].line_number,
                    "allow_empty": entry.metadata.get("allow_empty", False),
                    "node_path": entry.metadata["node_path"], "value_index": entry.metadata["value_index"]}
                   for entry in entries]
        root_paths = {entry.metadata["root_node_path"] for entry in entries}
        evidence_ids = sorted(context_ids[root] for root in root_paths)
        identity = [source_doc.metadata["relative_path"], kind, address]
        baseline = {"members": members, "context_artifacts": evidence_ids,
                    "context_version": REVIEW_CONTEXT_VERSION}
        first = entries[0].metadata
        units.append({"unit_id": "es_unit_" + fingerprint(identity), "kind": kind,
                      "file_name": source_doc.metadata["relative_path"], "member_count": len(members),
                      "members": members, "root_type": first["root_type"],
                      "root_node_path": first["root_node_path"],
                      "root_identity": first["root_identity"], "baseline": fingerprint(baseline),
                      "context_artifacts": evidence_ids,
                      "context_version": REVIEW_CONTEXT_VERSION, "truncated": False})
    return {"units": units, "contexts": contexts}


def _nodes_by_root(nodes):
    grouped = defaultdict(list)
    for node in nodes:
        grouped["/" + node.node_path.strip("/").split("/")[0]].append(node)
    return grouped


def _root_context(nodes, entries, roots):
    editable = defaultdict(dict)
    for entry in entries:
        editable[entry.metadata["node_path"]][entry.metadata["value_index"]] = entry.key
    context = []
    for node in nodes:
        root = "/" + node.node_path.strip("/").split("/")[0]
        if root not in roots:
            continue
        tokens = [{"entry_key": editable[node.node_path][index]} if index in editable[node.node_path]
                  else {"literal": token.text} for index, token in enumerate(node.tokens)]
        context.append({"node_path": node.node_path, "parent_path": node.parent_path,
                        "line": node.line, "tokens": tokens, "raw_line": node.raw_line})
    return context
