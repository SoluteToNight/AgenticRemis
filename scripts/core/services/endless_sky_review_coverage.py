"""Compute current review coverage from verified, content-bound receipts."""
from __future__ import annotations

from collections import Counter
from pathlib import Path

from scripts.core.batch_artifacts import BatchArtifacts
from scripts.core.batch_repository import BatchConflict
from scripts.core.endless_sky_coverage_repository import EndlessSkyCoverageRepository
from scripts.core.services.endless_sky_review_snapshots import EndlessSkyReviewSnapshots
from scripts.core.services.endless_sky_review_runtime import require_dependencies
from scripts.core.services.endless_sky_review_storage import review_storage_for
from scripts.core.services.endless_sky_save_operations import EndlessSkySaveOperations, digest_bytes
from scripts.core.services.endless_sky_archive_binding import EndlessSkyArchiveBinding
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError
from scripts.core.services.proofreading_service import ProofreadingConflictError, ProofreadingDataError


class EndlessSkyReviewCoverage:
    def __init__(self, agent, storage=None):
        self.agent = agent
        storage = Path(storage) if storage else review_storage_for(agent.proofreading.project_manager)
        self.repository = EndlessSkyCoverageRepository(storage / "batch.sqlite")
        self.artifacts = BatchArtifacts(storage / "artifacts")
        self.snapshots = EndlessSkyReviewSnapshots(agent, self.artifacts)

    async def evaluate(self, project_id, file_ids=None):
        project = await self.agent._project(project_id)
        records = await self.agent.proofreading.project_manager.get_project_files(project_id)
        records = [record for record in records if record.get("file_type") == "translation"
                   and (file_ids is None or record["file_id"] in file_ids)]
        if file_ids is not None and set(file_ids) != {record["file_id"] for record in records}:
            raise BatchConflict("review_file_scope_invalid", "Coverage scope contains unknown translation files.")
        indexed = self.repository.coverage(project_id)
        requirements = self.repository.requirements(project_id)
        rows, files, failures, cache = [], [], [], {}
        settings = self.agent.project_context.resolve(project)
        from scripts.core.services.endless_sky_align_service import load_source_state
        source_state = load_source_state(project["source_path"]).get("files", {})
        archive = EndlessSkyArchiveBinding(self.agent.proofreading.archive_manager, project,
                                           EndlessSkySaveOperations(project).root, readonly=True)
        for record in records:
            try:
                file = await self.snapshots.file(project_id, record["file_id"], cache)
                statuses = Counter()
                for unit in file["units"].values():
                    previous = source_state.get(file["file_name"], {})
                    required = [member["key"] for member in unit["members"] if
                                (member["key"] in requirements and requirements[member["key"]]["source_hash"] == digest_bytes(member["source"].encode("utf-8")))
                                or (member["key"] in previous and previous[member["key"]] != member["source"])]
                    entry = indexed.get(unit["unit_id"])
                    reason = self._invalid(entry, project, file, unit, settings.revision, archive.values, cache) if entry else "never_reviewed"
                    status = "required" if required else "reviewed" if reason is None else "stale" if entry else "unreviewed"
                    statuses[status] += 1
                    rows.append({"unit_id": unit["unit_id"], "file_id": record["file_id"], "file_name": file["file_name"],
                                 "kind": unit["kind"], "member_count": unit["member_count"], "status": status,
                                 "root_type": unit["root_type"], "root_identity": unit["root_identity"],
                                 "reason": "source_changed" if required else reason, "required_members": required,
                                 "selector_key": unit["members"][0]["key"],
                                 "member_keys": [member["key"] for member in unit["members"]],
                                 "receipt_ref": entry["receipt_ref"] if entry else None})
                files.append({"file_id": record["file_id"], "file_name": file["file_name"],
                              "units": len(file["units"]), "counts": dict(statuses),
                              "complete": bool(file["units"]) and statuses["reviewed"] == len(file["units"])})
            except (ValueError, OSError, BatchConflict, EndlessSkyAgentError, ProofreadingConflictError, ProofreadingDataError) as exc:
                failures.append({"file_id": record["file_id"], "error": str(exc)})
        return {"project_id": project_id, "counts": dict(Counter(row["status"] for row in rows)),
                "unit_count": len(rows), "member_count": sum(row["member_count"] for row in rows),
                "files": files, "failed_files": failures, "units": rows,
                "complete": bool(files) and not failures and all(file["complete"] or file["units"] == 0 for file in files)}

    def _invalid(self, entry, project, file, unit, config_revision, archive_values, cache):
        try:
            receipt = self.artifacts.get(entry["receipt_ref"])
            verified_unit = self.artifacts.get(receipt["unit_ref"])
            if (receipt["project_id"] != project["project_id"] or receipt["unit_id"] != unit["unit_id"]
                    or receipt["file_id"] != file["record"]["file_id"] or receipt["plan_id"] != entry["plan_id"]
                    or receipt["result_id"] != entry["result_id"]):
                return "receipt_identity_mismatch"
            if (verified_unit["baseline"] != unit["baseline"] or receipt["source_revision"] != file["source_revision"]
                    or receipt["config_revision"] != config_revision):
                return "content_or_policy_changed"
            plans = cache.setdefault("_plans", {})
            if entry["plan_id"] not in plans:
                plans[entry["plan_id"]] = self.repository.get(entry["plan_id"], "es_review_apply")
            if plans[entry["plan_id"]]["stage"] != "completed":
                return "application_not_completed"
            if plans[entry["plan_id"]]["results"].get(receipt["task_id"]) != entry["result_id"]:
                return "result_not_bound_to_application"
            operations = cache.setdefault("_operations", {})
            if receipt["operation_id"] not in operations:
                operations[receipt["operation_id"]] = EndlessSkySaveOperations(project).read(receipt["operation_id"])
            operation = operations[receipt["operation_id"]]
            if operation["stage"] != "verified":
                return "application_rolled_back_or_incomplete"
            binding = {**operation["archive_binding"], "sources": {member["key"]: member["source"] for member in unit["members"]}}
            archived = archive_values(binding)
            if archived != {member["key"]: member["target"] for member in unit["members"]}:
                return "archive_changed"
            dependencies = self.artifacts.get(receipt["dependency_ref"])
            require_dependencies(dependencies, cache=cache.setdefault("_receipt_dependencies", {}))
        except (ValueError, OSError, BatchConflict, KeyError, TypeError, EndlessSkyAgentError) as exc:
            return "evidence_unavailable: " + str(exc)
        return None

    async def refresh_file_statuses(self, project_id, file_ids):
        report = await self.evaluate(project_id, file_ids)
        if report["failed_files"]:
            raise BatchConflict("review_coverage_unavailable", "Cannot complete files whose coverage cannot be verified.")
        for file in report["files"]:
            if file["units"]:
                await self.agent.proofreading.project_manager.update_file_status_with_kanban_sync(
                    project_id, file["file_id"], "done" if file["complete"] else "proofreading")
        return {key: value for key, value in report.items() if key != "units"}

    async def refresh_scan_statuses(self, project_id, report):
        if not self.repository.has_coverage(project_id):
            return
        identifiers = [file.file_id for file in report.scanned_files if file.file_id]
        if identifiers:
            await self.refresh_file_statuses(project_id, identifiers)
        for file in report.failed_files:
            if file.file_id:
                await self.agent.proofreading.project_manager.update_file_status_with_kanban_sync(
                    project_id, file.file_id, "proofreading")
