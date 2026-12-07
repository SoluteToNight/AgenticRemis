"""Publish verified review coverage only after a complete application."""
from scripts.core.batch_repository import BatchConflict
from scripts.core.services.endless_sky_review_coverage import EndlessSkyReviewCoverage
from scripts.core.services.endless_sky_save_operations import digest_bytes


class EndlessSkyReviewReceipts:
    def __init__(self, reviews):
        self.reviews = reviews
        self.coverage = EndlessSkyReviewCoverage(reviews.agent, reviews.repository.path.parent)
        self.repository = self.coverage.repository

    async def finish(self, plan):
        cache, receipts = {}, []
        settings = None
        allowed = {file["target_path"]: file["candidate_revision"] for file in plan["files"]}
        for planned in plan["files"]:
            file = await self.reviews.snapshots.file(plan["project_id"], planned["file_id"], cache)
            if settings is None:
                settings = self.reviews.agent.project_context.resolve(file["project"])
            if (file["source_revision"] != planned["source_revision"] or file["target_revision"] != planned["candidate_revision"]
                    or settings.revision != planned["config_revision"]):
                raise BatchConflict("review_receipt_stale", "Application changed before its review receipt was verified.")
            for task_id, reference in planned["tasks"].items():
                frozen = self.reviews.artifacts.get(reference)
                unit = file["units"].get(frozen["unit"]["unit_id"])
                result = self.repository.result(plan["results"][task_id])
                if unit is None or {member["key"]: member["target"] for member in unit["members"]} != result["values"]:
                    raise BatchConflict("review_receipt_members_changed", "Applied members differ from the accepted review result.")
                dependencies = [{**dependency, "hash": allowed.get(dependency["path"], dependency["hash"])
                                 if dependency["role"] == "target" else dependency["hash"]}
                                for dependency in self.reviews.snapshots.dependencies(frozen)]
                receipt = {"project_id": plan["project_id"], "unit_id": unit["unit_id"], "file_id": planned["file_id"],
                           "task_id": task_id, "result_id": result["id"], "plan_id": plan["id"],
                           "reviewer": result["reviewer"], "reason": result["reason"],
                           "file_name": file["file_name"], "locale": file["language"], "reviewed_at": result["created_at"],
                           "source_revision": file["source_revision"], "config_revision": settings.revision,
                           "unit_ref": self.reviews.artifacts.put(unit),
                           "dependency_ref": self.reviews.artifacts.put(dependencies),
                           "input_snapshot_ref": reference,
                           "operation_id": plan["outputs"][planned["file_id"]]["operation_id"]}
                receipt_ref = self.reviews.artifacts.put(receipt)
                receipts.append({**receipt, "receipt_ref": receipt_ref, "examples": self._examples(receipt, unit, receipt_ref),
                                 "sources": {member["key"]: digest_bytes(member["source"].encode("utf-8")) for member in unit["members"]}})
        if "coverage_before" not in plan:
            current = self.repository.coverage(plan["project_id"])
            requirements = self.repository.requirements(plan["project_id"])
            plan["coverage_before"] = {receipt["unit_id"]: current.get(receipt["unit_id"]) for receipt in receipts}
            keys = {key for receipt in receipts for key in receipt["sources"]}
            plan["requirements_before"] = {key: value for key, value in requirements.items() if key in keys}
            self.repository.put("es_review_apply", plan)
        self.repository.finish(plan["project_id"], plan["id"], receipts, plan["coverage_before"])
        plan["receipts"] = {receipt["unit_id"]: receipt["receipt_ref"] for receipt in receipts}

    def require_rollback(self, plan):
        self.repository.require_rollback_owner(plan["project_id"], plan["id"], plan.get("coverage_before", {}))

    def restore(self, plan):
        examples = []
        for before in plan.get("coverage_before", {}).values():
            if before:
                receipt = self.reviews.artifacts.get(before["receipt_ref"])
                unit = self.reviews.artifacts.get(receipt["unit_ref"])
                examples.extend(self._examples(receipt, unit, before["receipt_ref"]))
        self.repository.restore(plan["project_id"], plan["id"], plan.get("coverage_before", {}),
                                plan.get("requirements_before", {}), examples)

    @staticmethod
    def _examples(receipt, unit, reference):
        return [{"project_id": receipt["project_id"], "member_key": member["key"], "unit_id": unit["unit_id"],
                 "file_id": receipt["file_id"], "file_name": unit["file_name"], "source": member["source"],
                 "target": member["target"], "field_role": member["field_role"], "locale": receipt.get("locale", "zh-CN"),
                 "reviewed_at": receipt.get("reviewed_at", 0), "receipt_ref": reference} for member in unit["members"]]
