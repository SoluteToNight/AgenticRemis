"""Keep source-change review requirements with generated translation packages."""
import json
from pathlib import Path

from .output_records import _cached_manifest, note_manifest_write, output_record
from .workflow_bridge import MANIFEST, atomic_write


def pending_keys(file_data: dict, language: str) -> set[str]:
    first = next(iter(file_data.get("adapter_key_map", {}).values()), {})
    document = first.get("adapter_document")
    if not document:
        return set()
    root = Path(document.metadata.get("project_root", document.metadata.get("source_root", document.path.parent)))
    sidecar = root / ".remis_project.json"
    if not sidecar.is_file():
        return set()
    from scripts.app_settings import resolve_path
    config = json.loads(sidecar.read_text(encoding="utf-8")).get("config", {})
    latest = {}
    sources = {entry.key: entry.value for entry in document.entries}
    for directory in config.get("translation_dirs", []):
        for path in Path(resolve_path(directory)).rglob(MANIFEST):
            manifest = json.loads(path.read_text(encoding="utf-8"))
            for record in manifest.get("files", {}).values():
                if record.get("source_path") != document.path.resolve().relative_to(root.resolve()).as_posix():
                    continue
                if record.get("language") != language:
                    continue
                for entry in record.get("entries", []):
                    key = entry["key"]
                    if key not in sources or sources[key] != entry["source"]:
                        continue
                    timestamp = path.stat().st_mtime_ns
                    if key not in latest or timestamp > latest[key][0]:
                        latest[key] = timestamp, entry.get("needs_review", False)
    return {key for key, (_, pending) in latest.items() if pending}


def acknowledge(path: Path, keys: list[str]) -> None:
    root, _ = output_record(path)
    if root is None:
        return
    manifest_path = root / MANIFEST
    # Cache-hit read: the save chain just read this manifest through
    # output_record(), so re-parsing the whole package manifest (the Endless
    # Sky one holds every file's record set) per acknowledged save is waste.
    manifest = _cached_manifest(manifest_path)
    if manifest is None:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for entry in manifest["files"][path.resolve().relative_to(root).as_posix()].get("entries", []):
        if entry["key"] in keys:
            entry["needs_review"] = False
    atomic_write(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    # The write bumped the manifest's mtime; publish the freshly written dict
    # so the next read hits the cache instead of re-parsing the JSON.
    note_manifest_write(manifest_path, manifest)
