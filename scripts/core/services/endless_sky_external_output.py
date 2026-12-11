"""Immutable external-output observation, explicit acceptance, and audit parity for ES."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Optional

from scripts.core.batch_artifacts import BatchArtifacts, fingerprint
from scripts.core.batch_repository import BatchConflict, BatchRepository
from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.endless_sky_rules import (
    CLASSIFICATION_QUALITY,
    CLASSIFICATION_STRUCTURAL,
    RULESET_VERSION,
)
from scripts.core.game_adapters.proofreading import _archive_source_relative, _binding
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError
from scripts.core.services.endless_sky_archive_binding import EndlessSkyArchiveBinding
from scripts.core.services.endless_sky_project_context import EndlessSkyProjectContextService
from scripts.core.services.endless_sky_review_coverage import EndlessSkyReviewCoverage
from scripts.core.services.endless_sky_save_operations import EndlessSkySaveOperations, digest_bytes
from scripts.core.services.endless_sky_scan_service import EndlessSkyScanService


class EndlessSkyExternalOutputService:
    """Observe external edits read-only and accept them explicitly into the archive."""

    def __init__(self, agent, storage_root: Path):
        self.agent = agent
        self.storage_root = Path(storage_root)
        self.repository = BatchRepository(self.storage_root / "batch.sqlite")
        self.artifacts = BatchArtifacts(self.storage_root / "artifacts")
        self.adapter = EndlessSkyAdapter()
        self.scanner = EndlessSkyScanService()

    async def observe(self, project_id: str, file_ids: Optional[list[str]] = None) -> dict[str, Any]:
        project = await self.agent._project(project_id)
        settings = EndlessSkyProjectContextService(self.agent.proofreading.project_manager.db_path).resolve(project)
        selected = await self._registered_translations(project_id, file_ids)
        discovery = self.adapter.discover(Path(project["source_path"]), {})
        source_root = Path(project["source_path"]).resolve()
        operations = EndlessSkySaveOperations(project)
        archive_binding = EndlessSkyArchiveBinding(
            self.agent.proofreading.archive_manager, project, operations.root,
        )

        observed_files: list[dict[str, Any]] = []
        for item in selected:
            observed_files.append(
                self._inspect_file(project, item, discovery, source_root, settings, archive_binding)
            )

        payload = {
            "project_id": project_id,
            "config_revision": settings.revision,
            "ruleset_version": RULESET_VERSION,
            "observed_at": time.time(),
            "files": observed_files,
        }
        artifact_ref = self.artifacts.put(payload)
        obs_id = "es_obs_" + fingerprint([project_id, settings.revision, [
            (f["file_id"], f["target_revision"], f["source_revision"]) for f in observed_files
        ]])[:24]
        record = {
            "id": obs_id,
            "project_id": project_id,
            "config_revision": settings.revision,
            "artifact_ref": artifact_ref,
            "status": "observed",
            "observed_at": payload["observed_at"],
        }
        try:
            self.repository.get(obs_id, "es_output_observation")
        except BatchConflict as exc:
            if exc.status != 404:
                raise
            self.repository.put("es_output_observation", record)
        return self._format_observation(obs_id, payload)

    def get_observation(self, project_id: str, observation_id: str) -> dict[str, Any]:
        record = self.repository.get(observation_id, "es_output_observation")
        if record["project_id"] != project_id:
            raise EndlessSkyAgentError("es_observation_not_found", "Observation belongs to another project.", status_code=404)
        payload = self.artifacts.get(record["artifact_ref"])
        result = self._format_observation(observation_id, payload)
        result["status"] = record.get("status", "observed")
        return result

    async def accept(
        self,
        project_id: str,
        observation_id: str,
        actor: str,
        idempotency_key: str,
        approved: bool,
        file_ids: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        if not approved:
            raise EndlessSkyAgentError("approval_required", "Accepting external output requires explicit approval.", status_code=409)
        record = self.repository.get(observation_id, "es_output_observation")
        if record["project_id"] != project_id:
            raise EndlessSkyAgentError("es_observation_not_found", "Observation belongs to another project.", status_code=404)
        payload = self.artifacts.get(record["artifact_ref"])
        selected_ids = list(file_ids) if file_ids is not None else [f["file_id"] for f in payload["files"]]
        request_fp = fingerprint([project_id, observation_id, sorted(selected_ids), actor])
        accept_id = "es_acc_" + fingerprint([project_id, observation_id, idempotency_key])[:24]
        try:
            existing = self.repository.get(accept_id, "es_output_acceptance")
            if existing["request_fingerprint"] != request_fp:
                raise EndlessSkyAgentError("es_idempotency_conflict", "Idempotency key already used with another payload.", status_code=409)
            return existing["receipt"]
        except BatchConflict as exc:
            if exc.status != 404:
                raise

        project = await self.agent._project(project_id)
        operations = EndlessSkySaveOperations(project)
        with operations.guard():
            operations.require_available(accept_id, None)
            settings = EndlessSkyProjectContextService(self.agent.proofreading.project_manager.db_path).resolve(project)
            if settings.revision != payload["config_revision"]:
                raise EndlessSkyAgentError("es_external_output_stale", "Project terminology or policy changed since observation.", status_code=409)

            by_id = {f["file_id"]: f for f in payload["files"]}
            missing_ids = [fid for fid in selected_ids if fid not in by_id]
            if missing_ids:
                raise EndlessSkyAgentError("es_observation_file_missing", "Selected file IDs are not in this observation.", status_code=422)

            chosen = [by_id[fid] for fid in selected_ids]
            self._verify_live_files(project, chosen)
            archive_binding = EndlessSkyArchiveBinding(
                self.agent.proofreading.archive_manager, project, operations.root,
            )
            accepted_files, accepted_entries = self._commit_archive(project, chosen, archive_binding)

            receipt = {
                "acceptance_id": accept_id,
                "observation_id": observation_id,
                "project_id": project_id,
                "actor": actor,
                "status": "accepted",
                "accepted_files": accepted_files,
                "accepted_entry_count": accepted_entries,
                "review_coverage_granted": False,
                "config_revision": settings.revision,
            }
            self.repository.put("es_output_acceptance", {
                "id": accept_id,
                "project_id": project_id,
                "observation_id": observation_id,
                "request_fingerprint": request_fp,
                "receipt": receipt,
            })
            self.repository.update(observation_id, {"status": "accepted"})
            return receipt

    async def audit(self, project_id: str, file_ids: Optional[list[str]] = None) -> dict[str, Any]:
        """Return deterministic audit parity: structural blockers, quality warnings, review queue, and drift."""
        observed = await self.observe(project_id, file_ids)
        coverage = await EndlessSkyReviewCoverage(self.agent, self.storage_root).evaluate(project_id, file_ids)
        structural_blockers = [
            {"file_id": f["file_id"], "file_name": f["file_name"], "findings": f["structural_blockers"]}
            for f in observed["files"] if f["structural_blockers"]
        ]
        quality_warnings = [
            {"file_id": f["file_id"], "file_name": f["file_name"], "findings": f["quality_warnings"]}
            for f in observed["files"] if f["quality_warnings"]
        ]
        return {
            "project_id": project_id,
            "ruleset_version": RULESET_VERSION,
            "config_revision": observed["config_revision"],
            "observation_id": observed["observation_id"],
            "structural_blocker_files": len(structural_blockers),
            "structural_blockers": structural_blockers,
            "quality_warning_files": len(quality_warnings),
            "quality_warnings": quality_warnings,
            "review_work_queue": {
                "counts": coverage["counts"],
                "failed_files": coverage["failed_files"],
            },
            "external_output_drift": {
                "files_with_drift": observed["files_with_drift"],
                "files_blocked": observed["files_blocked"],
            },
        }

    async def _registered_translations(self, project_id: str, file_ids: Optional[list[str]]) -> list[dict[str, Any]]:
        records = [
            item for item in await self.agent.proofreading.project_manager.get_project_files(project_id)
            if item.get("file_type") == "translation"
        ]
        if file_ids is None:
            return sorted(records, key=lambda r: r["file_path"])
        by_id = {item["file_id"]: item for item in records}
        missing = [fid for fid in file_ids if fid not in by_id]
        if missing:
            raise EndlessSkyAgentError("es_file_not_found", f"Unknown translation file IDs: {missing}", status_code=404)
        return [by_id[fid] for fid in file_ids]

    def _inspect_file(self, project, item, discovery, source_root, settings, archive_binding) -> dict[str, Any]:
        target = Path(item["file_path"])
        target_bytes = target.read_bytes()
        target_rev = digest_bytes(target_bytes)
        source_path, language, _ = _binding(project, target, self.adapter)
        source_bytes = source_path.read_bytes()
        source_rev = digest_bytes(source_bytes)
        target_text = target_bytes.decode("utf-8")
        target_doc = self.adapter.parse_text(target_text, target)
        rel = target_doc.metadata["relative_path"]
        source_doc = self.adapter.parse_text(source_bytes.decode("utf-8"), source_path, {"relative_path": rel})
        archive_file = _archive_source_relative(discovery, source_path, source_root)

        findings = self.scanner._file_findings(source_doc, target_doc, target_text, settings.glossary,
                                               settings.declared_retained, term_metadata=settings.term_metadata)
        blockers = [self._finding_dict(f) for f in findings if self._is_structural(f)]
        warnings = [self._finding_dict(f) for f in findings if self._is_quality(f)]

        live_values = {e.key: e.value for e in target_doc.entries}
        source_keys = {e.key: e.value for e in source_doc.entries}
        shared_entries = [{"key": k, "translation": live_values[k]} for k in sorted(live_values.keys() & source_keys.keys())]
        archived = self._archived_before(archive_binding, archive_file, source_rev, shared_entries, language)
        changed = [
            {"key": e["key"], "before": archived.get(e["key"]), "translation": e["translation"]}
            for e in shared_entries
            if archived.get(e["key"]) != e["translation"]
        ]
        return {
            "file_id": item["file_id"],
            "file_name": archive_file,
            "target_path": str(target.resolve()),
            "source_path": str(source_path.resolve()),
            "language": language,
            "target_revision": target_rev,
            "source_revision": source_rev,
            "changed_count": len(changed),
            "changed_entries": changed,
            "structural_blockers": blockers,
            "quality_warnings": warnings,
            "can_accept": not blockers,
        }

    @staticmethod
    def _archived_before(archive_binding, archive_file, source_rev, entries, language) -> dict[str, Optional[str]]:
        if not entries:
            return {}
        try:
            binding = archive_binding.prepare(archive_file, source_rev, entries, language)
            return dict(binding.get("before") or {})
        except EndlessSkyAgentError as exc:
            if exc.code == "es_archive_project_missing":
                return {e["key"]: None for e in entries}
            raise

    @staticmethod
    def _verify_live_files(project, chosen: list[dict[str, Any]]) -> None:
        for entry in chosen:
            if not entry["can_accept"]:
                raise EndlessSkyAgentError(
                    "es_external_output_structural_error",
                    f"File {entry['file_name']} has blocking structural findings.",
                    status_code=409,
                    extra={"file_id": entry["file_id"], "structural_blockers": entry["structural_blockers"]},
                )
            if digest_bytes(Path(entry["target_path"]).read_bytes()) != entry["target_revision"]:
                raise EndlessSkyAgentError("es_external_output_stale", f"Target file {entry['file_name']} changed since observation.", status_code=409)
            if digest_bytes(Path(entry["source_path"]).read_bytes()) != entry["source_revision"]:
                raise EndlessSkyAgentError("es_external_output_stale", f"Source file {entry['file_name']} changed since observation.", status_code=409)

    def _commit_archive(self, project, chosen: list[dict[str, Any]], archive_binding) -> tuple[list[str], int]:
        accepted_files: list[str] = []
        accepted_entries = 0
        for entry in chosen:
            changed = entry["changed_entries"]
            if not changed:
                continue
            entries_payload = [{"key": c["key"], "translation": c["translation"]} for c in changed]
            binding = archive_binding.prepare(entry["file_name"], entry["source_revision"], entries_payload, entry["language"])
            archive_binding.ensure(binding)
            expected_before = {c["key"]: c["before"] for c in changed}
            count = self.agent.proofreading.archive_manager.update_translations(
                project["name"], entry["file_name"], entries_payload, entry["language"],
                project_id=project["project_id"], version_id=binding["version_id"],
                expected_sources=binding["sources"], expected_values=expected_before,
            )
            if count != len(entries_payload):
                raise EndlessSkyAgentError("es_external_output_archive_conflict", "Archive CAS rejected external output acceptance.", status_code=409)
            accepted_files.append(entry["file_id"])
            accepted_entries += count
        return accepted_files, accepted_entries

    @staticmethod
    def _classification(finding) -> str:
        params = getattr(finding, "details_params", None) or {}
        return str(params.get("classification") or getattr(finding, "classification", "") or "")

    @classmethod
    def _is_structural(cls, finding) -> bool:
        return bool(getattr(finding, "blocking", False)) or cls._classification(finding) == CLASSIFICATION_STRUCTURAL

    @classmethod
    def _is_quality(cls, finding) -> bool:
        return not cls._is_structural(finding) and cls._classification(finding) == CLASSIFICATION_QUALITY

    @classmethod
    def _finding_dict(cls, finding) -> dict[str, Any]:
        return {
            "code": getattr(finding, "error_code", None) or getattr(finding, "code", None) or "",
            "severity": str(getattr(finding, "severity", "") or getattr(getattr(finding, "level", None), "value", "")),
            "classification": cls._classification(finding),
            "blocking": bool(getattr(finding, "blocking", False)),
            "key": getattr(finding, "key", None) or "",
            "message": str(getattr(finding, "message", "")),
        }

    @staticmethod
    def _format_observation(observation_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        files = payload["files"]
        return {
            "observation_id": observation_id,
            "project_id": payload["project_id"],
            "config_revision": payload["config_revision"],
            "ruleset_version": payload["ruleset_version"],
            "observed_at": payload["observed_at"],
            "total_files": len(files),
            "files_with_drift": sum(1 for f in files if f["changed_count"] > 0),
            "files_blocked": sum(1 for f in files if not f["can_accept"]),
            "files": files,
        }
