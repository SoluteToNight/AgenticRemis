"""Read-only project discovery and capability projection for game adapters."""
from __future__ import annotations

import threading
import uuid
from pathlib import Path

from .registry import adapter_for_path, game_capabilities, resource_adapter

# Entry counts and per-document diagnostics keyed by each file's stat
# signature.  Manifest discovery used to re-parse every source and translation
# file on every build — and proofreading GET/save each rebuild the manifest —
# so one large-project request paid a full-tree parse (O(tree) per request).
# atomic_write() always lands a fresh mtime (temp file + replace), so any
# controlled save invalidates its own entry; unchanged files stay cached
# within the server process and the always-fresh semantics are unchanged.
_ENTRY_INFO_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}
_ENTRY_INFO_LOCK = threading.Lock()


def _entry_info(adapter, path: Path, metadata: dict | None, resolved: Path | None = None) -> tuple[int, list]:
    """(entry_count, diagnostics) for one file, re-parsed only when it changed."""
    try:
        key = str(resolved if resolved is not None else path.resolve()).casefold()
        stat = path.stat()
        signature = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        key, signature = "", None
    if signature is not None:
        with _ENTRY_INFO_LOCK:
            cached = _ENTRY_INFO_CACHE.get(key)
        if cached is not None and cached[0] == signature:
            info = cached[1]
            return info["count"], list(info["diagnostics"])
    document = adapter.parse(path, metadata)
    info = {"count": len(document.entries),
            "diagnostics": list(document.metadata.get("diagnostics", []))}
    if signature is not None:
        with _ENTRY_INFO_LOCK:
            _ENTRY_INFO_CACHE[key] = (signature, info)
    return info["count"], info["diagnostics"]


def inspect_support(game_id: str, root: str, language: str = "en",
                    game_version: str | None = None) -> dict:
    adapter = resource_adapter(game_id)
    response = {"game_id": game_id, "capabilities": game_capabilities(game_id),
                "diagnostics": [], "resources": [], "metadata": {}}
    if not adapter:
        return response
    try:
        discovery = adapter.discover(Path(root), {"code": language}, game_version)
        response["diagnostics"] = [d.as_dict() for d in discovery.diagnostics]
        response["metadata"] = discovery.metadata
        for resource in discovery.resources:
            try:
                count, diagnostics = _entry_info(
                    adapter, resource.path, {"source_root": root, **resource.metadata})
                response["resources"].append({"path": str(resource.path),
                                              "entry_count": count})
                response["diagnostics"].extend(diagnostics)
            except (OSError, ValueError) as exc:
                response["diagnostics"].append({"code": "resource_parse_error", "severity": "error",
                                                "path": str(resource.path), "message": str(exc)})
    except (OSError, ValueError) as exc:
        response["diagnostics"].append({"code": "resource_discovery_error", "severity": "error",
                                        "path": root, "message": str(exc)})
    return response


def discover_manifest(project_id: str, source_path: str, translation_dirs: list[str],
                      source_language: str, game_id: str, statuses: dict | None,
                      game_version: str | None = None) -> dict:
    support = inspect_support(game_id, source_path, source_language, game_version)
    warnings = list(support["diagnostics"])
    resources = [(Path(item["path"]), "source", item["entry_count"], None)
                 for item in support["resources"]]
    seen = {str(path.resolve()).casefold() for path, _, _, _ in resources}
    for directory in translation_dirs:
        root = Path(directory)
        if not root.is_dir():
            warnings.append({"code": "directory_unavailable", "path": directory, "file_type": "translation"})
            continue
        resolved_root = root.resolve()
        for path in sorted(root.rglob("*")):
            resolved = path.resolve()
            if not path.is_file() or not resolved.is_relative_to(resolved_root):
                continue
            identity = str(resolved).casefold()
            adapter = adapter_for_path(path)
            if identity in seen or not adapter or adapter.game_id != game_id:
                continue
            seen.add(identity)
            try:
                resources.append((path, "translation", _entry_info(adapter, path, None, resolved)[0], resolved))
            except (OSError, ValueError) as exc:
                warnings.append({"code": "resource_parse_error", "path": str(path),
                                 "file_type": "translation", "message": str(exc)})
    files = []
    for path, kind, count, resolved in resources:
        file_id = str(uuid.uuid5(uuid.NAMESPACE_URL, str(path).lower().replace("\\", "/")))
        status = (statuses or {}).get(file_id, "todo")
        if kind == "translation":
            from .output_records import output_needs_review
            if output_needs_review(resolved):
                status = "proofreading"
        files.append({"file_id": file_id, "project_id": project_id, "file_path": str(path),
                      "status": status, "original_key_count": count, "line_count": count, "file_type": kind})
    return {"project_id": project_id, "files": files, "file_count": len(files),
            "scanned_paths": [source_path, *translation_dirs], "warnings": warnings}
