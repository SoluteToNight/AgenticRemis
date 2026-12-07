"""Endless Sky full-project import pipeline (M3 step ①, review §3.1/§3.3/§6-M3).

Registers an existing Endless Sky localization pair into a real Remis project
and imports the existing Chinese translations — everything through existing
Remis services and the endless_sky adapter; no adapter behavior is modified
and ``es_translation/`` is never written.

Pipeline (one call, :meth:`EndlessSkyImportService.import_existing`):

1. 成对登记: copy the English source tree (``es_translation/data``) and the
   existing Chinese tree (``es_translation/zh_cn``) into an isolated Remis
   workspace (``<workspace>/<project>/data`` + ``zh_cn``), create the real
   project (``ProjectManager.create_project``, reference mode) and register the
   Chinese tree as a translation directory (``add_translation_path``).
   Discovery registers the English tree as ``file_type="source"`` files, which
   is the existing read-only guarantee: ``proofreading.save_proofread_data``
   refuses to edit any discovered source resource.
2. 导入已有中文: bind by tree-relative path + key binding table through
   ``archive_bridge.scan_source`` (the same snapshot the archive upload uses)
   and the adapter parse of each Chinese file. Empty strings are legal values
   (empty word slots) and are bound like any other value; entries that cannot
   bind produce explicit diagnostics instead of a silent skip.
3. 来源 manifest: reuse the existing manifest mechanism
   (``workflow_bridge._manifest_text`` → ``.remis-localization-manifest.json``)
   so ``proofreading.output_record``, the ES scan service and the agent save
   path read explicit provenance instead of inferring it. The manifest record
   carries the frozen English input hash per file.
4. translation archive 初始化 (§3.3 首次登记已有译文):
   ``TranslationArchiveService.upload_project_translations`` snapshots the
   source tree and archives every bound Chinese value (including empty ones).
5. 验收核对: Chinese ``.txt`` files byte-identical before/after import, per
   file input hashes recorded, archive rows verified (total and empty values),
   and the import report persisted to the project tree.

There is no model client, no scan/alert wiring and no real es_translation run
here — step ② executes this pipeline against the real trees.

The pipeline is split into one method per numbered step above so every stage
stays readable and testable on its own; :meth:`import_existing` only sequences
them and assembles the report.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.workflow_bridge import MANIFEST, _manifest_text, atomic_write

GAME_ID = "endless_sky"
DEFAULT_PROJECT_NAME = "endless-sky-zh"
SOURCE_TREE_FOLDER = "data"
TRANSLATION_TREE_FOLDER = "zh_cn"
IMPORT_REPORT_FILENAME = ".remis_import_report.json"

EMPTY_VALUE_SENTINEL = ""


class EndlessSkyImportError(RuntimeError):
    """Raised when the import pipeline cannot complete a required step."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def sha256_file(path: Path) -> str:
    """Input hash of one file (raw bytes; equals the manifest source_hash form
    because ``EndlessSkyAdapter.parse`` re-encodes the exact file content)."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def hash_translation_tree(root: Path) -> Dict[str, str]:
    """Per-file input hashes of every resource ``.txt`` under ``root``.

    Dot folders are excluded, matching the adapter's discovery scope; keys are
    tree-relative posix paths (the binding identity).
    """
    root = Path(root)
    hashes: Dict[str, str] = {}
    for path in sorted(root.rglob("*.txt")):
        relative = path.relative_to(root).as_posix()
        if any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        if path.is_file():
            hashes[relative] = sha256_file(path)
    return hashes


@dataclass(frozen=True)
class _TreeLayout:
    """Validated input trees plus the isolated workspace paths they map to."""

    english_data_dir: Path
    chinese_tree_dir: Path
    tree_root: Path
    data_root: Path
    zh_root: Path


@dataclass(frozen=True)
class _Registration:
    """Result of step ①: the real project, its files and the frozen input hashes."""

    project_id: str
    english_hashes: Dict[str, str]
    chinese_hashes: Dict[str, str]
    source_files: List[Dict[str, Any]]
    translation_files: List[Dict[str, Any]]


@dataclass(frozen=True)
class _SourceBindings:
    """Binding identity table taken from the archive source snapshot."""

    source_paths: Set[str]
    candidates: Set[tuple[str, str]]
    parsed_file_count: int


@dataclass
class _BindingResult:
    """Result of step ②③: bound counts, legal empty values and diagnostics."""

    diagnostics: List[Dict[str, str]] = field(default_factory=list)
    manifest_files: Dict[str, Any] = field(default_factory=dict)
    manifest_payload: Optional[Dict[str, Any]] = None
    bound_entry_count: int = 0
    empty_translations: List[Dict[str, str]] = field(default_factory=list)
    parsed_translation_files: int = 0


class EndlessSkyImportService:
    """Registers an existing ES data/zh_cn pair and imports its translations."""

    def __init__(self, project_manager, archive_service=None,
                 adapter: Optional[EndlessSkyAdapter] = None):
        self.project_manager = project_manager
        self.adapter = adapter or EndlessSkyAdapter()
        self._archive_service = archive_service

    # ------------------------------------------------------------------
    def _archive(self):
        if self._archive_service is not None:
            return self._archive_service
        service = getattr(self.project_manager, "archive_service", None)
        if service is not None:
            return service
        from scripts.core.services.translation_archive_service import TranslationArchiveService
        self._archive_service = TranslationArchiveService()
        return self._archive_service

    @staticmethod
    def _source_file_for(tree_root: Path, relative: str) -> Optional[Path]:
        """English source file mirrored at the Chinese tree-relative path."""
        tree_root = Path(tree_root)
        for candidate in (tree_root / SOURCE_TREE_FOLDER / relative,
                          tree_root / relative):
            if candidate.is_file():
                return candidate
        return None

    # ------------------------------------------------------------------
    async def import_existing(self, *, english_data_dir: str | Path,
                              chinese_tree_dir: str | Path,
                              workspace_root: str | Path,
                              project_name: str = DEFAULT_PROJECT_NAME,
                              source_language: str = "en") -> Dict[str, Any]:
        """Run the five-step import pipeline and persist its acceptance report."""
        layout = self._resolve_layout(
            english_data_dir, chinese_tree_dir, workspace_root, project_name)
        registration = await self._register_pair(layout, project_name, source_language)
        bindings = self._source_bindings(layout.tree_root, source_language)
        bound = self._bind_translations(layout, bindings)
        manifest = self._finalize_manifest(layout, registration, bound)
        upload, archived = self._initialize_archive(
            layout, registration, bound, project_name, source_language)
        self._verify_chinese_tree(layout, registration)
        report = self._build_report(
            layout, registration, bindings, bound, manifest, upload, archived,
            project_name, source_language)
        atomic_write(layout.tree_root / IMPORT_REPORT_FILENAME,
                     json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        return report

    # ------------------------------------------------------------------
    @staticmethod
    def _resolve_layout(english_data_dir: str | Path, chinese_tree_dir: str | Path,
                        workspace_root: str | Path, project_name: str) -> _TreeLayout:
        """Validate the input trees and derive the isolated workspace layout."""
        english_data_dir = Path(english_data_dir)
        chinese_tree_dir = Path(chinese_tree_dir)
        workspace_root = Path(workspace_root)
        if not english_data_dir.is_dir():
            raise EndlessSkyImportError(
                "english_tree_missing", f"English data tree not found: {english_data_dir}")
        if not chinese_tree_dir.is_dir():
            raise EndlessSkyImportError(
                "chinese_tree_missing", f"Chinese tree not found: {chinese_tree_dir}")
        tree_root = workspace_root / project_name
        if tree_root.exists():
            raise EndlessSkyImportError(
                "workspace_exists",
                f"Isolated workspace already exists: {tree_root}")
        return _TreeLayout(
            english_data_dir=english_data_dir,
            chinese_tree_dir=chinese_tree_dir,
            tree_root=tree_root,
            data_root=tree_root / SOURCE_TREE_FOLDER,
            zh_root=tree_root / TRANSLATION_TREE_FOLDER,
        )

    async def _register_pair(self, layout: _TreeLayout, project_name: str,
                             source_language: str) -> _Registration:
        """① 成对登记：隔离复制 + 真实项目 + 中文目录登记。"""
        shutil.copytree(layout.english_data_dir, layout.data_root)
        shutil.copytree(layout.chinese_tree_dir, layout.zh_root)
        english_hashes = hash_translation_tree(layout.data_root)
        chinese_hashes = hash_translation_tree(layout.zh_root)
        project = await self.project_manager.create_project(
            name=project_name,
            folder_path=str(layout.tree_root),
            game_id=GAME_ID,
            source_language=source_language,
            import_mode="reference",
        )
        project_id = str(project["project_id"])
        await self.project_manager.add_translation_path(project_id, str(layout.zh_root))
        disk = await self.project_manager.refresh_project_files(project_id)
        files = list(disk.get("files", []))
        source_files = [item for item in files if item.get("file_type") == "source"]
        translation_files = [item for item in files if item.get("file_type") == "translation"]
        if not source_files:
            raise EndlessSkyImportError(
                "registration_failed", "No English source files were registered for the project")
        if not translation_files:
            raise EndlessSkyImportError(
                "registration_failed", "No Chinese translation files were registered for the project")
        return _Registration(
            project_id=project_id,
            english_hashes=english_hashes,
            chinese_hashes=chinese_hashes,
            source_files=source_files,
            translation_files=translation_files,
        )

    @staticmethod
    def _source_bindings(tree_root: Path, source_language: str) -> _SourceBindings:
        """② 绑定表：与 archive 上传完全同一份源快照（archive_bridge.scan_source）。"""
        from scripts.core.game_adapters.archive_bridge import scan_source
        scan = scan_source(str(tree_root), source_language, GAME_ID)
        if scan.issues:
            raise EndlessSkyImportError(
                "source_scan_failed",
                "English source scan failed: " + "; ".join(
                    f"{issue.code}: {issue.message}" for issue in scan.issues))
        source_paths: Set[str] = set()
        candidates: Set[tuple[str, str]] = set()
        for item in scan.files:
            source_paths.add(item["file_path"])
            for info in item["key_map"]:
                candidates.add((item["file_path"], info["key_part"]))
        return _SourceBindings(
            source_paths=source_paths,
            candidates=candidates,
            parsed_file_count=len(scan.files),
        )

    def _bind_translations(self, layout: _TreeLayout,
                           bindings: _SourceBindings) -> _BindingResult:
        """③ 中文树枚举 + 绑定 + 诊断（不静默跳过任何无法绑定的条目）。"""
        zh_root = layout.zh_root
        discovery = self.adapter.discover(zh_root, {})
        discovered = {resource.path.relative_to(zh_root).as_posix(): resource.path
                      for resource in discovery.resources}
        zh_relatives = self._chinese_relatives(zh_root)
        result = _BindingResult()
        # archive_bridge.scan_translations would skip unrecognized files without
        # a word; surface them as explicit diagnostics instead.
        for relative in sorted(zh_relatives - set(discovered)):
            result.diagnostics.append({
                "code": "es_import_unrecognized_file", "severity": "warning",
                "file": relative, "key": "",
                "reason": "not_endless_sky_resource",
                "message": "Chinese tree file was not recognized as an Endless Sky resource; "
                           "it cannot bind to any source entry and must be reviewed",
            })
        for relative in sorted(discovered):
            self._bind_one_file(layout, bindings, result, relative, discovered[relative])
        return result

    @staticmethod
    def _chinese_relatives(zh_root: Path) -> Set[str]:
        """Every non-dot resource ``.txt`` path in the Chinese tree."""
        relatives: Set[str] = set()
        for path in sorted(zh_root.rglob("*.txt")):
            relative = path.relative_to(zh_root).as_posix()
            if any(part.startswith(".") for part in Path(relative).parts) or not path.is_file():
                continue
            relatives.add(relative)
        return relatives

    def _bind_one_file(self, layout: _TreeLayout, bindings: _SourceBindings,
                       result: _BindingResult, relative: str, zh_path: Path) -> None:
        """Bind one parsed Chinese file and record its manifest provenance."""
        try:
            zh_document = self.adapter.parse(zh_path, {"relative_path": relative})
        except (OSError, UnicodeError, ValueError) as exc:
            raise EndlessSkyImportError(
                "chinese_parse_failed",
                f"Chinese translation file {relative} cannot be parsed: {exc}") from exc
        result.parsed_translation_files += 1
        has_source = relative in bindings.source_paths
        for entry in zh_document.entries:
            if (relative, entry.key) in bindings.candidates:
                result.bound_entry_count += 1
                if entry.value == EMPTY_VALUE_SENTINEL:
                    # 合法空译文（空词槽）：照常绑定，绝不静默丢弃。
                    result.empty_translations.append({"file": relative, "key": entry.key})
                continue
            result.diagnostics.append({
                "code": "es_import_unbound_entry", "severity": "warning",
                "file": relative, "key": entry.key,
                "reason": "source_file_missing" if not has_source else "source_entry_missing",
                "message": "Existing Chinese entry cannot be bound to the English source "
                           "snapshot; it was not imported and needs explicit re-binding",
            })
        if not has_source:
            return
        source_file = self._source_file_for(layout.tree_root, relative)
        if source_file is None:
            result.diagnostics.append({
                "code": "es_import_source_missing", "severity": "warning",
                "file": relative, "key": "",
                "reason": "source_file_missing",
                "message": "No English source file exists for this Chinese translation file",
            })
            return
        result.manifest_files.update(self._manifest_records(
            layout, relative, zh_path, source_file, result))

    def _manifest_records(self, layout: _TreeLayout, relative: str, zh_path: Path,
                          source_file: Path, result: _BindingResult) -> Dict[str, Any]:
        """Register one file's manifest provenance; returns its ``files`` records."""
        try:
            source_document = self.adapter.parse(source_file, {
                "relative_path": relative, "project_root": str(layout.tree_root)})
            with zh_path.open("r", encoding="utf-8", newline="") as handle:
                zh_text = handle.read()
        except (OSError, UnicodeError, ValueError) as exc:
            raise EndlessSkyImportError(
                "source_parse_failed",
                f"English source file {relative} cannot be parsed: {exc}") from exc
        single = json.loads(_manifest_text(
            layout.zh_root, source_document, GAME_ID, {relative: zh_text}, {"code": "zh-CN"}))
        if result.manifest_payload is None:
            result.manifest_payload = {key: value for key, value in single.items()
                                       if key != "files"}
        return single.get("files", {})

    def _finalize_manifest(self, layout: _TreeLayout, registration: _Registration,
                           bound: _BindingResult) -> Dict[str, Any]:
        """④ 来源 manifest：复用 workflow_bridge 的既有 manifest 结构。"""
        manifest_files = bound.manifest_files
        manifest_payload: Dict[str, Any] = dict(bound.manifest_payload or {
            "schema_version": 1, "game_id": GAME_ID, "source_mod_id": None})
        manifest_payload["files"] = manifest_files
        manifest_path = layout.zh_root / MANIFEST
        atomic_write(manifest_path,
                     json.dumps(manifest_payload, ensure_ascii=False, indent=2) + "\n")
        hashes_ok = all(
            record.get("source_hash") == registration.english_hashes.get(
                str(record.get("source_path", "")).removeprefix(f"{SOURCE_TREE_FOLDER}/"))
            for record in manifest_files.values())
        if not hashes_ok:
            raise EndlessSkyImportError(
                "manifest_hash_mismatch",
                "Manifest source hashes do not match the recorded English input hashes")
        return {
            "path": str(manifest_path),
            "file_count": len(manifest_files),
            "entry_count": sum(len(record.get("entries", [])) for record in manifest_files.values()),
            "source_hash_matches_input": hashes_ok,
        }

    def _initialize_archive(self, layout: _TreeLayout, registration: _Registration,
                            bound: _BindingResult, project_name: str,
                            source_language: str) -> tuple[Dict[str, Any], Dict[str, Any]]:
        """⑤ translation archive 初始化（§3.3 首次登记已有译文）并核对行数。"""
        archive_service = self._archive()
        upload = archive_service.upload_project_translations(
            registration.project_id, project_name, str(layout.tree_root),
            source_language, game_id=GAME_ID)
        if upload.get("status") != "success":
            raise EndlessSkyImportError(
                "archive_initialization_failed",
                "Translation archive initialization failed: "
                + json.dumps(upload, ensure_ascii=False))
        if upload.get("match_count") != bound.bound_entry_count:
            raise EndlessSkyImportError(
                "binding_mismatch",
                f"Archive imported {upload.get('match_count')} translations but the binding "
                f"table counted {bound.bound_entry_count}; refusing to report a partial import")
        from scripts.core.services.endless_sky_archive_binding import EndlessSkyArchiveBinding
        project = {"project_id": registration.project_id, "name": project_name, "source_path": str(layout.tree_root)}
        binding = EndlessSkyArchiveBinding(archive_service.archive_manager, project, layout.tree_root / ".remis_es_operations")
        _, reference = binding.snapshot()
        canonical = binding.ensure({"snapshot_ref": reference})
        upload = {**upload, "import_version_id": upload["version_id"], "version_id": canonical,
                  "source_snapshot_ref": reference}
        archived = self._verify_archive(archive_service, upload.get("version_id"),
                                        bound.empty_translations)
        import_archived = self._verify_archive(archive_service, upload.get("import_version_id"), [])
        expected_rows = import_archived["archived_row_count"]
        if expected_rows is None:
            expected_rows = upload.get("match_count")
        if archived["archived_row_count"] != expected_rows or archived["archived_row_count"] < (upload.get("match_count") or 0):
            raise EndlessSkyImportError(
                "archive_row_mismatch",
                f"Archive holds {archived['archived_row_count']} rows for version "
                f"{upload.get('version_id')} but expected {expected_rows} (matched {upload.get('match_count')})")
        return upload, archived

    @staticmethod
    def _verify_chinese_tree(layout: _TreeLayout, registration: _Registration) -> None:
        """⑥ 验收核对第一步：中文文件逐文件哈希不变。"""
        chinese_after = hash_translation_tree(layout.zh_root)
        if chinese_after != registration.chinese_hashes:
            raise EndlessSkyImportError(
                "chinese_tree_modified",
                "The import modified the existing Chinese tree; review §6-M3 requires "
                "byte-identical files after import")

    def _build_report(self, layout: _TreeLayout, registration: _Registration,
                      bindings: _SourceBindings, bound: _BindingResult,
                      manifest: Dict[str, Any], upload: Dict[str, Any],
                      archived: Dict[str, Any], project_name: str,
                      source_language: str) -> Dict[str, Any]:
        """⑥ 验收核对第二步：验收报告（含每文件输入哈希与诊断全集）。"""
        zh_relatives = self._chinese_relatives(layout.zh_root)
        return {
            "status": "success",
            "pipeline": "endless_sky_import_service.M3-step1",
            "project_name": project_name,
            "project_id": registration.project_id,
            "game_id": GAME_ID,
            "source_language": source_language,
            "tree_root": str(layout.tree_root),
            "english_tree": {
                "copied_from": str(layout.english_data_dir), "root": str(layout.data_root),
                "file_count": len(registration.english_hashes),
                "input_sha256": registration.english_hashes,
                "parsed_files": bindings.parsed_file_count,
            },
            "chinese_tree": {
                "copied_from": str(layout.chinese_tree_dir), "root": str(layout.zh_root),
                "file_count": len(registration.chinese_hashes),
                "input_sha256": registration.chinese_hashes,
                "parsed_files": bound.parsed_translation_files,
                "unchanged_after_import": True,
            },
            "registration": {
                "import_mode": "reference",
                "translation_dirs": [str(layout.zh_root)],
                "source_file_count": len(registration.source_files),
                "translation_file_count": len(registration.translation_files),
                "source_files_read_only": True,
                "read_only_guarantee": "source files are registered with file_type=source; "
                                       "proofreading.save_proofread_data refuses source resources",
            },
            "manifest": manifest,
            "import": {
                "bound_entry_count": bound.bound_entry_count,
                "empty_translation_count": len(bound.empty_translations),
                "empty_translations": bound.empty_translations,
                "diagnostic_count": len(bound.diagnostics),
                "diagnostics": bound.diagnostics,
                "translation_files_without_source": sorted(zh_relatives - bindings.source_paths),
                "source_files_without_translation": sorted(bindings.source_paths - zh_relatives),
            },
            "archive": {
                "status": upload.get("status"),
                "match_count": upload.get("match_count"),
                "version_id": upload.get("version_id"),
                "archived_row_count": archived["archived_row_count"],
                "empty_translations_persisted": archived["empty_persisted"],
            },
        }

    # ------------------------------------------------------------------
    def _verify_archive(self, archive_service, version_id,
                        empty_translations: List[Dict[str, str]]) -> Dict[str, Any]:
        """Confirm archive rows for the imported version, empty values included."""
        manager = getattr(archive_service, "archive_manager", None)
        connection = getattr(manager, "connection", None)
        result = {"archived_row_count": None, "empty_persisted": None}
        if connection is None or not version_id:
            return result
        cursor = connection.cursor()
        cursor.execute(
            "SELECT COUNT(*) FROM translated_entries t "
            "JOIN source_entries s ON t.source_entry_id = s.source_entry_id "
            "WHERE s.version_id = ? AND t.language_code = 'zh-CN'",
            (version_id,))
        result["archived_row_count"] = cursor.fetchone()[0]
        persisted = True
        for item in empty_translations:
            cursor.execute(
                "SELECT t.translated_text FROM translated_entries t "
                "JOIN source_entries s ON t.source_entry_id = s.source_entry_id "
                "WHERE s.version_id = ? AND s.file_path = ? AND s.entry_key = ? "
                "AND t.language_code = 'zh-CN'",
                (version_id, item["file"], item["key"]))
            row = cursor.fetchone()
            if row is None or row[0] != EMPTY_VALUE_SENTINEL:
                persisted = False
                break
        result["empty_persisted"] = persisted
        return result


__all__ = [
    "EndlessSkyImportService", "EndlessSkyImportError", "GAME_ID",
    "DEFAULT_PROJECT_NAME", "IMPORT_REPORT_FILENAME", "SOURCE_TREE_FOLDER",
    "TRANSLATION_TREE_FOLDER", "sha256_file", "hash_translation_tree",
]
