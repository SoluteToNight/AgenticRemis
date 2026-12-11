"""Restartable ES file/archive/provenance save with explicit recovery state."""
from __future__ import annotations

import base64
from contextlib import nullcontext
from pathlib import Path

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.proofreading import (
    _archive_source_relative, _binding, _record_es_save_provenance, _verify_frozen_source,
)
from scripts.core.game_adapters.workflow_bridge import atomic_write
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError
from scripts.core.services.endless_sky_project_context import EndlessSkyProjectContextService
from scripts.core.services.endless_sky_save_operations import EndlessSkySaveOperations, digest_bytes
from scripts.core.services.endless_sky_scan_service import EndlessSkyScanService
from scripts.core.game_adapters.endless_sky_rules import CLASSIFICATION_QUALITY, RULESET_VERSION
from scripts.core.services.proofreading_service import ProofreadingConflictError, ProofreadingDataError
from scripts.core.services.endless_sky_save_rollback import EndlessSkySaveRollback
from scripts.core.services.endless_sky_archive_binding import EndlessSkyArchiveBinding


class EndlessSkyDurableSave:
    def __init__(self, proofreading, project):
        self.proofreading = proofreading
        self.project = project
        self.operations = EndlessSkySaveOperations(project)
        self.adapter = EndlessSkyAdapter()
        self.settings = EndlessSkyProjectContextService(proofreading.project_manager.db_path)
        self.archive_binding = EndlessSkyArchiveBinding(proofreading.archive_manager, project, self.operations.root)
        self.rollback_service = EndlessSkySaveRollback(self)

    async def save(self, file_id, target, entries, base_revision, source_revision, *,
                   config_revision="", idempotency_key="", glossary=None, declared_retained=None,
                   _write_locked=False, _review_plan_id=None):
        operation_id, fingerprint = self.operations.identity(
            self.project["project_id"], file_id, base_revision, source_revision,
            entries, {"config_revision": config_revision, "glossary": glossary,
                      "declared_retained": declared_retained}, idempotency_key)
        with nullcontext() if _write_locked else self.operations.guard():
            self.operations.require_available(operation_id, _review_plan_id)
            existing = self.operations.existing(operation_id)
            if existing:
                if existing["request_fingerprint"] != fingerprint:
                    raise EndlessSkyAgentError("es_idempotency_conflict", "Idempotency key has another payload.",
                                              status_code=409)
                if existing["stage"] != "verified":
                    self.operations.activate(operation_id)
                return await self._execute(existing)
            operation = self._prepare(file_id, Path(target), entries, base_revision, source_revision,
                                      config_revision, glossary, declared_retained)
            operation.update(operation_id=operation_id, request_fingerprint=fingerprint, stage="prepared",
                             review_plan_id=_review_plan_id)
            self.operations.write(operation)
            self.operations.activate(operation_id)
            return await self._execute(operation)

    def _prepare(self, file_id, target, entries, base_revision, source_revision,
                 config_revision, glossary, declared_retained):
        discovery = self.adapter.discover(Path(self.project["source_path"]), {})
        if target.resolve() in {resource.path.resolve() for resource in discovery.resources}:
            raise ProofreadingDataError("source_is_readonly", "English resources are read-only.", status_code=409)
        try:
            self._require_target_tree(target)
        except ValueError as exc:
            raise ProofreadingDataError("es_target_outside_project", str(exc), status_code=409) from exc
        if not source_revision:
            raise ProofreadingDataError("source_revision_required", "Reload source context before saving.",
                                        status_code=428)
        original = target.read_bytes()
        if not base_revision or digest_bytes(original) != base_revision:
            raise ProofreadingConflictError("The proofreading target changed after review.")
        source_path, language, source = _binding(self.project, target, self.adapter)
        if digest_bytes(source_path.read_bytes()) != source_revision:
            raise ProofreadingConflictError("The English source changed after review.")
        _verify_frozen_source(self.adapter, target, source_path)
        settings = self.settings.resolve(self.project, glossary=glossary, declared_retained=declared_retained)
        if not config_revision:
            raise ProofreadingDataError("config_revision_required", "Reload project context before saving.",
                                        status_code=428)
        if config_revision and config_revision != settings.revision:
            raise ProofreadingConflictError("Project terminology or policy changed after review.")
        document = self.adapter.parse(target)
        values = {entry.key: entry.value for entry in document.entries}
        keys = [entry["key"] for entry in entries]
        if len(keys) != len(set(keys)):
            raise EndlessSkyAgentError("es_duplicate_candidate_keys", "Candidate keys must be unique.", status_code=422)
        if not set(keys).issubset(values.keys() & source.keys()):
            from scripts.core.services.endless_sky_agent_service import EndlessSkyAgentService
            from scripts.core.game_adapters.endless_sky_rules import check_candidate_binding
            missing = [check_candidate_binding(document.entries, key) for key in keys if key not in values]
            raise EndlessSkyAgentError("es_structural_rejected", "Candidate key is not bound.", status_code=422,
                                      extra={"findings": [EndlessSkyAgentService._finding_dict(item)
                                                          for item in missing if item is not None]})
        values.update({entry["key"]: str(entry["translation"]) for entry in entries})
        try:
            rendered = self.adapter.render(document, values, {"code": language})
        except ValueError as exc:
            raise ProofreadingDataError("es_candidate_unencodable", str(exc), status_code=422) from exc
        if len(rendered) != 1:
            raise ProofreadingDataError("es_candidate_unencodable", "Save must address one resource.", status_code=422)
        candidate = next(iter(rendered.values()))
        source_doc = self.adapter.parse(source_path, {"relative_path": document.metadata["relative_path"]})
        target_doc = self.adapter.parse_text(candidate, target, {"relative_path": document.metadata["relative_path"]})
        findings = EndlessSkyScanService()._file_findings(source_doc, target_doc, candidate,
                                                       settings.glossary, settings.declared_retained,
                                                       term_metadata=settings.term_metadata)
        if any(finding.blocking for finding in findings):
            from scripts.core.services.endless_sky_agent_service import EndlessSkyAgentService
            raise EndlessSkyAgentError("es_structural_rejected", "Candidate violates structural ES rules.",
                                      status_code=422, extra={"findings": [EndlessSkyAgentService._finding_dict(item)
                                                                         for item in findings if item.blocking]})
        archive_file = _archive_source_relative(discovery, source_path,
                                                Path(self.project["source_path"]).resolve())
        binding = self.archive_binding.prepare(archive_file, source_revision, entries, language)
        from scripts.core.services.endless_sky_align_service import load_source_state
        from scripts.core.services.endless_sky_review_requirements import changed_sources
        expected_sources = load_source_state(self.project["source_path"]).get("files", {}).get(archive_file, {})
        return {"project_id": self.project["project_id"], "file_id": file_id,
                "target_path": str(target.resolve()), "source_path": str(source_path.resolve()),
                "source_revision": source_revision, "base_revision": base_revision,
                "document_revision": digest_bytes(candidate.encode("utf-8")),
                "before_bytes": base64.b64encode(original).decode("ascii"), "candidate": candidate,
                "entries": entries, "language": language,
                "archive_file": archive_file,
                "archive_binding": binding,
                "review_requirements": changed_sources(source_doc, expected_sources),
                "rollback_before": self.rollback_service.capture(target, archive_file, entries, language, binding),
                "settings_revision": settings.revision, "glossary": settings.glossary,
                "declared_retained": settings.declared_retained}

    async def _execute(self, operation):
        try:
            if "archive_binding" not in operation:
                raise ValueError("This operation predates explicit archive source binding; inspect before recovery.")
            records = await self.proofreading.project_manager.get_project_files(self.project["project_id"])
            registered = next((item for item in records if item["file_id"] == operation["file_id"]), None)
            if (not registered or registered.get("file_type") != "translation"
                    or Path(registered["file_path"]).resolve() != Path(operation["target_path"]).resolve()):
                raise ValueError("Operation target no longer matches the registered translation file.")
            operation.setdefault("file_status_before", registered.get("status", "todo"))
            self._require_target_tree(Path(operation["target_path"]))
            if operation["stage"] == "rolling_back":
                return await self.rollback_service.rollback(operation)
            if operation["stage"] == "rolled_back":
                raise ValueError("This save was rolled back; create a new reviewed request.")
            if digest_bytes(operation["candidate"].encode("utf-8")) != operation["document_revision"]:
                raise ValueError("Operation candidate integrity check failed.")
            self._check_current(operation)
            if operation["stage"] == "verified":
                self._verify_effects(operation)
                return operation["result"]
            await self._apply(operation)
            self._check_current(operation)
            self._verify_effects(operation)
            operation["rollback_after"] = self.rollback_service.capture(
                Path(operation["target_path"]), operation["archive_file"], operation["entries"], operation["language"],
                operation["archive_binding"])
            result = {"status": "success", "operation_id": operation["operation_id"],
                      "project_id": operation["project_id"], "file_id": operation["file_id"],
                      "file_name": operation["archive_file"],
                      "saved_keys": [entry["key"] for entry in operation["entries"]],
                      "warnings": operation.get("warnings", []), "rescan": operation["rescan"],
                      "ruleset_version": RULESET_VERSION, "config_revision": operation["settings_revision"],
                      "document_revision": operation["document_revision"],
                      "source_revision": operation["source_revision"]}
            operation.update(result=result, error=None)
            self.operations.write(operation, "verified")
            return result
        except Exception as exc:
            operation["error"] = {"type": type(exc).__name__, "message": str(exc)}
            self.operations.write(operation)
            raise EndlessSkyAgentError("es_save_recovery_required", "Save requires recovery; query its operation.",
                                      status_code=409, extra={"operation_id": operation["operation_id"],
                                                              "stage": operation["stage"]}) from exc

    def _check_current(self, operation):
        target = Path(operation["target_path"])
        self._require_target_tree(target)
        files = self.adapter.discover(Path(self.project["source_path"]), {}).resources
        if target.resolve() in {resource.path.resolve() for resource in files}:
            raise ValueError("Operation target became an English source resource.")
        if digest_bytes(Path(operation["source_path"]).read_bytes()) != operation["source_revision"]:
            raise ValueError("Operation source changed; recovery needs explicit reconciliation.")
        allowed = {operation["document_revision"]}
        if operation["stage"] == "prepared":
            if operation.get("review_requirements"):
                from scripts.core.endless_sky_coverage_repository import EndlessSkyCoverageRepository
                from scripts.core.services.endless_sky_review_storage import review_storage_for
                repository = EndlessSkyCoverageRepository(review_storage_for(self.proofreading.project_manager) / "batch.sqlite")
                repository.require(self.project["project_id"], operation["archive_file"], operation["review_requirements"])
            allowed.add(operation["base_revision"])
        if digest_bytes(target.read_bytes()) not in allowed:
            raise ValueError("Operation target changed outside this operation.")
        settings = self.settings.resolve(self.project, glossary=operation["glossary"],
                                         declared_retained=operation["declared_retained"])
        if settings.revision != operation["settings_revision"]:
            raise ValueError("Operation terminology or project policy changed.")

    def _require_target_tree(self, target):
        config = self.settings._config(self.project)
        roots = self.settings._workspace(self.project, config)["translation_roots"]
        if not roots or not target.resolve().is_relative_to(Path(roots[0])):
            raise ValueError("Save target is outside the registered translation tree.")

    async def _apply(self, operation):
        target = Path(operation["target_path"])
        if operation["stage"] == "prepared":
            if digest_bytes(target.read_bytes()) != operation["document_revision"]:
                atomic_write(target, operation["candidate"])
            self.operations.write(operation, "file_committed")
        if operation["stage"] == "file_committed":
            binding = operation["archive_binding"]
            self.archive_binding.ensure(binding)
            self.operations.write(operation)
            count = self.proofreading.archive_manager.update_translations(
                self.project["name"], operation["archive_file"], operation["entries"],
                operation["language"], project_id=self.project["project_id"], version_id=binding["version_id"],
                expected_sources=binding["sources"], expected_values=operation["rollback_before"]["archive"])
            if count != len(operation["entries"]):
                raise RuntimeError("Archive did not persist all submitted entries.")
            self.operations.write(operation, "archive_committed")
        keys = [entry["key"] for entry in operation["entries"]]
        if operation["stage"] == "archive_committed":
            from scripts.core.game_adapters.review_state import acknowledge
            acknowledge(target, keys)
            source_path, _, source = _binding(self.project, target, self.adapter)
            _record_es_save_provenance(self.adapter, self.project, target, keys, source)
            self.operations.write(operation, "metadata_committed")
        if operation["stage"] == "metadata_committed":
            from scripts.core.services.endless_sky_agent_service import EndlessSkyAgentService
            agent = EndlessSkyAgentService(self.proofreading)
            report = await agent.scan(self.project["project_id"], [str(target)],
                                      glossary=operation["glossary"],
                                      declared_retained=operation["declared_retained"], _write_locked=True,
                                      _reviewing_keys=keys if operation.get("review_plan_id") else None)
            if report["failed_files"] or len(report["scanned_files"]) != 1:
                raise RuntimeError("Saved file could not be verified by the local scan.")
            operation["rescan"] = report["scanned_files"][0]
            issues = await agent.list_issues(self.project["project_id"], file_id=operation["file_id"], limit=500)
            submitted = {entry["key"] for entry in operation["entries"]}
            operation["warnings"] = [item for item in issues["issues"]
                                     if item.get("key") in submitted
                                     and item.get("classification") == CLASSIFICATION_QUALITY]
            from scripts.core.services.endless_sky_review_coverage import EndlessSkyReviewCoverage
            await EndlessSkyReviewCoverage(agent).refresh_file_statuses(self.project["project_id"], [operation["file_id"]])

    async def recover(self, operation_id):
        with self.operations.guard():
            operation = self.operations.read(operation_id)
            self.operations.require_available(operation_id, operation.get("review_plan_id"))
            if operation["stage"] != "verified":
                self.operations.activate(operation_id)
            return await self._execute(operation)

    def verify(self, operation_id):
        with self.operations.guard():
            operation = self.operations.read(operation_id)
            if "archive_binding" not in operation:
                raise EndlessSkyAgentError("es_operation_upgrade_required", "Inspect the legacy operation's archive binding first.",
                                          status_code=409)
            if operation["stage"] != "verified":
                raise EndlessSkyAgentError("es_save_recovery_required", "Operation has not completed verification.",
                                          status_code=409, extra={"operation_id": operation_id})
            self._check_current(operation)
            self._verify_effects(operation)
            return {**self.operations.projection(operation), "verified": True}

    async def rollback(self, operation_id, *, _write_locked=False):
        with nullcontext() if _write_locked else self.operations.guard():
            operation = self.operations.read(operation_id)
            self.operations.require_available(operation_id, operation.get("review_plan_id"))
            if "archive_binding" not in operation:
                raise EndlessSkyAgentError("es_operation_upgrade_required", "Inspect the legacy operation's archive binding first.",
                                          status_code=409)
            records = await self.proofreading.project_manager.get_project_files(self.project["project_id"])
            record = next((item for item in records if item["file_id"] == operation["file_id"]), None)
            if (not record or record.get("file_type") != "translation"
                    or Path(record["file_path"]).resolve() != Path(operation["target_path"]).resolve()):
                raise EndlessSkyAgentError("es_rollback_conflict", "Rollback target is no longer registered.",
                                          status_code=409)
            try:
                self._require_target_tree(Path(operation["target_path"]))
                return await self.rollback_service.rollback(operation)
            except (ValueError, OSError, RuntimeError) as exc:
                raise EndlessSkyAgentError("es_rollback_conflict", str(exc), status_code=409,
                                          extra={"operation_id": operation_id, "stage": operation["stage"]}) from exc

    def _verify_effects(self, operation):
        from scripts.core.game_adapters.output_records import output_record
        from scripts.core.services.endless_sky_align_service import load_source_state
        archived = self.archive_binding.values(operation["archive_binding"])
        if any(archived.get(item["key"]) != item["translation"] for item in operation["entries"]):
            raise ValueError("Archive no longer matches the save.")
        target = Path(operation["target_path"])
        source_path, _, sources = _binding(self.project, target, self.adapter)
        _verify_frozen_source(self.adapter, target, source_path)
        _, record = output_record(target)
        review = {entry["key"]: entry.get("needs_review", False) for entry in record.get("entries", [])}
        state = load_source_state(self.project["source_path"])
        provenance = state.get("files", {}).get(operation["archive_file"], {})
        for item in operation["entries"]:
            if review.get(item["key"], True) or provenance.get(item["key"]) != sources.get(item["key"]):
                raise ValueError("Saved source provenance or review acknowledgement is incomplete.")
