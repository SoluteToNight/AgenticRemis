"""Locate one managed translation without projecting the whole project manifest."""
from pathlib import Path, PurePosixPath
from stat import FILE_ATTRIBUTE_REPARSE_POINT
import os
import uuid

from .endless_sky import EndlessSkyAdapter
from .output_records import _cached_manifest
from .project_support import _entry_info
from .registry import adapter_for_path
from .workflow_bridge import MANIFEST


def locate_review_translation(project, file_id, file_name):
    """Return a positive match only for an unambiguous managed package."""
    roots = project.get("translation_dirs", ())
    if project.get("game_id") != "endless_sky" or len(roots) != 1:
        return None
    root = Path(roots[0])
    hint = Path(file_name)
    if not root.is_absolute() or hint.anchor or ".." in hint.parts:
        return None
    target = root / hint
    try:
        source = EndlessSkyAdapter._select_tree_root(Path(project["source_path"]), {}).resolve(strict=True)
        resolved_root = root.resolve(strict=True)
        # Source discovery cannot claim a path in a disjoint translation tree.
        source_identity = PurePosixPath(source.as_posix().casefold())
        root_identity = PurePosixPath(resolved_root.as_posix().casefold())
        if (str(resolved_root) != str(root) or root_identity.is_relative_to(source_identity)
                or source_identity.is_relative_to(root_identity) or not target.is_file()):
            return None
        if not _plain_package(root, target):
            return None
        if str(uuid.uuid5(uuid.NAMESPACE_URL, str(target).lower().replace("\\", "/"))) != file_id:
            return None
        adapter = adapter_for_path(target)
        if type(adapter) is not EndlessSkyAdapter:
            return None
        # Retain the same candidate eligibility as full discovery.
        _entry_info(adapter, target, None, target)
    except (OSError, ValueError, RuntimeError):
        return None
    return {"file_id": file_id, "file_path": str(target), "file_type": "translation"}


def _plain_package(root, target):
    if any((parent / MANIFEST).is_file() for parent in root.parents):
        return False
    manifest = _cached_manifest(root / MANIFEST)
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(files, dict) or target.relative_to(root).as_posix() not in files:
        return False
    if not _regular_records(files):
        return False
    return _unaliased_target(root, target)


def _regular_records(files):
    # Discovery reads needs_review for entries in package records. Leave malformed
    # or unusual package layouts to the existing full-discovery error handling.
    return all(
        isinstance(record, dict) and isinstance(record.get("entries", []), list)
        and all(isinstance(entry, dict) for entry in record.get("entries", ()))
        for record in files.values()
    )


def _unaliased_target(root, target):
    dirs = [root]
    matches = 0
    identity = str(target).casefold()
    while dirs:
        directory = dirs.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_symlink() or (os.name == "nt" and
                        entry.stat(follow_symlinks=False).st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT):
                    return False
                if directory != root and entry.name.casefold() == MANIFEST.casefold():
                    return False
                if entry.is_dir(follow_symlinks=False):
                    dirs.append(Path(entry.path))
                elif entry.path.casefold() == identity:
                    if entry.path != str(target):
                        return False
                    matches += 1
    return matches == 1
