"""Endless Sky source-version change detection (M5 step ①, review §3.3).

The alignment entry point accepts a *new* source tree root path and diffs it
against the currently registered English source snapshot of a project.  This
step only computes a diff — it never writes back, never re-binds, and never
touches the zh translation tree or ``es_translation/``.  The report is a pure
data structure; persisting it (and the new snapshot registration it carries)
is the alignment batch's job (step ②).

Why this milestone exists (review §3.2/§3.3): an entry ``key`` is
``relative_path::node_path::role:index`` and ``node_path`` is ordinal
(sibling index per indentation level, ``endless_sky_lexer.parse_lines``).
Ordinal paths are stable only *inside* one frozen snapshot; upstream edits
that insert, delete or reorder sibling lines shift every later sibling's
ordinal path.  This service makes the resulting instability explicit instead
of pretending keys survive upstream changes:

- file level: per relative path sha256 (the same hash form the import
  manifest records, ``endless_sky_import_service.sha256_file``) classifies
  every file as ``changed`` / ``added`` / ``removed`` / ``unchanged`` —
  or ``failed`` when a side cannot be read at all (a failure is never
  silently dropped from the diff set, review §4.3).
- entry level: for every ``changed`` / ``added`` / ``removed`` file both
  available sides are parsed with the Endless Sky adapter and entries are
  classified by key alignment exactly four ways: same key and same source
  text (``unchanged``), same key but different text (``text_changed``),
  key only in the new tree (``added``), key only in the old snapshot
  (``removed``).  A pure upstream reorder therefore shows up as remove+add
  pairs of identical text under shifted ordinal keys — precisely the §3.3
  case that the alignment step ② re-binds explicitly; the diff surfaces it
  rather than hiding it behind stable-looking keys.
- version metadata: the report records old/new per-file hashes, old/new
  snapshot roots and file counts, and the aggregated entry classification
  counts.  Nothing here writes to disk (no timestamps, no random ids, so
  two runs over the same input serialize identically — the diff is
  idempotent and pure).

Zero model, zero network: the service imports no provider, client or model
code; every input is plain data (a registered project record with
``project_id`` / ``source_path``, plus the new tree root path).  The
translation tree of the project is not read at all: enumeration goes through
adapter discovery over the two source tree roots only, so an arbitrary
``.txt`` file is never claimed as an ES resource (review §3.2), while an
ES-shaped file that became unreadable surfaces as a ``failed`` file instead
of silently leaving the diff (mirroring the scan-service candidate rule in
``endless_sky_scan_service._unreadable_endless_sky_candidate``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter, resolve_root
from scripts.core.game_adapters.endless_sky_lexer import parse_text as lex_text
from scripts.core.services.endless_sky_import_service import sha256_file

# File-level diff statuses.
FILE_UNCHANGED = "unchanged"
FILE_CHANGED = "changed"
FILE_ADDED = "added"
FILE_REMOVED = "removed"
FILE_FAILED = "failed"

# Entry-level classifications (key alignment between the two parsed sides).
ENTRY_UNCHANGED = "unchanged"
ENTRY_TEXT_CHANGED = "text_changed"
ENTRY_ADDED = "added"
ENTRY_REMOVED = "removed"

_FILE_STATUSES = (FILE_UNCHANGED, FILE_CHANGED, FILE_ADDED, FILE_REMOVED, FILE_FAILED)
_ENTRY_CLASSIFICATIONS = (ENTRY_UNCHANGED, ENTRY_TEXT_CHANGED, ENTRY_ADDED, ENTRY_REMOVED)


def _field(container: Any, key: str, default: Any = None) -> Any:
    """Read a field from a mapping (registered project) or an attribute object."""
    if isinstance(container, Mapping):
        return container.get(key, default)
    return getattr(container, key, default)


@dataclass(frozen=True)
class EntryDiff:
    """One entry classified by key alignment; ``None`` marks an absent side.

    Values are full texts (no truncation, review §4.2); line numbers are
    display-only metadata (review §4.3 — never identity).
    """

    key: str
    classification: str
    old_value: Optional[str] = None
    new_value: Optional[str] = None
    old_line_number: Optional[int] = None
    new_line_number: Optional[int] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "classification": self.classification,
            "old_value": self.old_value,
            "new_value": self.new_value,
            "old_line_number": self.old_line_number,
            "new_line_number": self.new_line_number,
        }


@dataclass
class FileVersionDiff:
    """Per-file diff result.

    ``entries`` carries the key-aligned classification for every diffed file:
    four-way for ``changed`` files, one-sided (all ``added`` / all
    ``removed``) for wholly added/removed files, empty for ``unchanged``
    (identical bytes ⇒ identical parse) and for files whose parse failed —
    a parse failure is recorded in ``error`` and contributes no entry
    classification rather than guessing one.
    """

    file_name: str
    status: str
    old_sha256: str = ""
    new_sha256: str = ""
    error: str = ""
    entries: List[EntryDiff] = field(default_factory=list)

    @property
    def entry_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for item in self.entries:
            counts[item.classification] = counts.get(item.classification, 0) + 1
        return {classification: counts.get(classification, 0)
                for classification in _ENTRY_CLASSIFICATIONS}

    def as_dict(self) -> Dict[str, Any]:
        return {
            "file_name": self.file_name,
            "status": self.status,
            "old_sha256": self.old_sha256,
            "new_sha256": self.new_sha256,
            "error": self.error,
            "entry_counts": self.entry_counts,
            "entries": [item.as_dict() for item in self.entries],
        }


@dataclass
class VersionDiffReport:
    """Pure-data alignment report (persistence happens in the alignment batch).

    ``old_snapshot`` / ``new_snapshot`` carry the registration data of both
    sides (tree root, file count, per-file sha256) so the alignment batch can
    persist the new snapshot as the next baseline without recomputing it.
    """

    old_root: str
    new_root: str
    old_snapshot: Dict[str, Any]
    new_snapshot: Dict[str, Any]
    files: List[FileVersionDiff] = field(default_factory=list)
    file_counts: Dict[str, int] = field(default_factory=dict)
    entry_counts: Dict[str, int] = field(default_factory=dict)

    @staticmethod
    def _names(files: List[FileVersionDiff], status: str) -> List[str]:
        return [item.file_name for item in files if item.status == status]

    @property
    def changed_files(self) -> List[str]:
        return self._names(self.files, FILE_CHANGED)

    @property
    def added_files(self) -> List[str]:
        return self._names(self.files, FILE_ADDED)

    @property
    def removed_files(self) -> List[str]:
        return self._names(self.files, FILE_REMOVED)

    @property
    def unchanged_files(self) -> List[str]:
        return self._names(self.files, FILE_UNCHANGED)

    @property
    def failed_files(self) -> List[str]:
        return self._names(self.files, FILE_FAILED)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "old_root": self.old_root,
            "new_root": self.new_root,
            "old_snapshot": self.old_snapshot,
            "new_snapshot": self.new_snapshot,
            "file_counts": dict(self.file_counts),
            "entry_counts": dict(self.entry_counts),
            "changed_files": self.changed_files,
            "added_files": self.added_files,
            "removed_files": self.removed_files,
            "unchanged_files": self.unchanged_files,
            "failed_files": self.failed_files,
            "files": [item.as_dict() for item in self.files],
        }


class EndlessSkyVersionService:
    """Source-version change detection for a registered ES project.

    Zero model / zero provider / zero writes: the constructor takes nothing
    but an optional adapter, and every call only reads the two source trees.
    """

    def __init__(self, adapter: Optional[EndlessSkyAdapter] = None):
        self.adapter = adapter or EndlessSkyAdapter()

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------
    def diff_source_tree(self, project: Any, new_source_root: str | Path) -> VersionDiffReport:
        """Diff the new source tree against the registered source snapshot.

        ``project`` is the registered project record (``project_id`` and
        ``source_path``, as the scan service reads them); the frozen English
        snapshot is the tree under ``source_path`` (``data/`` when present,
        mirroring adapter discovery).  ``new_source_root`` is the new upstream
        tree root.  The zh translation tree is never read or written.
        """
        project_id = str(_field(project, "project_id", "") or "")
        if not project_id:
            raise ValueError("project record has no project_id")
        source_root = Path(str(_field(project, "source_path", "") or ""))
        if not source_root.is_dir():
            raise ValueError(f"project source path is missing or not a directory: {source_root}")
        new_root = Path(new_source_root)
        if not new_root.is_dir():
            raise ValueError(f"new source tree root is missing or not a directory: {new_root}")

        old_tree_root = EndlessSkyAdapter._select_tree_root(source_root, {})
        new_tree_root = EndlessSkyAdapter._select_tree_root(new_root, {})
        old_files = self._enumerate_tree(old_tree_root)
        new_files = self._enumerate_tree(new_tree_root)
        old_hashes, old_failures = self._hash_tree(old_files)
        new_hashes, new_failures = self._hash_tree(new_files)

        files: List[FileVersionDiff] = []
        for relative in sorted(set(old_files) | set(new_files)):
            files.append(self._diff_one_file(
                relative,
                old_files=old_files, new_files=new_files,
                old_hashes=old_hashes, new_hashes=new_hashes,
                old_failures=old_failures, new_failures=new_failures,
            ))

        file_counts = {status: 0 for status in _FILE_STATUSES}
        for item in files:
            file_counts[item.status] += 1
        file_counts["old_total"] = len(old_files)
        file_counts["new_total"] = len(new_files)

        entry_counts = {classification: 0 for classification in _ENTRY_CLASSIFICATIONS}
        for item in files:
            for classification, count in item.entry_counts.items():
                entry_counts[classification] += count

        return VersionDiffReport(
            old_root=str(old_tree_root),
            new_root=str(new_tree_root),
            old_snapshot={
                "root": str(old_tree_root),
                "file_count": len(old_files),
                "sha256": dict(sorted(old_hashes.items())),
            },
            new_snapshot={
                "root": str(new_tree_root),
                "file_count": len(new_files),
                "sha256": dict(sorted(new_hashes.items())),
            },
            files=files,
            file_counts=file_counts,
            entry_counts=entry_counts,
        )

    # ------------------------------------------------------------------
    # Enumeration and hashing
    # ------------------------------------------------------------------
    def _enumerate_tree(self, tree_root: Path) -> Dict[str, Path]:
        """ES resources of one tree, keyed by tree-relative posix path.

        Adapter discovery is the authority for ES-ness (review §3.2).  An
        ES-shaped file that cannot be opened or strictly decoded would fail
        discovery and silently drop out of the diff, so it is added as a
        candidate and surfaces as a ``failed`` file with its real error
        (mirroring ``endless_sky_scan_service``).
        """
        files: Dict[str, Path] = {}
        discovery = self.adapter.discover(tree_root, {})
        for resource in discovery.resources:
            files[resource.relative_path] = resource.path
        try:
            candidates = sorted(tree_root.rglob("*.txt"))
        except OSError:
            candidates = []
        for path in candidates:
            try:
                relative = path.relative_to(tree_root).as_posix()
            except ValueError:
                continue
            if relative in files or any(
                    part.startswith(".") for part in Path(relative).parts):
                continue
            if self._es_shaped_unreadable(path):
                files[relative] = path
        return files

    @staticmethod
    def _es_shaped_unreadable(path: Path) -> bool:
        """True for files that should enter the diff and fail there.

        Mirrors ``EndlessSkyScanService._unreadable_endless_sky_candidate``:
        only files whose first content line starts a registered ES root (or
        files that cannot be read at all) are returned.
        """
        try:
            raw = path.read_bytes()
        except OSError:
            return True
        text = raw.decode("utf-8", errors="replace")
        for line in text.splitlines():
            line = line.lstrip("\ufeff\t ").rstrip("\r\n")
            if not line or line.startswith("#"):
                continue
            nodes, _ = lex_text(line)
            if not nodes or not nodes[0].tokens:
                return False
            return resolve_root(nodes[0]) is not None
        return False

    @staticmethod
    def _hash_tree(files: Mapping[str, Path]) -> Tuple[Dict[str, str], Dict[str, str]]:
        """Per-file sha256 (raw bytes; the manifest source_hash form)."""
        hashes: Dict[str, str] = {}
        failures: Dict[str, str] = {}
        for relative, path in sorted(files.items()):
            try:
                hashes[relative] = sha256_file(path)
            except OSError as exc:
                failures[relative] = f"{type(exc).__name__}: {exc}"
        return hashes, failures

    # ------------------------------------------------------------------
    # Per-file diff
    # ------------------------------------------------------------------
    def _diff_one_file(self, relative: str, *, old_files: Mapping[str, Path],
                       new_files: Mapping[str, Path], old_hashes: Mapping[str, str],
                       new_hashes: Mapping[str, str], old_failures: Mapping[str, str],
                       new_failures: Mapping[str, str]) -> FileVersionDiff:
        diff = FileVersionDiff(
            file_name=relative,
            status=FILE_FAILED,
            old_sha256=old_hashes.get(relative, ""),
            new_sha256=new_hashes.get(relative, ""),
        )
        problems = []
        if relative in old_failures:
            problems.append(f"registered snapshot file unreadable: {old_failures[relative]}")
        if relative in new_failures:
            problems.append(f"new tree file unreadable: {new_failures[relative]}")
        if problems:
            diff.error = "; ".join(problems)
            return diff

        in_old = relative in old_files
        in_new = relative in new_files
        if not in_old:
            diff.status = FILE_ADDED
            self._attach_one_sided(diff, new_files[relative], side="new")
            return diff
        if not in_new:
            diff.status = FILE_REMOVED
            self._attach_one_sided(diff, old_files[relative], side="old")
            return diff
        if old_hashes[relative] == new_hashes[relative]:
            diff.status = FILE_UNCHANGED
            return diff

        diff.status = FILE_CHANGED
        try:
            diff.entries = self._entry_diffs(
                relative,
                self._read_text(old_files[relative]),
                self._read_text(new_files[relative]),
            )
        except (OSError, UnicodeError, ValueError) as exc:
            # Honest hole in the report: byte-level change is proven by the
            # hashes, but no entry classification can be computed for a side
            # that does not parse; the error says exactly what failed.
            diff.entries = []
            diff.error = f"{type(exc).__name__}: {exc}"
        return diff

    def _attach_one_sided(self, diff: FileVersionDiff, path: Path, *, side: str) -> None:
        """Classify every entry of a wholly added/removed file on one side."""
        try:
            entries = self._parse_entries(diff.file_name, self._read_text(path))
        except (OSError, UnicodeError, ValueError) as exc:
            diff.entries = []
            diff.error = f"{type(exc).__name__}: {exc}"
            return
        classification = ENTRY_ADDED if side == "new" else ENTRY_REMOVED
        diff.entries = [
            EntryDiff(
                key=key,
                classification=classification,
                **({"new_value": entry.value, "new_line_number": entry.line_number}
                   if side == "new" else
                   {"old_value": entry.value, "old_line_number": entry.line_number}),
            )
            for key, entry in sorted(entries.items())
        ]

    def _entry_diffs(self, file_name: str, old_text: str, new_text: str) -> List[EntryDiff]:
        """Key-aligned four-way classification over both parsed sides."""
        old_by_key = self._parse_entries(file_name, old_text)
        new_by_key = self._parse_entries(file_name, new_text)
        result: List[EntryDiff] = []
        for key in sorted(set(old_by_key) | set(new_by_key)):
            old = old_by_key.get(key)
            new = new_by_key.get(key)
            if old is not None and new is not None:
                classification = (ENTRY_UNCHANGED if old.value == new.value
                                  else ENTRY_TEXT_CHANGED)
            elif new is not None:
                classification = ENTRY_ADDED
            else:
                classification = ENTRY_REMOVED
            result.append(EntryDiff(
                key=key,
                classification=classification,
                old_value=old.value if old is not None else None,
                new_value=new.value if new is not None else None,
                old_line_number=old.line_number if old is not None else None,
                new_line_number=new.line_number if new is not None else None,
            ))
        return result

    def _parse_entries(self, file_name: str, text: str) -> Dict[str, Any]:
        """Parse one side with the adapter; keys use the tree-relative path."""
        document = self.adapter.parse_text(
            text, Path(file_name), {"relative_path": file_name})
        return {entry.key: entry for entry in document.entries}

    @staticmethod
    def _read_text(path: Path) -> str:
        with path.open("r", encoding="utf-8", newline="") as handle:
            return handle.read()


__all__ = [
    "EndlessSkyVersionService",
    "VersionDiffReport",
    "FileVersionDiff",
    "EntryDiff",
    "FILE_UNCHANGED", "FILE_CHANGED", "FILE_ADDED", "FILE_REMOVED", "FILE_FAILED",
    "ENTRY_UNCHANGED", "ENTRY_TEXT_CHANGED", "ENTRY_ADDED", "ENTRY_REMOVED",
]
