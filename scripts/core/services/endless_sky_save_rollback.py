"""Scoped before/after evidence and conflict-safe rollback for an ES save."""
from __future__ import annotations

import base64
import json
from pathlib import Path

from scripts.core.game_adapters.output_records import output_record, note_manifest_write
from scripts.core.game_adapters.workflow_bridge import MANIFEST, atomic_write
from scripts.core.services.endless_sky_align_service import load_source_state, write_source_state
from scripts.core.services.endless_sky_save_operations import digest_bytes
from scripts.core.services.endless_sky_scan_service import EndlessSkyScanService
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError
from scripts.utils.validation_logger import ValidationLogger


class EndlessSkySaveRollback:
    def __init__(self, owner):
        self.owner = owner
        self.project = owner.project
        self.archive = owner.proofreading.archive_manager

    def capture(self, target, file_name, entries, language, binding):
        keys = {item["key"] for item in entries}
        archived = self.owner.archive_binding.values(binding)
        if set(archived) != keys:
            raise ValueError("Archive lacks rollback evidence for a submitted entry.")
        _, record = output_record(target)
        manifest = {item["key"]: item.get("needs_review", False)
                    for item in record.get("entries", []) if item["key"] in keys}
        state = load_source_state(self.project["source_path"]).get("files", {}).get(file_name, {})
        provenance = {key: {"present": key in state, "value": state.get(key)} for key in keys}
        issues = self._issues()
        scoped = sorted((item for item in issues if item.get("file_name") == file_name),
                        key=EndlessSkyScanService._record_sort_key)
        return {"archive": archived, "manifest": manifest, "provenance": provenance,
                "issues": scoped}

    def _issues(self):
        return EndlessSkyScanService._load_sidecar(
            Path(self.project["source_path"]) / ValidationLogger.FILENAME)

    def _restore_metadata(self, operation):
        before = operation["rollback_before"]
        target = Path(operation["target_path"])
        root, _ = output_record(target)
        if root is None:
            raise ValueError("Translation manifest is missing.")
        path = root / MANIFEST
        manifest = json.loads(path.read_text(encoding="utf-8"))
        record = manifest["files"][target.relative_to(root).as_posix()]
        for item in record.get("entries", []):
            if item["key"] in before["manifest"]:
                item["needs_review"] = before["manifest"][item["key"]]
        atomic_write(path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        note_manifest_write(path, manifest)
        state = load_source_state(self.project["source_path"]).get("files", {})
        values = state.setdefault(operation["archive_file"], {})
        for key, entry in before["provenance"].items():
            if entry["present"]:
                values[key] = entry["value"]
            else:
                values.pop(key, None)
        write_source_state(self.project["source_path"], state)
        issues = [item for item in self._issues() if item.get("file_name") != operation["archive_file"]]
        issues.extend(before["issues"])
        issues.sort(key=EndlessSkyScanService._record_sort_key)
        atomic_write(Path(self.project["source_path"]) / ValidationLogger.FILENAME,
                     json.dumps(issues, ensure_ascii=False, indent=2))

    async def rollback(self, operation):
        if operation["stage"] == "rolled_back":
            return {"status": "rolled_back", "operation_id": operation["operation_id"]}
        if operation["stage"] not in {"verified", "rolling_back"}:
            raise EndlessSkyAgentError("es_rollback_requires_recovery", "Recover and verify the save before rollback.",
                                      status_code=409)
        original = base64.b64decode(operation["before_bytes"], validate=True)
        if digest_bytes(original) != operation["base_revision"]:
            raise ValueError("Rollback backup integrity failed.")
        target = Path(operation["target_path"])
        before = operation["rollback_before"]
        after = operation["rollback_after"]
        actual_hash = digest_bytes(target.read_bytes())
        allowed = {operation["document_revision"]}
        if operation["stage"] == "rolling_back":
            allowed.add(operation["base_revision"])
        if actual_hash not in allowed:
            raise ValueError("Rollback target has an unrelated edit.")
        if digest_bytes(Path(operation["source_path"]).read_bytes()) != operation["source_revision"]:
            raise ValueError("Rollback source changed.")
        current = self.capture(target, operation["archive_file"], operation["entries"], operation["language"], operation["archive_binding"])
        for component, value in current.items():
            accepted = [after[component]]
            if operation["stage"] == "rolling_back":
                accepted.append(before[component])
            if value not in accepted:
                raise ValueError("Rollback evidence changed: " + component)
        self.owner.operations.write(operation, "rolling_back")
        self.owner.operations.activate(operation["operation_id"])
        entries = [{"key": key, "translation": value} for key, value in before["archive"].items()]
        count = self.archive.update_translations(self.project["name"], operation["archive_file"], entries,
                                                  operation["language"], project_id=self.project["project_id"],
                                                  version_id=operation["archive_binding"]["version_id"],
                                                  expected_sources=operation["archive_binding"]["sources"],
                                                  expected_values=after["archive"])
        if count != len(entries):
            raise ValueError("Rollback archive update was incomplete.")
        self._restore_metadata(operation)
        atomic_write(target, original.decode("utf-8"))
        await self.owner.proofreading.project_manager.update_file_status_with_kanban_sync(
            self.project["project_id"], operation["file_id"], operation["file_status_before"])
        if digest_bytes(target.read_bytes()) != operation["base_revision"]:
            raise ValueError("Rollback file verification failed.")
        current = self.capture(target, operation["archive_file"], operation["entries"], operation["language"], operation["archive_binding"])
        if current != before:
            raise ValueError("Rollback metadata verification failed.")
        self.owner.operations.write(operation, "rolled_back")
        return {"status": "rolled_back", "operation_id": operation["operation_id"]}
