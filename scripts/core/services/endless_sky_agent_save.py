"""Endless Sky revision-save use case (Agent §5 提交修订, review §4.4).

Owns the precheck-equals-save chain for one translation file:

1. resolve the proofreading target, verify the current target revision
   (``base_revision``) and the frozen English source hash;
2. reject duplicate candidate keys and any candidate that does not bind to an
   entry of the target *and* of the frozen source document;
3. merge the candidates into the *in-memory* current target document, render
   it through the adapter and re-parse the result;
4. run exactly the scan's rule group over the merged text and reject
   structural findings before any disk write (quality findings become review
   warnings);
5. save through the shared proofreading business service, refresh the frozen
   source provenance for the saved keys and locally rescan the saved file.

The service object passed to :class:`EndlessSkyRevisionSaver` is the Agent
service: it provides the project/file resolution, the scanner (the same rules
the scan uses) and the proofreading business service.  No model, no provider,
no new storage.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from scripts.core.game_adapters.endless_sky_rules import (
    CLASSIFICATION_QUALITY,
    CLASSIFICATION_STRUCTURAL,
    RULESET_VERSION,
    check_candidate_binding,
)
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError
from scripts.core.services.endless_sky_align_service import (
    load_source_state,
    write_source_state,
)
from scripts.core.services.proofreading_service import (
    ProofreadingConflictError,
    ProofreadingDataError,
)


@dataclass
class SaveContext:
    """Resolved revision-save target and its validated frozen bindings."""

    project: Any
    file_record: Dict[str, Any]
    target_root: Path
    target_path: Path
    file_name: str
    target_text: str
    source_path: Path
    manifest_record: Dict[str, Any]


class EndlessSkyRevisionSaver:
    """Precheck-equals-save revision submission for one Endless Sky file."""

    def __init__(self, service: Any):
        self.service = service

    @property
    def scanner(self):
        return self.service.scanner

    @property
    def proofreading(self):
        return self.service.proofreading

    async def save_revision(self, project_id: str, file_id: str,
                            entries: Sequence[Mapping[str, Any]], base_revision: str, *,
                            structure_patches: Optional[Sequence[Mapping[str, Any]]] = None,
                            glossary: Optional[Mapping[str, str]] = None,
                            declared_retained: Optional[Sequence[str]] = None,
                            policy_fingerprint: str = "") -> Dict[str, Any]:
        """Run the §4.4 save chain and return the Agent save projection."""
        # ES 资源结构受保护：structure patches 在入口就是请求形状错误（与 GUI
        # 路径 game_adapters/proofreading.py 的显式拒绝同一契约），绝不静默丢弃。
        if list(structure_patches or []):
            raise ProofreadingDataError(
                "structure_patches_rejected",
                "Endless Sky resource structure is protected; "
                "edit translation values only.",
                status_code=422)
        ctx = await self._save_context(project_id, file_id, base_revision)
        adapter = self.service._adapter()
        language = str(ctx.manifest_record.get("language") or "zh-CN")
        target_doc = adapter.parse_text(
            ctx.target_text, ctx.target_path, {"relative_path": ctx.file_name})
        source_doc = adapter.parse_text(
            ctx.source_path.read_text(encoding="utf-8"), ctx.source_path,
            {"relative_path": ctx.file_name})

        # Duplicate keys are a request-shape error; binding is §4.4 step 1.
        submitted_keys = self._require_unique_keys(entries)
        self.service._reject_structural(
            self._binding_findings(ctx, target_doc, source_doc, submitted_keys))

        # §4.4 step 2: merge candidates into the in-memory current target document.
        merged_doc, merged_text = self._merge_candidates(
            adapter, ctx, target_doc, entries, language)

        # §4.4 step 3: the same rule group as the scan (precheck = save).
        precheck = self.scanner._file_findings(
            source_doc, merged_doc, merged_text,
            self.service._normalise_glossary(glossary),
            self.service._declared_list(declared_retained))
        self.service._reject_structural(precheck)
        submitted = set(submitted_keys)
        warnings = [self.service._finding_dict(finding) for finding in precheck
                    if finding.key in submitted
                    and self.service._classification(finding) == CLASSIFICATION_QUALITY]

        # §4.4 step 4: structural checks passed → save through the existing
        # business service (file + archive + workflow state stay in Remis).
        result = await self._persist_revision(project_id, file_id, entries, base_revision)

        # §4.4 step 5: successful save → local rescan of exactly this file.
        # The saved translation is now bound against the frozen source, so the
        # persisted provenance is refreshed first: the es.source_changed review
        # item for these keys leaves the queue on the rescan below instead of
        # staying active forever.
        self._record_saved_provenance(ctx.project, ctx.file_name, submitted_keys, source_doc)
        rescan = await self._rescan_file(ctx.project, ctx.file_record, str(ctx.target_path),
                                         glossary, declared_retained, policy_fingerprint)
        return {
            "status": "success",
            "project_id": project_id,
            "file_id": file_id,
            "file_name": ctx.file_name,
            "document_revision": result.get("document_revision"),
            "saved_keys": submitted_keys,
            "warnings": warnings,
            "rescan": rescan,
            "ruleset_version": RULESET_VERSION,
        }

    async def _save_context(self, project_id: str, file_id: str,
                            base_revision: str) -> SaveContext:
        """Resolve the save target and validate its frozen bindings (§4.4 step 1)."""
        service = self.service
        project, file_record = await service._translation_file(project_id, file_id)
        target_root = service._target_root(project)
        target_path = Path(str(file_record.get("file_path") or ""))
        if not target_path.is_file():
            raise EndlessSkyAgentError(
                "es_file_not_found",
                f"Translation file no longer exists on disk: {target_path}",
                status_code=404)
        file_name = service._file_identity(target_root, target_path)
        target_text = target_path.read_text(encoding="utf-8")

        # §4.4 step 1: the current target revision.
        if service._file_hash(target_path) != base_revision:
            raise ProofreadingConflictError(
                "The proofreading target changed after it was loaded.")

        manifest = service._manifest_for(target_root)
        source_root = Path(str(project.get("source_path") or ""))
        source_path = self.scanner._resolve_source_path(source_root, manifest, file_name)
        if source_path is None:
            raise EndlessSkyAgentError(
                "es_source_not_bound",
                f"No English source file is bound to {file_name}.",
                status_code=409)
        manifest_record = (manifest.get("files") or {}).get(file_name) or {}
        recorded_source_hash = str(manifest_record.get("source_hash") or "")
        if recorded_source_hash:
            observed = service._file_hash(source_path)
            if observed != recorded_source_hash:
                raise ProofreadingConflictError(
                    "The frozen English source changed after the proofreading binding was "
                    "created; refresh the proofreading data for this file before saving.")
        return SaveContext(
            project=project, file_record=file_record, target_root=target_root,
            target_path=target_path, file_name=file_name, target_text=target_text,
            source_path=source_path, manifest_record=manifest_record)

    @staticmethod
    def _require_unique_keys(entries: Sequence[Mapping[str, Any]]) -> List[str]:
        """Candidate keys must be unique (request-shape check)."""
        submitted_keys = [str(entry.get("key") or "") for entry in entries]
        if len(submitted_keys) != len(set(submitted_keys)):
            raise EndlessSkyAgentError(
                "es_duplicate_candidate_keys",
                "The submission repeats one or more entry keys.",
                status_code=422)
        return submitted_keys

    def _binding_findings(self, ctx: SaveContext, target_doc: Any, source_doc: Any,
                          submitted_keys: Sequence[str]) -> List[Any]:
        """Every candidate key must bind in the target and the frozen source."""
        findings: List[Any] = []
        for key in submitted_keys:
            for scope, doc in (("target", target_doc), ("source", source_doc)):
                binding = check_candidate_binding(doc.entries, key)
                if binding is not None:
                    binding.details_params = {**(binding.details_params or {}),
                                              "bindingScope": scope,
                                              "fileName": ctx.file_name}
                    if scope == "source":
                        binding.message = (
                            "Candidate key does not bind to any entry in the frozen "
                            "source document")
                    findings.append(binding)
        return findings

    def _merge_candidates(self, adapter: Any, ctx: SaveContext, target_doc: Any,
                          entries: Sequence[Mapping[str, Any]],
                          language: str) -> Tuple[Any, str]:
        """Render the candidate merge and re-parse it (§4.4 step 2)."""
        merged_values = {entry.key: entry.value for entry in target_doc.entries}
        for entry in entries:
            merged_values[str(entry["key"])] = str(entry.get("translation") or "")
        try:
            rendered = adapter.render(target_doc, merged_values, {"code": language})
        except ValueError as exc:
            raise EndlessSkyAgentError(
                "es_candidate_unencodable",
                f"Candidate cannot be encoded as Endless Sky data: {exc}",
                status_code=422) from exc
        if len(rendered) != 1:
            raise EndlessSkyAgentError(
                "es_candidate_unencodable",
                "Candidate merge must address exactly one translation resource.",
                status_code=422)
        merged_text = next(iter(rendered.values()))
        merged_doc = adapter.parse_text(
            merged_text, ctx.target_path, {"relative_path": ctx.file_name})
        return merged_doc, merged_text

    async def _persist_revision(self, project_id: str, file_id: str,
                                entries: Sequence[Mapping[str, Any]],
                                base_revision: str) -> Dict[str, Any]:
        """Write the accepted candidates through the shared proofreading save."""
        entries_list = [{"key": str(entry["key"]),
                         "translation": str(entry.get("translation") or "")}
                        for entry in entries]
        try:
            result = await self.proofreading.save_proofread_data(
                project_id, file_id, entries_list, [], base_revision)
        except ProofreadingDataError as exc:
            # The shared save path rejected a candidate: keep the entry key
            # and the concrete rule reason instead of folding the failure
            # into a reason-less es_save_failed 500.
            raise EndlessSkyAgentError(
                exc.code, exc.message, status_code=exc.status_code) from exc
        if not result:
            raise EndlessSkyAgentError(
                "es_save_failed",
                "The proofreading save service did not confirm the write.",
                status_code=500)
        return result

    @staticmethod
    def _record_saved_provenance(project: Mapping[str, Any], file_name: str,
                                 saved_keys: Sequence[str], source_doc) -> None:
        """Record the frozen source text behind just-saved translations.

        ``files[file_name][key]`` in the alignment source state holds the
        source text the current translation was bound against; after a save
        that is the frozen source itself.  Only keys present in the source
        document are recorded (unbound keys cannot be validated against any
        source).  A missing/unreadable state payload is loaded through the
        align service's loader, which raises rather than failing open.
        """
        source_root = Path(str(project.get("source_path") or ""))
        state = load_source_state(source_root)
        files = dict(state.get("files") or {})
        file_state = dict(files.get(file_name) or {})
        source_by_key = {entry.key: entry.value for entry in source_doc.entries}
        changed = False
        for key in saved_keys:
            value = source_by_key.get(key)
            if value is not None and file_state.get(key) != value:
                file_state[key] = value
                changed = True
        if not changed:
            return
        files[file_name] = file_state
        write_source_state(source_root, files)

    async def _rescan_file(self, project: Mapping[str, Any], file_record: Mapping[str, Any],
                           target_path: str, glossary, declared_retained,
                           policy_fingerprint: str) -> Dict[str, Any]:
        service = self.service
        try:
            report = self.scanner.scan(
                project,
                file_scope=[target_path],
                project_files=[dict(file_record)],
                glossary=service._normalise_glossary(glossary),
                declared_retained=service._declared_list(declared_retained),
                policy_fingerprint=policy_fingerprint,
            )
        except ValueError as exc:
            raise EndlessSkyAgentError(
                "es_rescan_failed",
                f"Save succeeded but the local rescan failed: {exc}",
                status_code=500) from exc
        outcomes = report.outcomes or []
        outcome = outcomes[0] if outcomes else None
        if outcome is None:
            raise EndlessSkyAgentError(
                "es_rescan_failed",
                "Local rescan did not cover the saved file.",
                status_code=500)
        return service._outcome_dict(outcome)


__all__ = ["EndlessSkyRevisionSaver", "SaveContext"]
