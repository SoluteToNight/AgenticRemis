"""Freeze reachable Phrase and same-name News runtime definitions."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import re
import hashlib

from scripts.core.batch_artifacts import digest_file, fingerprint
from scripts.core.batch_repository import BatchConflict
from scripts.core.game_adapters.endless_sky_lexer import parse_text
from scripts.core.game_adapters.endless_sky_specs import resolve_root
from scripts.core.game_adapters.endless_sky_entries import _root_identity
from scripts.core.game_adapters.endless_sky_rules import matched_glossary_terms

REFERENCE = re.compile(r"(?:\$|&)\{([^}]+)\}")


class EndlessSkyReviewRuntime:
    def __init__(self, adapter, project, artifacts):
        self.adapter, self.project, self.artifacts = adapter, project, artifacts
        self.index = None
        self.entities = defaultdict(list)
        self.context_references = {}

    def _catalog(self):
        catalog = defaultdict(list)
        root = Path(self.project["source_path"])
        source_tree = self.adapter._select_tree_root(root, {})
        translations = list(self.project.get("translation_dirs") or [])
        observed = []
        for source_path in sorted(source_tree.rglob("*.txt")):
            relative = source_path.relative_to(source_tree).as_posix()
            if not source_path.is_file() or any(part.startswith(".") for part in source_path.relative_to(source_tree).parts):
                continue
            raw = source_path.read_bytes()
            source_hash = hashlib.sha256(raw).hexdigest()
            observed.append((relative, source_hash))
            nodes, errors = parse_text(raw.decode("utf-8"))
            if not nodes or resolve_root(nodes[0]) is None:
                continue
            if any(error.severity == "error" for error in errors):
                raise BatchConflict("review_dependency_unreadable", f"Runtime dependency cannot be parsed: {relative}")
            grouped = defaultdict(list)
            for node in nodes:
                grouped["/" + node.node_path.strip("/").split("/")[0]].append(node)
            source_dependency = {"path": str(source_path.resolve()), "hash": source_hash, "role": "source"}
            target = Path(translations[0]) / relative if translations else None
            target_groups = defaultdict(list)
            target_dependency = None
            if target and target.is_file():
                target_raw = target.read_bytes()
                target_nodes, _ = parse_text(target_raw.decode("utf-8"))
                for node in target_nodes:
                    target_groups["/" + node.node_path.strip("/").split("/")[0]].append(node)
                target_dependency = {"path": str(target.resolve()), "hash": hashlib.sha256(target_raw).hexdigest(), "role": "target"}
            for group in grouped.values():
                first = group[0]
                spec = resolve_root(first)
                if spec is None or spec.root_type not in {
                        "phrase", "news", "substitutions", "ship", "outfit", "planet", "system",
                        "government", "person", "minable", "fleet", "star", "hazard", "start"}:
                    continue
                identity = _root_identity(first, spec) if spec.identity_index is not None else ""
                payload = {"file_name": relative, "root_path": first.node_path,
                           "root_type": spec.root_type, "identity": identity,
                           "source_nodes": [{"node_path": node.node_path, "parent_path": node.parent_path,
                                             "tokens": list(node.token_texts), "line": node.line,
                                             "raw_line": node.raw_line} for node in group]}
                dependencies = [source_dependency]
                if target_dependency:
                    payload["target_nodes"] = [{"node_path": node.node_path, "tokens": list(node.token_texts),
                                                "line": node.line, "raw_line": node.raw_line}
                                               for node in target_groups[first.node_path]]
                    dependencies.append(target_dependency)
                item = {"artifact_ref": self.artifacts.put(payload), "dependencies": dependencies,
                        "nodes": group, "file_name": relative, "root_path": first.node_path,
                        "root_type": spec.root_type}
                if spec.root_type in {"phrase", "news", "substitutions"}:
                    catalog[(spec.root_type, identity)].append(item)
                elif len(identity) >= 2:
                    self.entities[identity].append(item)
        self.index = catalog
        source_inventory = fingerprint(observed)
        if source_inventory != inventory_digest(source_tree):
            raise BatchConflict("review_dependency_stale", "Source inventory changed while freezing runtime context.")
        self.inventory_dependency = {"path": str(source_tree.resolve()), "role": "source_inventory",
                                     "hash": source_inventory}

    @staticmethod
    def references(context):
        refs = set()
        nodes = context.get("source_topology", [])
        members = {member["key"]: member["source"] for member in context.get("members", [])}
        decoded = []
        for node in nodes:
            tokens = [token.get("literal", members.get(token.get("entry_key"), "")) for token in node["tokens"]]
            decoded.append({"node_path": node["node_path"], "parent_path": node["parent_path"], "tokens": tokens})
        by_path = {node["node_path"]: node for node in decoded}
        for node in decoded:
            tokens = node["tokens"]
            for token in tokens:
                refs.update(REFERENCE.findall(token))
            if len(tokens) >= 3 and tokens[1] == "phrase":
                refs.add(tokens[2])
            if tokens and tokens[0] == "phrase" and node["parent_path"] and len(tokens) > 1:
                refs.add(tokens[1])
            parent = by_path.get(node["parent_path"])
            if parent and parent["tokens"] == ["phrase"] and parent["parent_path"] and tokens:
                refs.add(tokens[0])
        return refs

    def freeze(self, unit, contexts):
        refs = set()
        for digest in unit["context_artifacts"]:
            if digest not in self.context_references:
                self.context_references[digest] = self.references(contexts[digest])
            refs.update(self.context_references[digest])
        needs_news = unit["root_type"] == "news"
        if self.index is None:
            self._catalog()
        related = self._related(unit)
        if not refs and not related and unit["root_type"] not in {"news", "phrase", "substitutions"}:
            return {"definitions": [], "related": [], "dependencies": [], "missing": [], "cycles": []}
        queue = [("phrase", name) for name in sorted(refs)]
        if needs_news:
            queue.append(("news", unit["root_identity"]))
        if unit["root_type"] == "phrase":
            queue.append(("phrase", unit["root_identity"]))
        if unit["root_type"] == "substitutions":
            queue.append(("substitutions", ""))
        visited, definitions, dependencies, missing, edges = set(), [], {}, [], {}
        for item in related:
            for dependency in item["dependencies"]:
                dependencies[dependency["path"]] = dependency
        while queue:
            key = queue.pop()
            if key in visited:
                continue
            visited.add(key)
            found = self.index.get(key, [])
            if not found:
                missing.append({"type": key[0], "name": key[1]})
            edges[key] = set()
            for item in found:
                definitions.append(item["artifact_ref"])
                for dependency in item["dependencies"]:
                    dependencies[dependency["path"]] = dependency
                next_refs = self._node_references(item["nodes"])
                edges[key].update(("phrase", name) for name in next_refs)
                queue.extend(("phrase", name) for name in sorted(next_refs))
        dependencies[self.inventory_dependency["path"]] = self.inventory_dependency
        return {"definitions": list(dict.fromkeys(definitions)), "related": [item["artifact_ref"] for item in related],
                "dependencies": sorted(dependencies.values(), key=lambda item: item["path"]),
                "missing": missing, "cycles": _cycles(edges), "load_order": "project discovery order; physical definitions retained"}

    def _related(self, unit):
        source = "\n".join(member["source"] for member in unit["members"])
        matches = matched_glossary_terms(source, {name: name for name in self.entities})
        return [item for name in matches for item in self.entities[name]
                if (item["file_name"], item["root_path"]) != (unit["file_name"], unit["root_node_path"])]

    @staticmethod
    def _node_references(nodes):
        context = {"source_topology": [{"node_path": node.node_path, "parent_path": node.parent_path,
                                        "tokens": [{"literal": token.text} for token in node.tokens]} for node in nodes]}
        return EndlessSkyReviewRuntime.references(context)


def require_dependencies(dependencies, allowed_updates=None, cache=None):
    for dependency in dependencies:
        path = dependency["path"]
        allowed = {dependency["hash"]}
        if allowed_updates and dependency["role"] == "target" and path in allowed_updates:
            allowed.add(allowed_updates[path])
        try:
            if cache is not None and path in cache:
                observed = cache[path]
            else:
                observed = inventory_digest(Path(path)) if dependency["role"] == "source_inventory" else digest_file(Path(path))
                if cache is not None:
                    cache[path] = observed
        except OSError as exc:
            raise BatchConflict("review_dependency_stale", "A frozen runtime or reference dependency disappeared.") from exc
        if observed not in allowed:
            raise BatchConflict("review_dependency_stale", "A frozen runtime or reference dependency changed.")


def inventory_digest(root):
    observed = []
    for path in sorted(root.rglob("*.txt")):
        relative = path.relative_to(root)
        if any(part.startswith(".") for part in relative.parts) or not path.is_file():
            continue
        observed.append((relative.as_posix(), digest_file(path)))
    return fingerprint(observed)


def _cycles(edges):
    seen, cycles = set(), []
    for root in sorted(edges):
        if root in seen:
            continue
        path, positions, stack = [], {}, [(root, False)]
        while stack:
            node, exiting = stack.pop()
            if exiting:
                positions.pop(node, None)
                path.pop()
                seen.add(node)
                continue
            if node in positions:
                cycles.append([name for _, name in path[positions[node]:] + [node]])
                continue
            if node in seen:
                continue
            positions[node] = len(path)
            path.append(node)
            stack.append((node, True))
            stack.extend((child, False) for child in sorted(edges.get(node, ()), reverse=True))
    return cycles
