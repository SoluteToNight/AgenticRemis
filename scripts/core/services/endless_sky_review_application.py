"""Admin plans and serial application of accepted review results."""
from __future__ import annotations

from collections import defaultdict

from scripts.core.batch_artifacts import fingerprint
from scripts.core.batch_repository import BatchConflict
from scripts.core.services.endless_sky_durable_save import EndlessSkyDurableSave
from scripts.core.services.endless_sky_save_operations import EndlessSkySaveOperations
from scripts.core.services.endless_sky_review_runtime import require_dependencies
from scripts.core.services.endless_sky_review_receipts import EndlessSkyReviewReceipts


class EndlessSkyReviewApplication:
    def __init__(self, reviews):
        self.reviews = reviews
        self.repository = reviews.repository

    async def plan(self, project_id, batch_id, key, actor, task_ids=None):
        self.reviews.batch(project_id, batch_id)
        identity = "es_apply_" + fingerprint([batch_id, key])
        request_digest = fingerprint([batch_id, actor, sorted(task_ids) if task_ids is not None else None])
        try:
            previous = self.repository.get(identity, "es_review_apply")
        except BatchConflict as exc:
            if exc.status != 404:
                raise
        else:
            if previous["request_fingerprint"] != request_digest:
                raise BatchConflict("review_apply_idempotency_conflict", "Plan key has another selection.")
            return previous
        project = await self.reviews.agent._project(project_id)
        with EndlessSkySaveOperations(project).guard():
            EndlessSkySaveOperations(project).require_available("")
            tasks = [self.reviews.task(project_id, task_id) for task_id in task_ids] if task_ids is not None else self.repository.all_tasks(batch_id, {"accepted"})
            files, results, cache = defaultdict(list), {}, {}
            for task in tasks:
                if task["batch_id"] != batch_id or task["status"] != "accepted":
                    raise BatchConflict("review_apply_requires_acceptance", "Plan only current admin-accepted results.")
                result = self.repository.result(task["result_id"])
                frozen = self.reviews.artifacts.get(task["artifact_ref"])
                await self.reviews.snapshots.current(frozen, cache, validation_only=True)
                files[frozen["file_id"]].append((task, result, frozen))
                results[task["id"]] = result["id"]
            if not results:
                raise BatchConflict("review_no_accepted_results", "No accepted results were selected.", 422)
            planned = [self._plan_file(project, file_id, selected, cache[file_id])
                       for file_id, selected in sorted(files.items())]
            body = {"id": identity, "project_id": project_id, "batch_id": batch_id,
                    "request_fingerprint": request_digest, "actor": actor, "stage": "planned",
                    "files": planned, "results": results, "outputs": {}}
            return self.repository.put("es_review_apply", body)

    def _plan_file(self, project, file_id, selected, file):
        values = {}
        for task, result, _ in selected:
            if result["snapshot_ref"] != task["artifact_ref"]:
                raise BatchConflict("review_result_snapshot_changed", "Accepted result has another task snapshot.")
            for key, value in result["values"].items():
                if key in values and values[key] != value:
                    raise BatchConflict("review_overlapping_results", "Accepted results disagree on the same member.")
                values[key] = value
        settings = self.reviews.agent.project_context.resolve(project)
        entries = [{"key": key, "translation": value} for key, value in sorted(values.items())]
        prepared = EndlessSkyDurableSave(self.reviews.agent.proofreading, project)._prepare(
            file_id, file["target_path"], entries, file["target_revision"], file["source_revision"],
            settings.revision, None, None)
        return {"file_id": file_id, "target_path": str(file["target_path"].resolve()), "file_name": file["file_name"],
                "base_revision": file["target_revision"], "source_revision": file["source_revision"],
                "config_revision": settings.revision, "entries": entries,
                "candidate_revision": prepared["document_revision"],
                "tasks": {task["id"]: task["artifact_ref"] for task, _, _ in selected}}

    def get(self, project_id, plan_id):
        plan = self.repository.get(plan_id, "es_review_apply")
        if plan["project_id"] != project_id:
            raise BatchConflict("review_apply_not_found", "Plan does not belong to this project.", 404)
        return plan

    @staticmethod
    def operation_identity(plan, file):
        return EndlessSkySaveOperations.identity(
            plan["project_id"], file["file_id"], file["base_revision"], file["source_revision"], file["entries"],
            {"config_revision": file["config_revision"], "glossary": None, "declared_retained": None},
            key=plan["id"] + ":" + file["file_id"])[0]

    async def apply(self, project_id, plan_id):
        plan = self.get(project_id, plan_id)
        if plan["stage"] == "rolled_back":
            raise BatchConflict("review_apply_rolled_back", "Create a new application plan after rollback.")
        if plan["stage"] == "rolling_back":
            return await self.rollback(project_id, plan_id)
        project = await self.reviews.agent._project(project_id)
        writer = EndlessSkyDurableSave(self.reviews.agent.proofreading, project)
        with writer.operations.guard():
            plan = self.get(project_id, plan_id)
            self._require_tasks(plan)
            writer.operations.reserve_review(plan_id)
            self.repository.reserve_application(plan)
            plan["stage"] = "applying"
            try:
                allowed = self._owned_updates(plan, writer)
                for file in plan["files"]:
                    identity = self.operation_identity(plan, file)
                    operation = writer.operations.existing(identity)
                    dependency_cache = {}
                    for reference in file["tasks"].values():
                        frozen = self.reviews.artifacts.get(reference)
                        require_dependencies(self.reviews.snapshots.dependencies(frozen), allowed, dependency_cache)
                    if operation is None:
                        cache = {"_dependencies": dependency_cache}
                        for reference in file["tasks"].values():
                            frozen = self.reviews.artifacts.get(reference)
                            await self.reviews.snapshots.current(frozen, cache, allowed, validation_only=True)
                    if file["file_id"] not in plan["outputs"]:
                        result = await writer.save(
                            file["file_id"], file["target_path"], file["entries"], file["base_revision"],
                            file["source_revision"], config_revision=file["config_revision"],
                            idempotency_key=plan["id"] + ":" + file["file_id"], _write_locked=True,
                            _review_plan_id=plan_id)
                        plan["outputs"][file["file_id"]] = result
                        self.repository.put("es_review_apply", plan)
                    writer._check_current(writer.operations.read(identity))
                    writer._verify_effects(writer.operations.read(identity))
                    allowed[file["target_path"]] = file["candidate_revision"]
                    for task_id in file["tasks"]:
                        self.repository.transition(task_id, {"accepted"}, "applied")
                self._verify_dependencies(plan, allowed)
                receipts = EndlessSkyReviewReceipts(self.reviews)
                await receipts.finish(plan)
                plan.update(stage="completed", error=None)
                self.repository.put("es_review_apply", plan)
                await receipts.coverage.refresh_file_statuses(project_id, [file["file_id"] for file in plan["files"]])
                writer.operations.finish_review(plan_id, "completed")
                return plan
            except Exception as exc:
                plan.update(stage="recovery_required", error={"type": type(exc).__name__, "message": str(exc)})
                self.repository.put("es_review_apply", plan)
                raise

    def _require_tasks(self, plan):
        for task_id, result_id in plan["results"].items():
            task = self.repository.task(task_id)
            if task["result_id"] != result_id or task["status"] not in {"accepted", "applied"}:
                raise BatchConflict("review_apply_result_changed", "An accepted result was retracted or replaced.")

    def _owned_updates(self, plan, writer):
        allowed = {}
        for file in plan["files"]:
            operation = writer.operations.existing(self.operation_identity(plan, file))
            if operation and operation["stage"] not in {"rolling_back", "rolled_back"}:
                allowed[file["target_path"]] = file["candidate_revision"]
        return allowed

    def _verify_dependencies(self, plan, allowed):
        cache = {}
        for file in plan["files"]:
            for reference in file["tasks"].values():
                frozen = self.reviews.artifacts.get(reference)
                require_dependencies(self.reviews.snapshots.dependencies(frozen), allowed, cache)

    async def rollback(self, project_id, plan_id):
        plan = self.get(project_id, plan_id)
        project = await self.reviews.agent._project(project_id)
        writer = EndlessSkyDurableSave(self.reviews.agent.proofreading, project)
        with writer.operations.guard():
            if plan["stage"] == "rolled_back":
                intent = writer.operations._review_intent()
                if intent and intent["plan_id"] == plan_id and intent["stage"] not in {"completed", "rolled_back"}:
                    await EndlessSkyReviewReceipts(self.reviews).coverage.refresh_file_statuses(
                        project_id, [file["file_id"] for file in plan["files"]])
                    writer.operations.finish_review(plan_id, "rolled_back")
                return plan
            receipts = EndlessSkyReviewReceipts(self.reviews)
            receipts.require_rollback(plan)
            writer.operations.reserve_review(plan_id, "rolling_back")
            plan["stage"] = "rolling_back"
            self.repository.put("es_review_apply", plan)
            for file in reversed(plan["files"]):
                identity = self.operation_identity(plan, file)
                operation = writer.operations.existing(identity)
                if operation:
                    if operation["stage"] not in {"verified", "rolling_back", "rolled_back"}:
                        await writer._execute(operation)
                    await writer.rollback(identity, _write_locked=True)
                for task_id in file["tasks"]:
                    task = self.repository.task(task_id)
                    if task["status"] == "applied":
                        self.repository.transition(task_id, {"applied"}, "accepted")
            plan["stage"] = "rolled_back"
            receipts.restore(plan)
            self.repository.release_application(plan)
            self.repository.put("es_review_apply", plan)
            await receipts.coverage.refresh_file_statuses(project_id, [file["file_id"] for file in plan["files"]])
            writer.operations.finish_review(plan_id, "rolled_back")
            return plan
