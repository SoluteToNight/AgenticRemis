"""Provider-free translation with indexed source context and managed outputs."""
from .agent_autonomous_translation_repository import AutonomousTranslationRepository
from .batch_apply_archive import before_values
from .batch_apply_service import BatchApplyService
from .batch_artifacts import fingerprint
from .batch_repository import BatchConflict
from .batch_sources import freeze_sources, language_configuration, require_current_sources
from .game_adapters.registry import get_adapter
from .services.game_language_policy import validate_target_language_codes


class AutonomousTranslationService:
    def __init__(self, repository: AutonomousTranslationRepository, artifacts, manager, archive, output_root, guard):
        self.repository, self.artifacts, self.manager, self.archive = repository, artifacts, manager, archive
        self.output = BatchApplyService(repository, artifacts, manager, archive, output_root, guard)

    async def files(self, project_id, offset, limit):
        if not await self.manager.get_project(project_id):
            raise BatchConflict("project_not_found", "Project not found.", 404)
        files = [item for item in await self.manager.get_project_files(project_id)
                 if item.get("file_type", "source") == "source"]
        files.sort(key=lambda item: item["file_path"])
        return {"project_id": project_id, "total": len(files),
                "items": [{"file_id": item["file_id"], "path": item["file_path"]}
                          for item in files[offset:offset + limit]],
                "next_offset": offset + limit if offset + limit < len(files) else None}

    async def create(self, request):
        batch_id = "translation_" + fingerprint([request.project_id, request.idempotency_key])[:32]
        request_fingerprint = fingerprint(request.model_dump())
        try:
            existing = self.repository.get(batch_id, "job")
        except BatchConflict as exc:
            if exc.status != 404:
                raise
        else:
            if existing["request_fingerprint"] != request_fingerprint:
                raise BatchConflict("idempotency_conflict", "This key already belongs to a different translation batch.")
            return self.status(batch_id)
        snapshot = await freeze_sources(self.manager, request, preserve_resource_metadata=True)
        locale = language_configuration(request.target_locale, request.game_language_slot)["code"]
        try:
            validate_target_language_codes(snapshot["game_id"], [locale])
        except ValueError as exc:
            raise BatchConflict("unsupported_locale", str(exc), 400) from exc
        if locale == snapshot["source_locale"]:
            raise BatchConflict("translation_locale_conflict", "Source and target locales must differ.", 400)
        selected = [file for file in snapshot["files"] if file["selected"]]
        if any(not 0 < len(file["entries"]) <= 20000 for file in selected):
            raise BatchConflict("translation_file_size", "Each selected file needs 1 to 20,000 eligible entries.", 400)
        snapshot["current_targets"] = before_values(self.archive, snapshot, request.file_ids, locale)
        tasks = {file["file_id"]: {"file_id": file["file_id"], "relative_path": file["relative_path"],
                                  "entry_count": len(file["entries"]), "status": "pending"} for file in selected}
        self.repository.create({
            "id": batch_id, "project_id": snapshot["project_id"], "request_fingerprint": request_fingerprint,
            "game_id": snapshot["game_id"], "source_locale": snapshot["source_locale"],
            "source_artifact": self.artifacts.put(snapshot), "target_locale": locale,
            "game_language_slot": request.game_language_slot, "instructions": request.instructions,
            "tasks": tasks, "accepted_result_ids": [], "apply_status": "not_applied",
        })
        return self.status(batch_id)

    def status(self, batch_id):
        batch = self.repository.get(batch_id, "job")
        private_fields = {"tasks", "source_artifact", "collection_artifact", "request_fingerprint"}
        data = {key: value for key, value in batch.items() if key not in private_fields}
        data["tasks"] = [{key: value for key, value in task.items() if key not in ("lease_id", "artifact")}
                         for task in batch["tasks"].values()]
        data["provider_calls"] = 0
        if batch["apply_status"] == "applied":
            data["allowed_actions"] = []
        elif batch["apply_status"] in ("in_progress", "recovery_required"):
            data["allowed_actions"] = ["apply"]
        elif batch["accepted_result_ids"]:
            data["allowed_actions"] = ["plan_apply", "apply"]
        elif any(task["status"] == "pending" for task in batch["tasks"].values()):
            data["allowed_actions"] = ["claim", "read_context", "submit"]
        else:
            data["allowed_actions"] = ["inspect_results", "accept"] if any(
                task["status"] == "submitted" for task in batch["tasks"].values()
            ) else []
        return data

    def claim(self, batch_id, request):
        return {"batch_id": batch_id, "task": self.repository.claim(batch_id, request.worker_id)}

    def _file(self, batch_id, file_id):
        batch = self.repository.get(batch_id, "job")
        snapshot = self.artifacts.get(batch["source_artifact"])
        file = next((item for item in snapshot["files"] if item["file_id"] == file_id), None)
        if file is None:
            raise BatchConflict("translation_task_not_found", "Source file does not belong to this snapshot.", 404)
        return batch, snapshot, file

    def context(self, batch_id, file_id, offset, limit, view):
        batch, snapshot, file = self._file(batch_id, file_id)
        if view == "source":
            rows = file["content"].splitlines(keepends=True)
        else:
            rows = file["entries"]
        page = rows[offset:offset + limit]
        if view == "entries":
            page = [{**entry, "current_target": snapshot["current_targets"].get(entry["id"])} for entry in page]
        return {"batch_id": batch_id, "file_id": file_id, "relative_path": file["relative_path"],
                "source_revision": file["sha256"], "source_locale": batch["source_locale"],
                "target_locale": batch["target_locale"], "instructions": batch["instructions"],
                "view": view, "items": page, "total": len(rows),
                "next_offset": offset + len(page) if offset + len(page) < len(rows) else None}

    async def submit(self, batch_id, file_id, request):
        batch, snapshot, file = self._file(batch_id, file_id)
        if file_id not in batch["tasks"]:
            raise BatchConflict("translation_task_not_found", "This file was not selected for translation.", 404)
        reason = request.defer_reason.strip()
        values = request.translations
        if request.member_patch:
            values = merge_member_patch(snapshot, file, request.member_patch)
        artifact = fingerprint(values) if values else None
        task = batch["tasks"][file_id]
        conflict_code = None
        if task["status"] == "pending" and artifact is not None:
            validate_translations(snapshot, file, values)
            try:
                await require_current_sources(self.manager, snapshot)
            except BatchConflict as exc:
                if exc.code != "source_revision_conflict":
                    raise
                conflict_code = exc.code
            self.artifacts.put(values)
        result = self.repository.submit(batch_id, file_id, request.lease_id, artifact, reason,
                                        conflict_code=conflict_code)
        return {"file_id": file_id, "result_id": result["result_id"], "status": result["status"],
                "conflict_code": result.get("conflict_code")}

    def result(self, batch_id, file_id, offset, limit):
        batch, _, file = self._file(batch_id, file_id)
        task = batch["tasks"].get(file_id)
        if not task or task["status"] == "pending":
            raise BatchConflict("translation_result_not_found", "The task has no submitted result.", 404)
        values = self.artifacts.get(task["artifact"]) if task["artifact"] else {}
        entries = file["entries"][offset:offset + limit] if values else []
        return {"file_id": file_id, "result_id": task["result_id"], "status": task["status"],
                "defer_reason": task["defer_reason"], "conflict_code": task.get("conflict_code"),
                "entries": [{"id": entry["id"], "key": entry["key"], "source": entry["source"],
                             "translation": values[entry["id"]]} for entry in entries],
                "next_offset": offset + len(entries) if entries and offset + len(entries) < len(values) else None}

    async def accept(self, batch_id, request):
        if not request.approved:
            raise BatchConflict("approval_required", "Explicit approval is required to accept these results.")
        batch = self.repository.get(batch_id, "job")
        await require_current_sources(self.manager, self.artifacts.get(batch["source_artifact"]))
        self.repository.accept(batch_id, request.result_ids)
        return self.status(batch_id)

    async def plan_apply(self, batch_id):
        batch = self.repository.get(batch_id, "job")
        if not batch["accepted_result_ids"]:
            raise BatchConflict("translation_acceptance_required", "Accept the submitted results before planning output.")
        if batch.get("apply_plan_id"):
            plan = self.repository.get(batch["apply_plan_id"], "apply")
        else:
            snapshot = self.artifacts.get(batch["source_artifact"])
            accepted = set(batch["accepted_result_ids"])
            selected = [task for task in batch["tasks"].values() if task.get("result_id") in accepted]
            translations = {}
            for task in selected:
                translations.update(self.artifacts.get(task["artifact"]))
            collection = {"translations": translations, "complete_file_ids": [task["file_id"] for task in selected]}
            plan = await self.output.plan(
                {**batch, "collection_artifact": self.artifacts.put(collection)},
                {"id": batch_id, "source_artifact": batch["source_artifact"],
                 "fingerprint": fingerprint([batch_id, batch["accepted_result_ids"]]),
                 "settings": {"target_locale": batch["target_locale"], "game_language_slot": batch["game_language_slot"]}},
                snapshot, collection,
            )
            expected_targets = {entry_id: snapshot["current_targets"][entry_id] for entry_id in translations}
            if plan["archive_before"] != expected_targets:
                raise BatchConflict("archive_revision_conflict", "Archived translations changed since the tasks were frozen.")
        return {key: plan[key] for key in ("id", "file_ids", "file_hashes", "target_locale", "final_parent", "stage")}

    async def apply(self, batch_id, request):
        batch = self.repository.get(batch_id, "job")
        plan = await self.plan_apply(batch_id)
        if plan["id"] != request.apply_plan_id:
            raise BatchConflict("apply_plan_mismatch", "Use the application preview for this batch.")
        await self.output.apply(batch, self.repository.get(plan["id"], "apply"), request.approved)
        return self.status(batch_id)


def validate_translations(snapshot, file, values):
    from scripts.app_settings import GAME_PROFILES_BY_ID

    adapter = get_adapter(GAME_PROFILES_BY_ID[snapshot["game_id"]])
    if set(values) != {entry["id"] for entry in file["entries"]}:
        raise BatchConflict("translation_entry_selection", "Submit exactly the frozen entry IDs for this file.", 422)
    for entry in file["entries"]:
        value = values[entry["id"]]
        if not value.strip() or any(issue.severity == "error" for issue in adapter.validate(entry["source"], value)):
            raise BatchConflict("translation_invalid", f"Empty or invalid translation for entry {entry['id']}.", 422)


def merge_member_patch(snapshot, file, patch):
    expected = {entry["id"] for entry in file["entries"]}
    if not patch.keys() <= expected:
        raise BatchConflict("translation_entry_selection", "Member patches must use frozen entry IDs.", 422)
    retained = {key: snapshot["current_targets"].get(key) for key in expected - patch.keys()}
    if any(value is None or not value.strip() for value in retained.values()):
        raise BatchConflict("translation_missing_baseline",
                            "Entries without a frozen archived translation require a new translation.", 422)
    return {**retained, **patch}
