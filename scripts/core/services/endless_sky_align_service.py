"""Endless Sky translation re-binding alignment (M5 step ②, review §3.3).

Takes the M5 step ① change-detection report
(``endless_sky_version_service.EndlessSkyVersionService.diff_source_tree``)
and re-binds the existing Chinese translations onto the new upstream source
tree.  Every write goes through the adapter ``render`` (the base document is
the *new* source text, so the zh tree keeps mirroring the source file-for-file
and the scan service can pair entries by key), and no translation is ever
silently dropped:

- same key and same source text → the translation carries over untouched
  (``carried``; the zh value is byte-identical);
- same key, changed source text → the translation still carries over and the
  old source text is recorded as the entry's provenance, so the next scan
  emits ``es.source_changed`` (``changed``; review-queue item);
- key only in the old snapshot (removed / structure shift) → second-chance
  match inside the same file against a not-yet-bound new entry with the same
  (``field_role``, source text): the translation migrates to the new key
  (``moved`` — the §3.3 reorder case);
- second-chance match still fails → the entry joins the mismatch list, its
  full old translation value is written into the alignment report JSON
  (``report_path``), and the zh tree keeps no stale copy of it
  (``mismatch`` — the report is the only durable copy; the Agent align entry
  point always supplies the default report path, while a bare ``align_tree``
  call with ``report_path=None`` writes no report and keeps the records on
  the returned object only);
- the zh tree holds a translation value the re-bind cannot place — its key is
  in neither the registered snapshot nor the new tree (``reason:
  orphan_zh_entry``), or the key has no matching snapshot binding so the
  slot is reset to an empty word slot (``reason: zh_value_not_carried``;
  e.g. after a crashed run left the zh tree and the snapshot drifted) →
  the full zh value joins the same mismatch list under that ``reason``
  marker, so no value is ever lost without a durable copy in the report
  JSON (``mismatch`` — same durable channel as above; pass ``report_path``
  to persist it);
- key only in the new tree → an empty translation (legal empty word slot), so
  the next scan naturally reports a suspected missing translation
  (``empty_new``).

The writes are ordered for crash safety.  Classification runs first, pure:
nothing is written while the per-file re-bind outcomes are computed.  Then,
in order: the per-project *source state* file (the old-source provenance the
next scan needs for ``es.source_changed``) is persisted *before* the first
destructive per-file write — a crash later in the sequence can never leave
the tree without the bindings needed to re-derive the review items; the
per-file zh and registered-snapshot writes follow, the localization manifest
record is written after all files (same ``workflow_bridge._manifest_text``
mechanism the M3 import pipeline uses, so ``source_hash``/``entries``
provenance stays consistent for the scan and save paths), and the report is
written last.  A per-file write failure fails only that file and keeps its
computed records (the report retains the durable mismatch copy); the next
run re-detects the file from its un-updated snapshot and redoes it.
Unchanged files are never written (snapshot bytes, zh bytes, manifest record
and state entries all stay as they are), and re-running the alignment over an
already-aligned tree is a no-op: the diff finds only unchanged files, nothing
is written, and the report collapses to counts.

Source state (``.remis_es_source_state.json`` at the project tree root) is
the persisted provenance the rules layer anticipated for
``endless_sky_rules.check_source_changed``: ``files[relative][key]`` holds the
source text the *current translation* was last bound against.  For carried
entries that is the old source text (so a text change re-flags the entry),
for moved entries the new text (identical by definition of the match), and
for empty slots the new text.  The scan service feeds it into
``validate_entry`` as ``expected_source``; a successful agent save refreshes
the saved keys so the review item leaves the queue once the translation is
actually fixed.  The file contains no timestamps or random ids, so an
alignment run is deterministic and byte-idempotent.

Zero model, zero network: like the version service, every input is plain data
(a registered project record and the new tree root path); ``es_translation/``
is never touched.

This module owns the *write sequence*, the manifest/state/report persistence
and the report data model; the pure per-file decision layer lives in
``endless_sky_align_planner``.
"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.workflow_bridge import MANIFEST, atomic_write
from scripts.core.services.endless_sky_align_planner import (  # noqa: F401
    ENTRY_CARRIED,
    ENTRY_CHANGED,
    ENTRY_EMPTY_NEW,
    ENTRY_MISMATCH,
    ENTRY_MOVED,
    ENTRY_ZH_MISSING,
    EndlessSkyFilePlanner,
    FileAlignResult,
    _ENTRY_OUTCOMES,
    _FILE_ALIGNED,
    _FILE_CONFLICT,
    _FILE_FAILED,
    _FileWritePlan,
)
from scripts.core.services.endless_sky_import_service import GAME_ID
from scripts.core.services.endless_sky_version_service import (
    FILE_ADDED,
    FILE_CHANGED,
    FILE_FAILED,
    FILE_REMOVED,
    FILE_UNCHANGED,
    EndlessSkyVersionService,
    VersionDiffReport,
)

# The per-project provenance file the alignment writes and the scan service
# reads for ``es.source_changed`` (see module docstring).
SOURCE_STATE_FILENAME = ".remis_es_source_state.json"

# Default on-disk location of the full alignment report JSON when the caller
# does not name one (the Agent align entry point): the project data directory
# (registered source tree root), beside ``.remis_errors.json`` and the source
# state file.
ALIGN_REPORT_FILENAME = ".remis_es_align_report.json"


def load_source_state(source_root: str | Path) -> Dict[str, Any]:
    """Load the per-project source-state payload (tolerant of absence).

    An unreadable state file raises instead of failing open: the payload is
    provenance for ``es.source_changed``, and silently ignoring it would hide
    review-queue items (same stance as the scan service's manifest loader).
    """
    path = Path(source_root) / SOURCE_STATE_FILENAME
    if not path.is_file():
        return {"schema_version": 1, "files": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f"unreadable source state file {path}: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("files", {}), dict):
        raise ValueError(f"source state file has an unexpected shape: {path}")
    return payload


def write_source_state(source_root: str | Path, files: Mapping[str, Mapping[str, str]]) -> None:
    """Persist ``files[relative][key] = source text`` deterministically."""
    payload = {"schema_version": 1,
               "files": {name: dict(sorted(files[name].items()))
                         for name in sorted(files)}}
    atomic_write(Path(source_root) / SOURCE_STATE_FILENAME,
                 json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def _field(container: Any, key: str, default: Any = None) -> Any:
    if isinstance(container, Mapping):
        return container.get(key, default)
    return getattr(container, key, default)


@dataclass
class AlignReport:
    """Result of one alignment run (pure data; JSON via :meth:`as_dict`)."""

    project_id: str
    old_root: str
    new_root: str
    file_counts: Dict[str, int]
    entry_counts: Dict[str, int]
    files: List[FileAlignResult]
    mismatch_records: List[Dict[str, Any]]
    mismatch_history: List[Dict[str, Any]]
    snapshot_sha256: Dict[str, str]
    writes: Dict[str, Any]
    diff_summary: Dict[str, int]
    orphan_zh_files: List[str] = field(default_factory=list)
    previous_snapshot_sha256: Dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "project_id": self.project_id,
            "old_root": self.old_root,
            "new_root": self.new_root,
            "file_counts": dict(self.file_counts),
            "entry_counts": dict(self.entry_counts),
            "files": [item.as_dict() for item in self.files],
            "mismatch_records": list(self.mismatch_records),
            "mismatch_history": list(self.mismatch_history),
            "snapshot_sha256": dict(self.snapshot_sha256),
            "previous_snapshot_sha256": dict(self.previous_snapshot_sha256),
            "writes": dict(self.writes),
            "diff_summary": dict(self.diff_summary),
            "orphan_zh_files": list(self.orphan_zh_files),
        }


@dataclass
class _AlignPlanSet:
    """Phase-1 output: per-file results, write plans and pending provenance."""

    results: List[FileAlignResult] = field(default_factory=list)
    plans: List[_FileWritePlan] = field(default_factory=list)
    manifest_updates: Dict[str, Any] = field(default_factory=dict)
    manifest_removals: set = field(default_factory=set)
    state_updates: Dict[str, Dict[str, str]] = field(default_factory=dict)
    state_removals: set = field(default_factory=set)
    mismatch_records: List[Dict[str, Any]] = field(default_factory=list)


class EndlessSkyAlignError(RuntimeError):
    """Raised when the alignment cannot start safely (no writes attempted)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class EndlessSkyAlignService:
    """Re-binds existing translations onto a new upstream source tree.

    Zero model / zero provider: the constructor takes an optional adapter and
    version service; every input is a registered project record plus paths.
    """

    def __init__(self, adapter: Optional[EndlessSkyAdapter] = None,
                 version_service: Optional[EndlessSkyVersionService] = None):
        self.adapter = adapter or EndlessSkyAdapter()
        self.version_service = version_service or EndlessSkyVersionService(self.adapter)
        self.planner = EndlessSkyFilePlanner(self.adapter)

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------
    def align_tree(self, project: Any, new_source_root: str | Path,
                   *, report_path: str | Path | None = None) -> AlignReport:
        """Align the project's zh tree with the new tree and refresh provenance.

        ``project`` is the registered project record (``project_id``,
        ``source_path`` and ``translation_dirs`` as the scan service reads
        them).  ``report_path`` (optional) receives the full report JSON,
        including the complete old translation value of every mismatched
        entry; prior mismatch records of an earlier report at the same path
        are carried forward as ``mismatch_history`` so a re-run never erases
        the durable record of displaced translations.  Omitting it writes no
        report at all — the mismatch records then exist only on the returned
        object, so callers that need the durable copy must pass a path (the
        Agent align entry point always does; existing non-report files at the
        given path are refused before any write).
        """
        project_id, tree_root, zh_root = self._resolve_targets(project)

        # 预检 = 保存（在任何写入/读取之前）：report_path 只允许指向新建文件
        # 或既有的对齐报告。指向 zh/源 .txt、manifest、state 等受管文件的路径
        # 会被拒绝——报告 JSON 绝不原地覆写译文（对齐对未变更文件零重建路径）。
        self._require_report_writable(report_path)

        # M5-A 产物：变更检测（分类清单）。新根不存在时由 version service 报错。
        diff = self.version_service.diff_source_tree(project, new_source_root)
        old_tree_root = Path(diff.old_root)
        new_tree_root = Path(diff.new_root)

        # Provenance is loaded and validated *before* any write: a broken
        # manifest or state file aborts the alignment with the tree untouched.
        manifest_path = zh_root / MANIFEST
        manifest_raw = self._load_manifest_text(manifest_path)
        manifest = json.loads(manifest_raw) if manifest_raw else {}
        if manifest and manifest.get("game_id") not in ("", GAME_ID):
            raise EndlessSkyAlignError(
                "manifest_game_mismatch",
                f"The localization manifest belongs to game {manifest.get('game_id')!r}, "
                f"not {GAME_ID!r}")
        state = load_source_state(tree_root)

        zh_files = self._enumerate_zh(zh_root)
        orphans = sorted(set(zh_files) - set(diff.old_snapshot.get("sha256", {}))
                         - set(diff.new_snapshot.get("sha256", {})))

        # Phase 1 — classify every file (pure: no writes).  Each plan carries
        # its result object, so a phase-2 write failure keeps the computed
        # mismatch/changed/moved records instead of discarding them.
        plan_set = self._classify_files(diff, old_tree_root, new_tree_root,
                                        zh_root, tree_root, manifest)

        # Phase 2 — writes, ordered for crash safety: the source state (the
        # old-source provenance the next scan needs for ``es.source_changed``)
        # is durable *before* the first destructive per-file write, so a crash
        # later in the sequence can never leave the tree without the bindings
        # needed to re-derive the review items.  The manifest follows the
        # per-file writes and the report goes last.
        state_updated = self._write_state(
            tree_root, state, plan_set.state_updates, plan_set.state_removals)
        for plan in plan_set.plans:
            self._execute_plan(plan, plan_set.manifest_updates,
                               plan_set.manifest_removals, plan_set.state_removals)
        manifest_updated = self._write_manifest(
            manifest_path, manifest_raw, plan_set.manifest_updates,
            plan_set.manifest_removals)

        results = plan_set.results
        zh_writes = [item.file_name for item in results
                     if item.zh_written or item.zh_created]
        snapshot_writes = [item.file_name for item in results if item.snapshot_updated]
        snapshot_removals = [item.file_name for item in results if item.snapshot_removed]

        report = AlignReport(
            project_id=project_id,
            old_root=str(old_tree_root),
            new_root=str(new_tree_root),
            file_counts=self._file_counts(diff, results),
            entry_counts=self._entry_counts(results),
            files=results,
            mismatch_records=plan_set.mismatch_records,
            mismatch_history=self._carry_history(report_path),
            snapshot_sha256=dict(diff.new_snapshot.get("sha256", {})),
            writes={
                "zh_files_written": sorted(zh_writes),
                "snapshot_files_updated": sorted(snapshot_writes),
                "snapshot_files_removed": sorted(snapshot_removals),
                "manifest_updated": manifest_updated,
                "source_state_updated": state_updated,
            },
            diff_summary=dict(diff.entry_counts),
            orphan_zh_files=orphans,
            previous_snapshot_sha256=dict(diff.old_snapshot.get("sha256", {})),
        )
        if report_path is not None:
            self._write_report(Path(report_path), report)
        return report

    @staticmethod
    def _resolve_targets(project: Any) -> Tuple[str, Path, Path]:
        """Validate the project record and return (project_id, tree_root, zh_root)."""
        project_id = str(_field(project, "project_id", "") or "")
        if not project_id:
            raise EndlessSkyAlignError("project_missing", "project record has no project_id")
        tree_root = Path(str(_field(project, "source_path", "") or ""))
        if not tree_root.is_dir():
            raise EndlessSkyAlignError(
                "source_root_missing", f"project source path is missing or not a directory: {tree_root}")
        translation_dirs = list(_field(project, "translation_dirs", ()) or ())
        if not translation_dirs:
            raise EndlessSkyAlignError(
                "translation_dir_missing", "project has no translation_dirs registered")
        zh_root = Path(str(translation_dirs[0]))
        if not zh_root.is_dir():
            raise EndlessSkyAlignError(
                "translation_dir_missing", f"translation directory is missing: {zh_root}")
        return project_id, tree_root, zh_root

    # ------------------------------------------------------------------
    # Phase 1 — classification
    # ------------------------------------------------------------------
    def _classify_files(self, diff: VersionDiffReport, old_tree_root: Path,
                        new_tree_root: Path, zh_root: Path, tree_root: Path,
                        manifest: Mapping[str, Any]) -> _AlignPlanSet:
        """Classify the diff into results and write plans (no writes at all)."""
        plan_set = _AlignPlanSet()
        for file_diff in sorted(diff.files, key=lambda item: item.file_name):
            relative = file_diff.file_name
            if file_diff.status == FILE_UNCHANGED:
                # 未变更文件零写入：快照、zh、manifest、state 全部保持原样。
                plan_set.results.append(
                    FileAlignResult(file_name=relative, diff_status=FILE_UNCHANGED))
                continue
            if file_diff.status == FILE_FAILED:
                plan_set.results.append(FileAlignResult(
                    file_name=relative, diff_status=FILE_FAILED,
                    status=_FILE_FAILED, error=file_diff.error))
                continue
            self._classify_one(plan_set, file_diff, old_tree_root, new_tree_root,
                               zh_root, tree_root, manifest)
        return plan_set

    def _classify_one(self, plan_set: _AlignPlanSet, file_diff: Any,
                      old_tree_root: Path, new_tree_root: Path, zh_root: Path,
                      tree_root: Path, manifest: Mapping[str, Any]) -> None:
        """Classify one changed/added/removed file and record its plan."""
        relative = file_diff.file_name
        plan: Optional[_FileWritePlan] = None
        try:
            if file_diff.status == FILE_CHANGED:
                result, record, provenance, plan = self.planner.plan_changed_file(
                    relative, old_tree_root, new_tree_root, zh_root, tree_root,
                    manifest)
                plan_set.manifest_updates[relative] = record
                plan_set.state_updates[relative] = provenance
            elif file_diff.status == FILE_ADDED:
                result, record, provenance, plan = self.planner.plan_added_file(
                    relative, old_tree_root, new_tree_root, zh_root, tree_root, manifest)
                if record is not None:
                    plan_set.manifest_updates[relative] = record
                    plan_set.state_updates[relative] = provenance
            elif file_diff.status == FILE_REMOVED:
                result, plan = self.planner.plan_removed_file(
                    relative, old_tree_root, zh_root)
                plan_set.manifest_removals.add(relative)
                plan_set.state_removals.add(relative)
            else:  # pragma: no cover - diff statuses are closed above
                raise EndlessSkyAlignError(
                    "unknown_diff_status", f"unexpected diff status {file_diff.status!r}")
        except (OSError, UnicodeError, ValueError) as exc:
            # 分类阶段失败：什么都没算出来、什么都没写——裸失败结果照旧。
            result = FileAlignResult(
                file_name=relative, diff_status=file_diff.status,
                status=_FILE_FAILED, error=f"{type(exc).__name__}: {exc}")
            plan = None
        plan_set.results.append(result)
        if plan is not None:
            plan_set.plans.append(plan)
        plan_set.mismatch_records.extend(
            dict(item, file_name=relative) for item in result.mismatch_entries)

    # ------------------------------------------------------------------
    # Phase 2 — writes
    # ------------------------------------------------------------------
    def _execute_plan(self, plan: _FileWritePlan, manifest_updates: Dict[str, Any],
                      manifest_removals: set, state_removals: set) -> None:
        """Phase-2 write of one planned file; a failure fails only that file.

        The computed mismatch/changed/moved records stay on the result, so the
        report keeps the durable copy of displaced translations even when the
        write that displaced them failed (crash-window semantics).  The
        file's pending manifest/state record updates are dropped instead of
        being written behind a failed file; the next run re-detects the file
        from its un-updated snapshot and redoes the alignment.
        """
        result = plan.result
        relative = result.file_name
        try:
            if plan.snapshot_remove:
                plan.snapshot_target.unlink()
                result.snapshot_removed = True
                return
            if plan.zh_create:
                atomic_write(plan.zh_path, plan.zh_text)
                result.zh_created = True
            else:
                result.zh_written = self._write_if_changed(
                    plan.zh_path, plan.zh_current, plan.zh_text)
            plan.snapshot_target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(plan.snapshot_source, plan.snapshot_target)
            result.snapshot_updated = True
        except OSError as exc:
            result.status = _FILE_FAILED
            result.error = f"{type(exc).__name__}: {exc}"
            manifest_updates.pop(relative, None)
            manifest_removals.discard(relative)
            state_removals.discard(relative)

    # ------------------------------------------------------------------
    # Manifest / state / report persistence
    # ------------------------------------------------------------------
    def _write_manifest(self, manifest_path: Path, manifest_raw: str,
                        updates: Mapping[str, Any], removals: set[str]) -> bool:
        if not updates and not removals:
            return False
        payload = json.loads(manifest_raw) if manifest_raw else {
            "schema_version": 1, "game_id": GAME_ID, "source_mod_id": None}
        files = dict(payload.get("files") or {})
        for relative, record in updates.items():
            files[relative] = record
        for relative in removals:
            files.pop(relative, None)
        payload["files"] = {name: files[name] for name in sorted(files)}
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        if text == manifest_raw:
            return False
        atomic_write(manifest_path, text)
        return True

    def _write_state(self, tree_root: Path, state: Mapping[str, Any],
                     updates: Mapping[str, Mapping[str, str]],
                     removals: set[str]) -> bool:
        files = dict(state.get("files") or {})
        if not updates and not removals:
            return False
        for relative, provenance in updates.items():
            files[relative] = dict(provenance)
        for relative in removals:
            files.pop(relative, None)
        if _canonical({"schema_version": 1, "files": files}) == _canonical(state):
            return False
        write_source_state(tree_root, files)
        return True

    @classmethod
    def _require_report_writable(cls, report_path: str | Path | None) -> None:
        """Precheck (= save): ``report_path`` may only create or overwrite a report.

        The report is written *last* and blindly replaces whatever is at the
        path, while unchanged files get zero rebuild writes — so a path that
        points at a zh/源 ``.txt`` file, the manifest, the source state or any
        other non-report file would silently destroy its content with report
        JSON (service self-reports success, no reconstruction path).  An
        existing file must therefore already be a prior alignment report;
        anything else aborts the alignment before any write.
        """
        if report_path is None:
            return
        path = Path(report_path)
        if not path.is_file():
            return
        try:
            current = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            current = None
        if current is not None and cls._looks_like_align_report(current):
            return
        raise EndlessSkyAlignError(
            "report_path_not_a_report",
            f"refusing to use {path} as the alignment report: the file exists "
            "and its content is not a prior alignment report")

    @staticmethod
    def _looks_like_align_report(text: str) -> bool:
        """True when ``text`` parses as a payload this service would have written."""
        try:
            payload = json.loads(text)
        except ValueError:
            return False
        return (isinstance(payload, dict)
                and "mismatch_records" in payload and "files" in payload)

    def _write_report(self, report_path: Path, report: AlignReport) -> None:
        payload = report.as_dict()
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        if report_path.is_file():
            try:
                if report_path.read_text(encoding="utf-8") == text:
                    return
            except (OSError, UnicodeError):
                pass
        atomic_write(report_path, text)

    @staticmethod
    def _carry_history(report_path: str | Path | None) -> List[Dict[str, Any]]:
        """Prior mismatch records of an earlier report at the same path.

        A re-run must never erase the durable record of displaced
        translations: the previous run's ``mismatch_records`` (plus its own
        history) move forward, deduplicated by file/key/source/translation.
        An unreadable prior report is reported in the payload rather than
        failing the alignment.
        """
        if report_path is None:
            return []
        path = Path(report_path)
        if not path.is_file():
            return []
        try:
            prior = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return [{"note": "prior alignment report unreadable; history not carried"}]
        if not isinstance(prior, dict):
            return []
        merged: List[Dict[str, Any]] = []
        seen: set[Tuple[Any, ...]] = set()
        for record in list(prior.get("mismatch_records") or []) + list(prior.get("mismatch_history") or []):
            if not isinstance(record, dict):
                continue
            identity = (record.get("file_name"), record.get("key"),
                        record.get("source_text"), record.get("translation"))
            if identity in seen:
                continue
            seen.add(identity)
            merged.append(dict(record))
        return merged

    # ------------------------------------------------------------------
    # Small helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _load_manifest_text(manifest_path: Path) -> str:
        if not manifest_path.is_file():
            return ""
        try:
            return manifest_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise EndlessSkyAlignError(
                "manifest_unreadable",
                f"localization manifest cannot be read: {manifest_path}: {exc}") from exc

    @staticmethod
    def _write_if_changed(path: Path, current: Optional[str], text: str) -> bool:
        if current is not None and current == text:
            return False
        atomic_write(path, text)
        return True

    def _enumerate_zh(self, zh_root: Path) -> Dict[str, Path]:
        files: Dict[str, Path] = {}
        try:
            candidates = sorted(zh_root.rglob("*.txt"))
        except OSError:
            return files
        for path in candidates:
            try:
                relative = path.relative_to(zh_root).as_posix()
            except ValueError:
                continue
            if any(part.startswith(".") for part in Path(relative).parts):
                continue
            if path.is_file():
                files[relative] = path
        return files

    @staticmethod
    def _file_counts(diff: VersionDiffReport,
                     results: List[FileAlignResult]) -> Dict[str, int]:
        counts = {status: 0 for status in
                  (FILE_UNCHANGED, FILE_CHANGED, FILE_ADDED, FILE_REMOVED, FILE_FAILED)}
        counts["aligned"] = 0
        counts["conflict"] = 0
        for item in results:
            counts[item.diff_status] += 1
            if item.status == _FILE_ALIGNED:
                counts["aligned"] += 1
            elif item.status == _FILE_CONFLICT:
                counts["conflict"] += 1
        counts["old_total"] = diff.file_counts.get("old_total", 0)
        counts["new_total"] = diff.file_counts.get("new_total", 0)
        return counts

    @staticmethod
    def _entry_counts(results: List[FileAlignResult]) -> Dict[str, int]:
        counts = {outcome: 0 for outcome in _ENTRY_OUTCOMES}
        for item in results:
            for outcome, count in item.counts.items():
                counts[outcome] += count
        return counts


__all__ = [
    "EndlessSkyAlignService",
    "EndlessSkyAlignError",
    "AlignReport",
    "FileAlignResult",
    "SOURCE_STATE_FILENAME",
    "ALIGN_REPORT_FILENAME",
    "load_source_state",
    "write_source_state",
    "ENTRY_CARRIED", "ENTRY_CHANGED", "ENTRY_MOVED", "ENTRY_MISMATCH",
    "ENTRY_EMPTY_NEW", "ENTRY_ZH_MISSING",
]
