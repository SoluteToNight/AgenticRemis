"""External-Agent minimal operation contract for Endless Sky (review §5).

Implements the five capabilities of remis_migration_review.md §5 on top of
the existing M2 pieces — no model, no provider, no new storage:

- **扫描** wraps :class:`~scripts.core.services.endless_sky_scan_service.EndlessSkyScanService`
  (same rules, same sidecar) and returns the completed scope, per-file
  counts and failed files.
- **列告警** reuses :class:`~scripts.core.services.validation_sidecar_service.ValidationSidecarService`
  (payload loading, active-issue filtering, file-id attachment, counts) and
  adds a paginated Agent projection.  Full identifiers are returned without
  truncation; ``blocking`` and ``ruleset_version`` ride on every payload and
  the classification projection keeps structural findings at their real
  grade (§4.2: never downgraded to ordinary human-review items).
- **取上下文** reuses the proofreading read (project/file resolution and
  target revision) and adds a bounded entry view: current entry, source and
  target, the sibling tokens of the same physical block, related glossary
  terms, bounded 翻译依据 excerpts and read-only historical translations.
- **提交修订** reuses the ``/api/agent/proofread/save`` business service
  (:meth:`ProofreadingService.save_proofread_data`) and adds the §4.4 ES
  precheck: verify the current target revision, the frozen source revision
  and the entry binding, merge the candidates into the *in-memory* current
  target document, run exactly the scan's rule group over the merged text
  (precheck = save), reject structural errors before any disk write, let
  quality warnings through into the review queue, and locally rescan the
  saved file afterwards.
- **记录决定** records 当前译文 / 暂缓 / 忽略质量误报 on one persisted issue,
  keeping the reason and observation fingerprint (§4.3); structural errors
  cannot be exempted.
- **对齐** (M5 step ③) exposes the re-binding alignment
  (:class:`~scripts.core.services.endless_sky_align_service.EndlessSkyAlignService`)
  as an Agent entry: the new upstream root is validated with the same
  discover-based root probe the diff uses (exists *and* is shaped like an ES
  data tree), the zh tree is re-bound onto it, the full report JSON is
  written (default location: the project data directory, beside the sidecar
  and the source state) and the affected files are rescanned through the
  existing sidecar chain.  Zero model, zero provider.

Serial-per-file saving is intentional for the first version (§5).
"""
from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.endless_sky_rules import (
    CLASSIFICATION_STRUCTURAL,
    RULESET_VERSION,
    matched_glossary_terms,
)
from scripts.core.game_adapters.workflow_bridge import MANIFEST
from scripts.core.services.endless_sky_agent_errors import (
    EndlessSkyAgentError as _EndlessSkyAgentError,
)
from scripts.core.services.endless_sky_agent_save import EndlessSkyRevisionSaver
from scripts.core.services.endless_sky_project_context import EndlessSkyProjectContextService
from scripts.core.services.endless_sky_knowledge_service import EndlessSkyKnowledgeService
from scripts.core.services.endless_sky_save_operations import EndlessSkySaveOperations
from scripts.core.services.endless_sky_align_service import (
    ALIGN_REPORT_FILENAME,
    EndlessSkyAlignError,
    EndlessSkyAlignService,
)
from scripts.core.services.endless_sky_scan_service import (
    EndlessSkyScanService,
    FileScanOutcome,
)
from scripts.core.services.endless_sky_version_service import FILE_UNCHANGED
from scripts.core.services.proofreading_service import (
    ProofreadingService,
)
from scripts.utils.validation_issue_identity import enrich_issues, issue_is_active
from scripts.utils.validation_logger import ValidationLogger
from scripts.core.services.validation_sidecar_service import ValidationSidecarService

# The error type lives in its own module so the revision-save collaborator
# and this service raise the same type without importing each other.
EndlessSkyAgentError = _EndlessSkyAgentError




class EndlessSkyAgentService:
    """Agent-facing operations over the ES scan/sidecar/proofreading stack.

    Constructor takes only the existing proofreading business service (the
    one behind ``/api/agent/proofread/save``); every capability runs without
    any provider configuration.
    """

    def __init__(self, proofreading_service: "ProofreadingService"):
        self.proofreading = proofreading_service
        self.scanner = EndlessSkyScanService()
        self.aligned = EndlessSkyAlignService(adapter=self.scanner.adapter)
        self.sidecars = ValidationSidecarService()
        self.revisions = EndlessSkyRevisionSaver(self)
        manager = getattr(proofreading_service, "project_manager", None)
        self.project_context = EndlessSkyProjectContextService(getattr(manager, "db_path", ""))
        from scripts.core.services.endless_sky_review_examples import reviewed_examples
        self.knowledge = EndlessSkyKnowledgeService(reviewed_lookup=lambda project, source, role:
                                                   reviewed_examples(self, project, source, role))

    # ------------------------------------------------------------------
    # Project / file resolution (reuses the proofreading read resolution).
    # ------------------------------------------------------------------
    @staticmethod
    def _with_translation_dirs(project: Dict[str, Any]) -> Dict[str, Any]:
        """Attach the registered translation directories to the record.

        ``ProjectManager.get_project`` does not merge the sidecar config, but
        discovery (``_discover_project_files``) reads ``translation_dirs``
        from ``.remis_project.json``; mirror that exactly so the scan service
        sees the same registered tree as file discovery.
        """
        from scripts.app_settings import resolve_path
        from scripts.core.services.project_version_context import read_project_sidecar

        if project.get("translation_dirs"):
            return project
        sidecar = read_project_sidecar(str(project.get("source_path") or ""))
        config = sidecar.get("config", {}) if isinstance(sidecar.get("config"), dict) else {}
        raw = config.get("translation_dirs", [])
        project["translation_dirs"] = (
            [resolve_path(path) for path in raw if isinstance(path, str) and path]
            if isinstance(raw, list) else []
        )
        return project

    async def _project(self, project_id: str) -> Dict[str, Any]:
        project = await self.proofreading.project_manager.get_project(project_id)
        if not project:
            raise EndlessSkyAgentError(
                "es_project_not_found", f"Project {project_id} does not exist.",
                status_code=404)
        return self._with_translation_dirs(project)

    async def _translation_file(self, project_id: str, file_id: str):
        project = await self._project(project_id)
        files = await self.proofreading.project_manager.get_project_files(project_id)
        record = next((item for item in files if item.get("file_id") == file_id), None)
        if not record:
            raise EndlessSkyAgentError(
                "es_file_not_found",
                f"File {file_id} is not registered in project {project_id}.",
                status_code=404)
        if record.get("file_type") != "translation":
            raise EndlessSkyAgentError(
                "es_file_not_translation",
                "Only registered translation files can be scanned or edited.",
                status_code=409)
        return project, record

    @staticmethod
    def _target_root(project: Mapping[str, Any]) -> Path:
        translation_dirs = list(project.get("translation_dirs") or ())
        if not translation_dirs:
            raise EndlessSkyAgentError(
                "es_project_scan_unavailable",
                "Project has no translation directory registered.",
                status_code=409)
        return Path(str(translation_dirs[0]))

    def _sidecar_path(self, project: Mapping[str, Any]) -> Path:
        return Path(str(project.get("source_path") or "")) / ValidationLogger.FILENAME

    @staticmethod
    def _manifest_for(target_root: Path) -> Dict[str, Any]:
        path = target_root / MANIFEST
        if not path.is_file():
            return {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _file_identity(self, target_root: Path, target_path: Path) -> str:
        try:
            return target_path.relative_to(target_root).as_posix()
        except ValueError as exc:
            raise EndlessSkyAgentError(
                "es_file_not_found",
                f"Translation file {target_path} is outside the registered tree.",
                status_code=409) from exc

    @staticmethod
    def _file_hash(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    @staticmethod
    def _normalise_glossary(glossary: Optional[Mapping[str, str]]) -> Dict[str, str]:
        return {str(term): str(rendering)
                for term, rendering in dict(glossary or {}).items()}

    @staticmethod
    def _declared_list(declared_retained: Optional[Sequence[str]]) -> List[str]:
        return sorted({str(item) for item in (declared_retained or ())})

    # ------------------------------------------------------------------
    # ① 扫描
    # ------------------------------------------------------------------
    async def scan(self, project_id: str, file_scope: Optional[Sequence[Any]] = None, *,
                   glossary: Optional[Mapping[str, str]] = None,
                   declared_retained: Optional[Sequence[str]] = None,
                   policy_fingerprint: str = "", _write_locked: bool = False,
                   _reviewing_keys=None) -> Dict[str, Any]:
        """Run the deterministic ES scan and return scope, counts, failures."""
        project = await self._project(project_id)
        project_files = await self.proofreading.project_manager.get_project_files(project_id)
        scope = list(file_scope) if file_scope is not None else None
        settings = self.project_context.resolve(project, glossary=glossary,
                                                declared_retained=declared_retained)
        try:
            with nullcontext() if _write_locked else EndlessSkySaveOperations(project).guard():
                if not _write_locked:
                    EndlessSkySaveOperations(project).require_available("")
                from scripts.core.services.endless_sky_review_requirements import EndlessSkyReviewRequirements
                requirements = EndlessSkyReviewRequirements(self.proofreading.project_manager, project_id)
                suppressed = set(_reviewing_keys or [])

                def source_review(file_name, document, expected):
                    current = requirements.record(file_name, document, expected)
                    return current if not suppressed else {key: value for key, value in current.items() if key not in suppressed}

                report = self.scanner.scan(
                    project,
                    file_scope=scope,
                    project_files=project_files,
                    glossary=settings.glossary,
                    declared_retained=settings.declared_retained,
                    policy_fingerprint=policy_fingerprint,
                    on_source=source_review,
                    term_metadata=settings.term_metadata,
                )
                if not _write_locked:
                    from scripts.core.services.endless_sky_review_coverage import EndlessSkyReviewCoverage
                    await EndlessSkyReviewCoverage(self).refresh_scan_statuses(project_id, report)
        except ValueError as exc:
            raise EndlessSkyAgentError("es_scan_failed", str(exc), status_code=409) from exc
        return {
            "project_id": report.project_id,
            "target_lang": report.target_lang,
            "ruleset_version": report.ruleset_version,
            "sidecar_path": report.sidecar_path,
            "sidecar_updated": report.sidecar_updated,
            "scanned_files": [self._outcome_dict(outcome) for outcome in report.scanned_files],
            "failed_files": [self._outcome_dict(outcome) for outcome in report.failed_files],
            "total_active_issues": report.total_active_issues,
            "counts": report.counts(),
            "project_context": settings.projection(),
        }

    @staticmethod
    def _outcome_dict(outcome: FileScanOutcome) -> Dict[str, Any]:
        return {
            "file_name": outcome.file_name,
            "file_id": outcome.file_id,
            "file_path": outcome.file_path,
            "status": outcome.status,
            "reason": outcome.reason,
            "active_issues": outcome.active_issues,
            "new_issues": outcome.new_issues,
            "reopened_issues": outcome.reopened_issues,
            "resolved_issues": outcome.resolved_issues,
            "preserved_decisions": outcome.preserved_decisions,
            "unpaired_target_entries": outcome.unpaired_target_entries,
            "error_code_counts": dict(outcome.error_code_counts),
        }

    # ------------------------------------------------------------------
    # ② 列告警 (paginated Agent projection over the sidecar service)
    # ------------------------------------------------------------------
    async def list_issues(
        self,
        project_id: str,
        *,
        file_id: str = "",
        file_name: str = "",
        error_code: str = "",
        status: str = "",
        severity: str = "",
        classification: str = "",
        blocking: Optional[bool] = None,
        review_queue: Optional[bool] = None,
        offset: int = 0,
        limit: int = 100,
    ) -> Dict[str, Any]:
        project = await self._project(project_id)
        project_files = await self.proofreading.project_manager.get_project_files(project_id)
        from scripts.core.services.endless_sky_issue_decisions import load_issue_records
        records = load_issue_records(self, project)
        records = self.sidecars.attach_project_file_ids(records, project_files)
        issues = enrich_issues(records)

        requested_statuses = {item.strip().lower() for item in status.split(",") if item.strip()}
        if requested_statuses:
            issues = [issue for issue in issues if str(issue.get("status") or "") in requested_statuses]
        else:
            issues = [issue for issue in issues if issue_is_active(issue)]
        if file_id:
            issues = [issue for issue in issues if str(issue.get("file_id") or "") == file_id]
        if file_name:
            issues = [issue for issue in issues
                      if str(issue.get("file_name") or "").replace("\\", "/").casefold()
                      == file_name.replace("\\", "/").casefold()]
        if error_code:
            codes = {item.strip() for item in error_code.split(",") if item.strip()}
            issues = [issue for issue in issues
                      if str(issue.get("error_code") or issue.get("error_type") or "") in codes]
        if severity:
            issues = [issue for issue in issues
                      if str(issue.get("severity") or "").lower() == severity.lower()]
        if classification:
            issues = [issue for issue in issues
                      if str(issue.get("classification") or "") == classification]
        if blocking is not None:
            issues = [issue for issue in issues if bool(issue.get("blocking")) is blocking]
        if review_queue is not None:
            issues = [issue for issue in issues if bool(issue.get("review_queue")) is review_queue]

        issues.sort(key=lambda issue: (
            str(issue.get("file_name") or "").replace("\\", "/").casefold(),
            int(issue.get("line_number") or 0),
            str(issue.get("key") or ""),
            str(issue.get("error_code") or ""),
            str(issue.get("issue_id") or ""),
        ))
        total = len(issues)
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), 500))
        page = issues[offset:offset + limit]
        return {
            "project_id": project_id,
            "ruleset_version": RULESET_VERSION,
            "total": total,
            "offset": offset,
            "limit": limit,
            "issue_type_counts": self.sidecars.issue_counts(issues),
            "blocking_count": sum(1 for issue in issues if issue.get("blocking")),
            # Full identifiers, no truncation (review §5); every payload keeps
            # blocking / ruleset_version and its true classification (§4.2).
            "issues": [dict(issue) for issue in page],
        }

    # ------------------------------------------------------------------
    # ③ 取上下文 (bounded entry view over the proofreading read)
    # ------------------------------------------------------------------
    async def entry_context(self, project_id: str, file_id: str, key: str, *,
                            glossary: Optional[Mapping[str, str]] = None,
                            reference_root: str = "",
                            declared_retained: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        project, file_record = await self._translation_file(project_id, file_id)
        target_root = self._target_root(project)
        target_path = Path(str(file_record.get("file_path") or ""))
        if not target_path.is_file():
            raise EndlessSkyAgentError(
                "es_file_not_found",
                f"Translation file no longer exists on disk: {target_path}",
                status_code=404)
        file_name = self._file_identity(target_root, target_path)
        target_text = target_path.read_text(encoding="utf-8")

        manifest = self._manifest_for(target_root)
        source_path = self.scanner._resolve_source_path(
            Path(str(project.get("source_path") or "")), manifest, file_name)
        if source_path is None:
            raise EndlessSkyAgentError(
                "es_source_not_bound",
                f"No English source file is bound to {file_name}; the entry context "
                "cannot be produced without it.",
                status_code=409)
        source_text = source_path.read_text(encoding="utf-8")
        source_revision = self._file_hash(source_path)
        manifest_record = (manifest.get("files") or {}).get(file_name) or {}
        recorded_source_hash = str(manifest_record.get("source_hash") or "")

        adapter = self._adapter()
        target_doc = adapter.parse_text(target_text, target_path, {"relative_path": file_name})
        source_doc = adapter.parse_text(source_text, source_path, {"relative_path": file_name})
        entry = next((item for item in target_doc.entries if item.key == key), None)
        if entry is None:
            raise EndlessSkyAgentError(
                "es_entry_not_found",
                f"Key {key!r} does not bind to any entry in {file_name}.",
                status_code=404)
        source_entry = next((item for item in source_doc.entries if item.key == key), None)

        settings = self.project_context.resolve(project, glossary=glossary, reference_root=reference_root,
                                                declared_retained=declared_retained)
        glossary_map = settings.glossary
        source_value = source_entry.value if source_entry is not None else ""
        related_terms = [
            {"term": term, "rendering": glossary_map[term], "appears_in_source": True}
            for term in matched_glossary_terms(source_value, glossary_map)
        ]
        lines = target_text.splitlines()
        raw_line = lines[entry.line_number - 1] if 0 < entry.line_number <= len(lines) else ""
        knowledge = self.knowledge.for_entry(project, file_name, source_value,
                                             entry.metadata.get("field_role") or "", related_terms,
                                             settings.reference_root)

        return {
            "project_id": project_id,
            "file_id": file_id,
            "file_name": file_name,
            "key": entry.key,
            "line_number": entry.line_number,
            "field_role": entry.metadata.get("field_role"),
            "source": source_value,
            "target": entry.value,
            "raw_line": raw_line,
            "source_bound": source_entry is not None,
            "block_context": [dict(item) for item in (entry.metadata.get("block_context") or ())],
            "related_terms": related_terms,
            **knowledge,
            "project_context": settings.projection(),
            "config_revision": settings.revision,
            "document_revision": self._file_hash(target_path),
            "source_revision": source_revision,
            "manifest_source_hash": recorded_source_hash,
            "source_matches_manifest": (not recorded_source_hash
                                        or recorded_source_hash == source_revision),
            "target_lang": str(manifest_record.get("language") or "zh-CN"),
            "ruleset_version": RULESET_VERSION,
        }

    def _adapter(self) -> EndlessSkyAdapter:
        return self.scanner.adapter

    # ------------------------------------------------------------------
    # ④ 提交修订 (proofreading save + §4.4 ES precheck, precheck = save)
    # ------------------------------------------------------------------
    async def save_revision(self, project_id: str, file_id: str,
                            entries: Sequence[Mapping[str, Any]], base_revision: str, *,
                            structure_patches: Optional[Sequence[Mapping[str, Any]]] = None,
                            glossary: Optional[Mapping[str, str]] = None,
                            declared_retained: Optional[Sequence[str]] = None,
                            policy_fingerprint: str = "", config_revision: str = "",
                            source_revision: str = "", idempotency_key: str = "") -> Dict[str, Any]:
        """Submit one file's candidate revisions (§4.4 precheck = save).

        The chain itself lives in :mod:`endless_sky_agent_save`; this method
        only forwards to it so the Agent surface keeps one entry point.
        """
        return await self.revisions.save_revision(
            project_id, file_id, entries, base_revision,
            structure_patches=structure_patches, glossary=glossary,
            declared_retained=declared_retained,
            policy_fingerprint=policy_fingerprint, config_revision=config_revision,
            source_revision=source_revision, idempotency_key=idempotency_key)

    @staticmethod
    def _classification(finding: Any) -> str:
        params = getattr(finding, "details_params", None) or {}
        return str(params.get("classification") or CLASSIFICATION_STRUCTURAL)

    def _reject_structural(self, findings: Sequence[Any]) -> None:
        structural = [finding for finding in findings
                      if self._classification(finding) == CLASSIFICATION_STRUCTURAL
                      or getattr(finding, "blocking", False)]
        if structural:
            raise EndlessSkyAgentError(
                "es_structural_rejected",
                "Candidate rejected before saving: the merged document still has "
                "structural ES errors (fix every listed entry, then resubmit).",
                status_code=422,
                extra={"findings": [self._finding_dict(finding) for finding in structural]})

    @staticmethod
    def _finding_dict(finding: Any) -> Dict[str, Any]:
        params = dict(getattr(finding, "details_params", None) or {})
        return {
            "key": getattr(finding, "key", None) or "",
            "error_code": getattr(finding, "error_code", None)
            or getattr(finding, "code", None) or "",
            "severity": str(getattr(finding, "severity", "")
                            or getattr(getattr(finding, "level", None), "value", "")),
            "blocking": bool(getattr(finding, "blocking", False)),
            "message": str(getattr(finding, "message", "")),
            "details": getattr(finding, "details", None),
            "line_number": getattr(finding, "line_number", None),
            "details_params": params,
            "ruleset_version": params.get("ruleset_version") or RULESET_VERSION,
        }

    # ------------------------------------------------------------------
    # ⑤ 记录决定 (review §4.3 statuses + structured assessment)
    # ------------------------------------------------------------------
    async def record_decision(self, project_id: str, issue_id: str, decision: str,
                              reason: str, observation_fingerprint: Optional[str] = None
                              ) -> Dict[str, Any]:
        project = await self._project(project_id)
        files = await self.proofreading.project_manager.get_project_files(project_id)
        with EndlessSkySaveOperations(project).guard():
            EndlessSkySaveOperations(project).require_available("")
            from scripts.core.services.endless_sky_issue_decisions import record_issue_decision
            return record_issue_decision(self, project, files, issue_id, decision, reason, observation_fingerprint)

    # ------------------------------------------------------------------
    # ⑥ 对齐 (M5 step ③: re-bind the zh tree onto a new upstream source tree)
    # ------------------------------------------------------------------
    async def align_project(self, project_id: str, source_root: str | Path, *,
                            report_path: str | Path | None = None,
                            glossary: Optional[Mapping[str, str]] = None,
                            declared_retained: Optional[Sequence[str]] = None,
                            policy_fingerprint: str = "") -> Dict[str, Any]:
        project = await self._project(project_id)
        operations = EndlessSkySaveOperations(project)
        with operations.guard():
            operations.require_available("")
            return await self._align_project_unlocked(project_id, source_root, report_path=report_path,
                                                       glossary=glossary, declared_retained=declared_retained,
                                                       policy_fingerprint=policy_fingerprint)

    async def _align_project_unlocked(self, project_id: str, source_root: str | Path, *,
                            report_path: str | Path | None = None,
                            glossary: Optional[Mapping[str, str]] = None,
                            declared_retained: Optional[Sequence[str]] = None,
                            policy_fingerprint: str = "") -> Dict[str, Any]:
        """Align the project's zh tree with the new upstream tree (provider-free).

        Boundary probing reuses the discover root probe: ``source_root`` must
        exist *and* be shaped like an ES data tree (at least one ES resource
        discovered after the ``data/`` selection), so a mis-pointed directory
        cannot quietly empty the registered snapshot in the diff.  The full
        report JSON — including the complete old translation of every
        mismatched entry — is written to ``report_path``, defaulting to
        ``<project data directory>/.remis_es_align_report.json``.  After the
        alignment every affected file (changed / added / removed, aligned) is
        rescanned through the existing sidecar chain, so ``es.source_changed``
        and suspected-missing items appear in the persisted alert set.
        """
        project = await self._project(project_id)
        tree_root = Path(str(project.get("source_path") or ""))
        settings = self.project_context.resolve(project, glossary=glossary,
                                                declared_retained=declared_retained)

        # 边界探测（复用 discover 的根结构探测）：新根必须存在且形似 ES 数据树。
        new_root = Path(source_root)
        discovery = self.scanner.adapter.discover(new_root, {})
        if not new_root.is_dir() or any(
                diagnostic.code == "data_root_missing"
                for diagnostic in discovery.diagnostics):
            raise EndlessSkyAgentError(
                "es_align_source_root_missing",
                f"New source tree root does not exist or is not a directory: {new_root}",
                status_code=404)
        if not discovery.resources:
            raise EndlessSkyAgentError(
                "es_align_source_not_es_tree",
                f"Path is not shaped like an Endless Sky data tree: no ES resource "
                f"discovered under {new_root}.",
                status_code=422)

        resolved_report = Path(report_path) if report_path else (
            tree_root / ALIGN_REPORT_FILENAME)
        try:
            report = self.aligned.align_tree(project, new_root,
                                             report_path=resolved_report)
        except EndlessSkyAlignError as exc:
            # Alignment never starts on an unsafe precondition (no writes).
            raise EndlessSkyAgentError(exc.code, str(exc), status_code=409) from exc
        except ValueError as exc:
            raise EndlessSkyAgentError(
                "es_align_failed", str(exc), status_code=409) from exc

        # 对齐成功后复扫受影响文件（挂回现有 sidecar 链路）：changed / added /
        # removed 中对齐成功的文件；failed / conflict 文件的 zh 字节未变，
        # 不进复扫范围。整文件删除的 zh 对应文件会以「无绑定源文件」如实失败。
        affected = [item.file_name for item in report.files
                    if item.diff_status != FILE_UNCHANGED and item.status == "aligned"]
        project_files = await self.proofreading.project_manager.get_project_files(project_id)
        try:
            rescan_report = self.scanner.scan(
                project,
                file_scope=affected,
                project_files=project_files,
                glossary=settings.glossary,
                declared_retained=settings.declared_retained,
                policy_fingerprint=policy_fingerprint,
                term_metadata=settings.term_metadata,
            )
        except ValueError as exc:
            raise EndlessSkyAgentError(
                "es_rescan_failed",
                f"Alignment succeeded but the local rescan of the affected files "
                f"failed: {exc}",
                status_code=500) from exc

        payload = report.as_dict()
        from scripts.core.services.endless_sky_review_coverage import EndlessSkyReviewCoverage
        await EndlessSkyReviewCoverage(self).refresh_scan_statuses(project_id, rescan_report)
        payload["report_path"] = str(resolved_report)
        payload["rescan"] = {
            "scanned_files": [self._outcome_dict(outcome)
                              for outcome in rescan_report.scanned_files],
            "failed_files": [self._outcome_dict(outcome)
                             for outcome in rescan_report.failed_files],
            "total_active_issues": rescan_report.total_active_issues,
            "sidecar_updated": rescan_report.sidecar_updated,
            "counts": rescan_report.counts(),
        }
        return payload
