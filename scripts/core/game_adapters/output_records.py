"""Read package provenance for validation and source-to-target proofreading."""
import copy
import json
from pathlib import Path

from .workflow_bridge import MANIFEST, safe_output

# Package manifest JSONs (one per translation root; the Endless Sky import
# pipeline's manifest holds every file's full record set) were re-read and
# re-parsed on every output_record() call — and manifest discovery calls it
# once per translation file per rebuild, so each proofreading GET/save
# re-parsed the same JSON hundreds of times.  Cache the parsed manifest per
# stat signature: every writer goes through json.dumps + write (acknowledge)
# or atomic_write(), both of which land a fresh mtime, so a write invalidates
# its own entry.  Callers receive a per-file deep copy, so no caller can
# poison the cached manifest through the returned record (all current callers
# are read-only).
_MANIFEST_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}


def _cached_manifest(manifest_path: Path) -> dict | None:
    """Parsed manifest keyed by (mtime_ns, size); None = cache miss / unreadable."""
    try:
        stat = manifest_path.stat()
        signature = (stat.st_mtime_ns, stat.st_size)
        key = str(manifest_path.resolve()).casefold()
    except OSError:
        return None
    cached = _MANIFEST_CACHE.get(key)
    if cached is not None and cached[0] == signature:
        return cached[1]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        # Surface read/parse failures to the caller exactly like before;
        # failed manifests are never cached.
        return None
    _MANIFEST_CACHE[key] = (signature, manifest)
    return manifest


def note_manifest_write(manifest_path: Path, manifest: dict) -> None:
    """Publish a manifest a writer just committed (post-write stat signature).

    Writers that rewrite the whole manifest (``review_state.acknowledge``)
    call this right after the write so the next ``output_record()`` hits the
    cache instead of re-parsing the JSON that writer just built in memory.
    """
    try:
        stat = manifest_path.stat()
        signature = (stat.st_mtime_ns, stat.st_size)
        key = str(manifest_path.resolve()).casefold()
    except OSError:
        return
    _MANIFEST_CACHE[key] = (signature, manifest)


def _find_output_record(target: Path) -> tuple[Path | None, dict]:
    for parent in target.parents:
        candidate = parent / MANIFEST
        if not candidate.is_file():
            continue
        manifest = _cached_manifest(candidate)
        if manifest is None:
            manifest = json.loads(candidate.read_text(encoding="utf-8"))
        record = manifest.get("files", {}).get(target.relative_to(parent).as_posix())
        if record is not None:
            return parent, record
    return None, {}


def output_record(path: str | Path) -> tuple[Path | None, dict]:
    parent, record = _find_output_record(Path(path).resolve())
    return parent, copy.deepcopy(record)


def output_needs_review(resolved: Path) -> bool:
    _, record = _find_output_record(resolved)
    return any(entry.get("needs_review") for entry in record.get("entries", []))


def source_values(path: str | Path) -> dict[str, str]:
    _, record = output_record(path)
    return {entry["key"]: entry["source"] for entry in record.get("entries", [])}


def output_files(root: str | Path, language: str) -> list[str]:
    files = []
    for path in Path(root).rglob(MANIFEST):
        manifest = json.loads(path.read_text(encoding="utf-8"))
        for relative, record in manifest.get("files", {}).items():
            if record.get("language") == language:
                target = safe_output(path.parent, relative)
                if target.is_file():
                    files.append(str(target))
    return sorted(set(files))
