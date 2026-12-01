"""Atomic lease and review transitions for the local translation queue."""
import json
import time
from contextlib import contextmanager
from uuid import uuid4

from .batch_repository import BatchConflict, BatchRepository


class AutonomousTranslationRepository(BatchRepository):
    # This ledger is stored separately from provider Batch jobs. Its records use
    # the same kind so the existing recoverable output writer can process them.
    def create(self, batch):
        with self.transaction() as db:
            row = db.execute("SELECT body FROM batch_records WHERE id=?", (batch["id"],)).fetchone()
            if row:
                existing = json.loads(row[0])
                if existing["request_fingerprint"] != batch["request_fingerprint"]:
                    raise BatchConflict("idempotency_conflict", "This key already belongs to a different translation batch.")
                return
            self._put(db, "job", batch)

    @contextmanager
    def edit(self, batch_id):
        with self.transaction() as db:
            row = db.execute("SELECT body FROM batch_records WHERE id=? AND kind='job'", (batch_id,)).fetchone()
            if not row:
                raise BatchConflict("translation_batch_not_found", "Translation batch not found.", 404)
            batch = json.loads(row[0])
            yield batch
            self._put(db, "job", batch)

    def claim(self, batch_id, worker_id, lease_seconds=900):
        with self.edit(batch_id) as batch:
            if batch["accepted_result_ids"]:
                return None
            now = time.time()
            available = None
            for task in batch["tasks"].values():
                if task["status"] != "pending":
                    continue
                if task.get("lease_expires_at", 0) <= now:
                    available = available or task
                elif task["worker_id"] == worker_id:
                    task["lease_expires_at"] = now + lease_seconds
                    return task
            if available is not None:
                available.update(worker_id=worker_id, lease_id=uuid4().hex, lease_expires_at=now + lease_seconds)
            return available

    def submit(self, batch_id, file_id, lease_id, artifact, reason, *, conflict_code=None):
        with self.edit(batch_id) as batch:
            task = batch["tasks"].get(file_id)
            if not task:
                raise BatchConflict("translation_task_not_found", "Translation task not found.", 404)
            if task["status"] != "pending":
                if (task.get("lease_id"), task.get("artifact"), task.get("defer_reason")) == (lease_id, artifact, reason):
                    return task
                raise BatchConflict("translation_result_conflict", "This task already has a recorded result.")
            if task.get("lease_id") != lease_id or task["lease_expires_at"] <= time.time():
                raise BatchConflict("translation_lease_expired", "Claim a current lease before submitting.")
            status = "conflict" if conflict_code else ("submitted" if artifact else "deferred")
            task.update(status=status, result_id=uuid4().hex, artifact=artifact, defer_reason=reason,
                        conflict_code=conflict_code)
            return task

    def accept(self, batch_id, result_ids):
        with self.edit(batch_id) as batch:
            accepted = batch["accepted_result_ids"]
            requested = sorted(set(result_ids))
            if accepted == requested and len(requested) == len(result_ids):
                return batch
            if accepted:
                raise BatchConflict("translation_batch_accepted", "The accepted results are already frozen.")
            if any(task["status"] == "pending" for task in batch["tasks"].values()):
                raise BatchConflict("translation_batch_pending", "Submit or defer every task before accepting results.")
            submitted = {task["result_id"] for task in batch["tasks"].values() if task["status"] == "submitted"}
            if len(requested) != len(result_ids) or not set(requested).issubset(submitted):
                raise BatchConflict("translation_result_selection", "Approve unique result IDs from the submitted results.")
            batch["accepted_result_ids"] = requested
            return batch
