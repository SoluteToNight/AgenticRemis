"""Transactional external-review queues over Remis's existing batch ledger."""
from __future__ import annotations

import json
import time
import uuid

from scripts.core.batch_artifacts import fingerprint
from scripts.core.batch_repository import BatchRepository, BatchConflict, encode


class EndlessSkyReviewRepository(BatchRepository):
    def create_batch(self, project_id, request_key, payload, tasks):
        batch_id = "es_batch_" + fingerprint([project_id, request_key])
        digest = fingerprint(payload)
        body = {**payload, "id": batch_id, "project_id": project_id,
                "fingerprint": digest, "status": "active", "created_at": time.time()}
        with self.transaction() as connection:
            row = connection.execute("SELECT body FROM batch_records WHERE id=? AND kind='es_review_batch'",
                                     (batch_id,)).fetchone()
            if row:
                prior = json.loads(row[0])
                if prior["fingerprint"] != digest:
                    raise BatchConflict("review_batch_idempotency_conflict", "Batch key has another frozen scope.")
                return prior
            self._put(connection, "es_review_batch", body)
            for task in tasks:
                connection.execute(
                    "INSERT INTO es_review_tasks(id,project_id,batch_id,unit_id,artifact_ref,status) "
                    "VALUES(?,?,?,?,?,'pending')", ("es_task_" + fingerprint([batch_id, task["unit_id"]]),
                                                   project_id, batch_id, task["unit_id"], task["artifact_ref"]))
        return body

    def tasks(self, batch_id, *, offset=0, limit=100):
        with self.transaction() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM es_review_tasks WHERE batch_id=? ORDER BY id LIMIT ? OFFSET ?",
                (batch_id, max(1, min(limit, 500)), max(0, offset)))]

    def task(self, task_id):
        with self.read_connection() as connection:
            row = connection.execute("SELECT * FROM es_review_tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise BatchConflict("review_task_not_found", "Review task does not exist.", 404)
            return dict(row)

    def counts(self, batch_id):
        with self.transaction() as connection:
            return dict(connection.execute("SELECT status,count(*) FROM es_review_tasks WHERE batch_id=? GROUP BY status",
                                           (batch_id,)).fetchall())

    def claim(self, batch_id, reviewer, session_id, lease_seconds=900, *, now=None):
        now = time.time() if now is None else now
        deadline = now + max(30, min(lease_seconds, 3600))
        with self.transaction() as connection:
            self._expire(connection, batch_id, now)
            row = connection.execute(
                "SELECT * FROM es_review_tasks WHERE batch_id=? AND session_id=? AND status='leased'",
                (batch_id, session_id)).fetchone()
            if row and row["reviewer"] != reviewer:
                raise BatchConflict("review_session_conflict", "Session belongs to another reviewer.")
            if not row:
                row = connection.execute(
                    "SELECT * FROM es_review_tasks WHERE batch_id=? AND status='pending' ORDER BY id LIMIT 1",
                    (batch_id,)).fetchone()
                if row:
                    connection.execute(
                        "UPDATE es_review_tasks SET status='leased',reviewer=?,session_id=?,attempt=attempt+1,lease_until=? WHERE id=?",
                        (reviewer, session_id, deadline, row["id"]))
            if row:
                return dict(connection.execute("SELECT * FROM es_review_tasks WHERE id=?", (row["id"],)).fetchone())
        return None

    @staticmethod
    def _expire(connection, batch_id, now):
        cursor = connection.execute(
            "UPDATE es_review_tasks SET status='pending',session_id=NULL,reviewer=NULL,lease_until=NULL "
            "WHERE batch_id=? AND status='leased' AND lease_until<=?", (batch_id, now))
        return cursor.rowcount

    def reclaim(self, batch_id, *, now=None):
        with self.transaction() as connection:
            return self._expire(connection, batch_id, time.time() if now is None else now)

    @staticmethod
    def _lease(connection, task_id, reviewer, session_id, attempt, now):
        row = connection.execute("SELECT * FROM es_review_tasks WHERE id=?", (task_id,)).fetchone()
        if (not row or row["status"] != "leased" or row["reviewer"] != reviewer
                or row["session_id"] != session_id or row["attempt"] != attempt or row["lease_until"] <= now):
            raise BatchConflict("review_lease_invalid", "Lease expired or another attempt owns this task.")
        return row

    def heartbeat(self, task_id, reviewer, session_id, attempt, lease_seconds=900, *, now=None):
        now = time.time() if now is None else now
        with self.transaction() as connection:
            self._lease(connection, task_id, reviewer, session_id, attempt, now)
            deadline = now + max(30, min(lease_seconds, 3600))
            connection.execute("UPDATE es_review_tasks SET lease_until=? WHERE id=?", (deadline, task_id))
        return {"task_id": task_id, "attempt": attempt, "lease_until": deadline}

    def submit(self, task_id, reviewer, session_id, attempt, payload, key, *, now=None):
        if not key or payload.get("action") not in {"accept_current", "set_translation", "defer", "flag_conflict"}:
            raise BatchConflict("invalid_review_result", "Provide an action and a stable result idempotency key.", 400)
        now = time.time() if now is None else now
        digest = fingerprint([task_id, reviewer, session_id, attempt, payload])
        with self.transaction() as connection:
            task = connection.execute("SELECT * FROM es_review_tasks WHERE id=?", (task_id,)).fetchone()
            if not task:
                raise BatchConflict("review_task_not_found", "Review task does not exist.", 404)
            previous = connection.execute(
                "SELECT payload_hash,body FROM es_review_results WHERE project_id=? AND idempotency_key=?",
                (task["project_id"], key)).fetchone()
            if previous:
                if previous[0] != digest:
                    raise BatchConflict("review_result_idempotency_conflict", "Result key has another payload.")
                return json.loads(previous[1])
            self._lease(connection, task_id, reviewer, session_id, attempt, now)
            result = {**payload, "id": "es_result_" + uuid.uuid4().hex, "task_id": task_id,
                      "project_id": task["project_id"], "reviewer": reviewer, "session_id": session_id,
                      "attempt": attempt, "created_at": now}
            connection.execute("INSERT INTO es_review_results VALUES(?,?,?,?,?,?,?,?)",
                               (result["id"], task["project_id"], task_id, attempt, payload["action"], digest, key, encode(result)))
            status = "conflict" if payload.get("stale") else {
                "defer": "deferred", "flag_conflict": "conflict"}.get(payload["action"], "submitted")
            connection.execute("UPDATE es_review_tasks SET status=?,result_id=?,lease_until=NULL WHERE id=?",
                               (status, result["id"], task_id))
        return result

    def result(self, result_id):
        with self.transaction() as connection:
            row = connection.execute("SELECT body FROM es_review_results WHERE id=?", (result_id,)).fetchone()
            if not row:
                raise BatchConflict("review_result_not_found", "Review result does not exist.", 404)
            return json.loads(row[0])

    def find_result(self, project_id, key):
        with self.transaction() as connection:
            row = connection.execute("SELECT body FROM es_review_results WHERE project_id=? AND idempotency_key=?",
                                     (project_id, key)).fetchone()
        return json.loads(row[0]) if row else None

    def history(self, task_id, offset=0, limit=100):
        with self.transaction() as connection:
            results = connection.execute("SELECT body FROM es_review_results WHERE task_id=? ORDER BY rowid LIMIT ? OFFSET ?",
                                         (task_id, limit, offset)).fetchall()
            events = connection.execute("SELECT body FROM batch_records WHERE kind='es_review_retraction' "
                                        "AND json_extract(body,'$.task_id')=? ORDER BY updated LIMIT ? OFFSET ?",
                                        (task_id, limit, offset)).fetchall()
        return {"results": [json.loads(row[0]) for row in results],
                "retractions": [json.loads(row[0]) for row in events], "offset": offset, "limit": limit}

    def all_tasks(self, batch_id, statuses=None):
        with self.transaction() as connection:
            rows = connection.execute("SELECT * FROM es_review_tasks WHERE batch_id=? ORDER BY id", (batch_id,))
            return [dict(row) for row in rows if statuses is None or row["status"] in statuses]

    def retract(self, task_id, reason, actor):
        with self.transaction() as connection:
            row = connection.execute("SELECT * FROM es_review_tasks WHERE id=?", (task_id,)).fetchone()
            if not row or row["status"] not in {"submitted", "accepted", "deferred", "conflict"}:
                raise BatchConflict("review_retract_conflict", "Only unapplied review results can be retracted.")
            identity = "es_assignment_" + fingerprint([task_id, row["result_id"]])
            assigned = connection.execute("SELECT body FROM batch_records WHERE id=?", (identity,)).fetchone()
            if assigned and not json.loads(assigned[0]).get("released"):
                raise BatchConflict("review_apply_in_progress", "Recover or roll back the assigned application first.")
            event = {"id": "es_retract_" + uuid.uuid4().hex, "project_id": row["project_id"],
                     "task_id": task_id, "previous_result_id": row["result_id"], "reason": reason,
                     "actor": actor, "created_at": time.time()}
            self._put(connection, "es_review_retraction", event)
            connection.execute("UPDATE es_review_tasks SET status='pending',session_id=NULL,reviewer=NULL,"
                               "lease_until=NULL,result_id=NULL WHERE id=?", (task_id,))
        return event

    def accept(self, batch_id, key, request_fingerprint, selected, actor):
        identity = "es_accept_" + fingerprint([batch_id, key])
        with self.transaction() as connection:
            row = connection.execute("SELECT body FROM batch_records WHERE id=?", (identity,)).fetchone()
            if row:
                receipt = json.loads(row[0])
                if receipt["request_fingerprint"] != request_fingerprint:
                    raise BatchConflict("review_accept_idempotency_conflict", "Acceptance key has another request.")
                return receipt
            project_id = None
            for task_id, result_id in selected.items():
                task = connection.execute("SELECT * FROM es_review_tasks WHERE id=? AND batch_id=?",
                                          (task_id, batch_id)).fetchone()
                if not task or task["result_id"] != result_id or task["status"] not in {"submitted", "accepted"}:
                    raise BatchConflict("review_state_conflict", "Result changed before admin acceptance.")
                project_id = task["project_id"]
                connection.execute("UPDATE es_review_tasks SET status='accepted' WHERE id=?", (task_id,))
            receipt = {"id": identity, "project_id": project_id, "batch_id": batch_id,
                       "request_fingerprint": request_fingerprint, "results": selected,
                       "actor": actor, "created_at": time.time(), "status": "accepted"}
            self._put(connection, "es_review_acceptance", receipt)
        return receipt

    def reserve_application(self, plan):
        with self.transaction() as connection:
            for task_id, result_id in plan["results"].items():
                identity = "es_assignment_" + fingerprint([task_id, result_id])
                row = connection.execute("SELECT body FROM batch_records WHERE id=?", (identity,)).fetchone()
                if row:
                    existing = json.loads(row[0])
                    if not existing.get("released") and existing["plan_id"] != plan["id"]:
                        raise BatchConflict("review_result_already_planned", "Recover the existing application plan.")
                assignment = {"id": identity, "project_id": plan["project_id"], "plan_id": plan["id"],
                              "task_id": task_id, "result_id": result_id, "released": False}
                self._put(connection, "es_review_assignment", assignment)
            self._put(connection, "es_review_apply", {**plan, "stage": "applying"})

    def release_application(self, plan):
        with self.transaction() as connection:
            for task_id, result_id in plan["results"].items():
                identity = "es_assignment_" + fingerprint([task_id, result_id])
                row = connection.execute("SELECT body FROM batch_records WHERE id=?", (identity,)).fetchone()
                if row:
                    body = json.loads(row[0])
                    if body["plan_id"] == plan["id"]:
                        body["released"] = True
                        self._put(connection, "es_review_assignment", body)

    def transition(self, task_id, expected, status):
        with self.transaction() as connection:
            row = connection.execute("SELECT status FROM es_review_tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise BatchConflict("review_task_not_found", "Review task does not exist.", 404)
            if row[0] == status:
                return
            if row[0] not in expected:
                raise BatchConflict("review_state_conflict", "Review task changed; reload its state.")
            connection.execute("UPDATE es_review_tasks SET status=?,lease_until=NULL WHERE id=?", (status, task_id))
