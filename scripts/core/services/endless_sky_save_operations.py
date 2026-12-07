"""Durable local operations and OS-released project write exclusion."""
from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path

from scripts.core.game_adapters.workflow_bridge import atomic_write
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError


def digest_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def payload_digest(value) -> str:
    return digest_bytes(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":")).encode("utf-8"))


class EndlessSkySaveOperations:
    def __init__(self, project):
        self.project = project
        self.root = Path(project["source_path"]).resolve() / ".remis_es_operations"

    @contextmanager
    def guard(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / "write.lock").open("a+b") as stream:
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            try:
                self._lock(stream)
            except (OSError, BlockingIOError) as exc:
                raise EndlessSkyAgentError("es_project_busy", "Another ES write operation owns this project.",
                                          status_code=409) from exc
            try:
                yield
            finally:
                self._unlock(stream)

    @staticmethod
    def _lock(stream):
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    @staticmethod
    def _unlock(stream):
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    def _path(self, operation_id):
        if not re.fullmatch(r"es_save_[0-9a-f]{64}", operation_id):
            raise EndlessSkyAgentError("es_operation_not_found", "Invalid save operation identity.", status_code=404)
        return self.root / (operation_id + ".json")

    def read(self, operation_id):
        path = self._path(operation_id)
        if not path.exists():
            raise EndlessSkyAgentError("es_operation_not_found", "Save operation does not exist.", status_code=404)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or payload.get("schema_version") not in {1, 2}:
                raise ValueError("Unsupported save operation schema.")
            if payload.get("stage") not in {"prepared", "file_committed", "archive_committed",
                                             "metadata_committed", "verified", "rolling_back", "rolled_back"}:
                raise ValueError("Unsupported save operation stage.")
            if payload["project_id"] != self.project["project_id"] or payload["operation_id"] != operation_id:
                raise ValueError("Operation identity mismatch.")
            return payload
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise EndlessSkyAgentError("es_operation_unreadable", "Save operation journal is invalid.",
                                      status_code=409) from exc

    def write(self, operation, stage=None):
        operation["schema_version"] = 2
        if stage is not None:
            operation["stage"] = stage
        atomic_write(self._path(operation["operation_id"]), json.dumps(operation, ensure_ascii=False, indent=2))

    def existing(self, operation_id):
        return self.read(operation_id) if self._path(operation_id).exists() else None

    def require_available(self, operation_id, review_plan_id=None):
        review = self._review_intent()
        if (review and review["stage"] not in {"completed", "rolled_back"}
                and review["plan_id"] != review_plan_id):
            raise EndlessSkyAgentError("es_review_recovery_required", "Recover the unfinished review application first.",
                                      status_code=409, extra={"plan_id": review["plan_id"]})
        path = self.root / "active.json"
        if not path.exists():
            return
        active_id = json.loads(path.read_text(encoding="utf-8"))["operation_id"]
        if active_id == operation_id:
            return
        active = self.existing(active_id)
        if active is None or active["stage"] not in {"verified", "rolled_back"}:
            raise EndlessSkyAgentError("es_save_recovery_required", "Recover the unfinished project save first.",
                                      status_code=409, extra={"operation_id": active_id})

    def activate(self, operation_id):
        atomic_write(self.root / "active.json", json.dumps({"operation_id": operation_id}))

    def _review_intent(self):
        path = self.root / "review_active.json"
        if not path.exists():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or not value.get("plan_id") or value.get("stage") not in {
                    "applying", "rolling_back", "completed", "rolled_back"}:
                raise ValueError("Invalid review application intent.")
            return value
        except (OSError, ValueError) as exc:
            raise EndlessSkyAgentError("es_operation_unreadable", "Review application intent is unreadable.",
                                      status_code=409) from exc

    def reserve_review(self, plan_id, stage="applying"):
        review = self._review_intent()
        if review and review["stage"] not in {"completed", "rolled_back"} and review["plan_id"] != plan_id:
            raise EndlessSkyAgentError("es_review_recovery_required", "Another review application requires recovery.",
                                      status_code=409, extra={"plan_id": review["plan_id"]})
        active_path = self.root / "active.json"
        if active_path.exists():
            active = json.loads(active_path.read_text(encoding="utf-8"))["operation_id"]
            operation = self.existing(active)
            if (operation and operation["stage"] not in {"verified", "rolled_back"}
                    and operation.get("review_plan_id") != plan_id):
                raise EndlessSkyAgentError("es_save_recovery_required", "Recover the unfinished save first.",
                                          status_code=409, extra={"operation_id": active})
        atomic_write(self.root / "review_active.json", json.dumps({"plan_id": plan_id, "stage": stage}))

    def finish_review(self, plan_id, stage):
        review = self._review_intent()
        if review and review["plan_id"] != plan_id and review["stage"] not in {"completed", "rolled_back"}:
            raise EndlessSkyAgentError("es_project_busy", "Another review application owns the project.", status_code=409)
        atomic_write(self.root / "review_active.json", json.dumps({"plan_id": plan_id, "stage": stage}))

    @staticmethod
    def identity(project_id, file_id, base_revision, source_revision, entries, config_revision="", key=""):
        request = {"project_id": project_id, "file_id": file_id, "base_revision": base_revision,
                   "source_revision": source_revision, "entries": entries, "config_revision": config_revision}
        fingerprint = payload_digest(request)
        identity = payload_digest([project_id, key]) if key else fingerprint
        return "es_save_" + identity, fingerprint

    @staticmethod
    def projection(operation):
        return {name: operation.get(name) for name in (
            "operation_id", "project_id", "file_id", "stage", "document_revision", "error", "result")}
