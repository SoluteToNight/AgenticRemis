"""Classified, read-only legacy Endless Sky TM migration and accounting (M4)."""
from __future__ import annotations

import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Any

from scripts.core.batch_artifacts import BatchArtifacts, fingerprint
from scripts.core.batch_repository import BatchConflict, BatchRepository
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError

DEFAULT_SAMPLE_LIMIT = 500


class EndlessSkyLegacyMigrationService:
    """Account for and import legacy TM state read-only without mutating live text."""

    def __init__(self, agent, storage_root: Path):
        self.agent = agent
        self.storage_root = Path(storage_root)
        self.repository = BatchRepository(self.storage_root / "batch.sqlite")
        self.artifacts = BatchArtifacts(self.storage_root / "artifacts")

    async def inspect_legacy_db(
        self,
        project_id: str,
        legacy_db_path: str,
        *,
        sample_limit: int = DEFAULT_SAMPLE_LIMIT,
    ) -> dict[str, Any]:
        """Read-only classified accounting of legacy work_results, issues, and writeback_plans."""
        await self.agent._project(project_id)
        db_path = self._validate_db_path(legacy_db_path)
        before_stat = self._stat_signature(db_path)
        accounting, exports = self._collect_readonly(db_path, sample_limit=sample_limit)
        after_stat = self._stat_signature(db_path)
        if before_stat != after_stat:
            raise EndlessSkyAgentError("es_legacy_db_mutated", "Legacy database changed during read-only inspection.", status_code=409)
        return {
            "project_id": project_id,
            "legacy_db_path": str(db_path),
            "legacy_db_stat": before_stat,
            "read_only_verified": True,
            "translation_files_modified": 0,
            "accounting": accounting,
            "export_summary": {
                "human_decided_issues_exported": len(exports["decided_issues"]),
                "non_verified_plans_exported": len(exports["non_verified_plans"]),
                "unresolved_results_exported": len(exports["unresolved_results"]),
                "accepted_results_exported": len(exports["accepted_results"]),
            },
        }

    async def import_classified(
        self,
        project_id: str,
        legacy_db_path: str,
        actor: str,
        idempotency_key: str,
        approved: bool,
        *,
        sample_limit: int = DEFAULT_SAMPLE_LIMIT,
    ) -> dict[str, Any]:
        """Idempotently persist classified legacy TM accounting and artifacts in Remis storage."""
        if not approved:
            raise EndlessSkyAgentError("approval_required", "Legacy TM migration import requires explicit approval.", status_code=409)
        await self.agent._project(project_id)
        db_path = self._validate_db_path(legacy_db_path)
        before_stat = self._stat_signature(db_path)

        migration_id = "es_mig_" + fingerprint([project_id, idempotency_key])[:24]
        request_fp = fingerprint([project_id, str(db_path), before_stat, sample_limit])
        try:
            existing = self.repository.get(migration_id, "es_legacy_tm_migration")
            if existing["request_fingerprint"] != request_fp:
                raise EndlessSkyAgentError("es_idempotency_conflict", "Idempotency key already used with another migration payload.", status_code=409)
            return existing["manifest"]
        except BatchConflict as exc:
            if exc.status != 404:
                raise

        accounting, exports = self._collect_readonly(db_path, sample_limit=sample_limit)
        after_stat = self._stat_signature(db_path)
        if before_stat != after_stat:
            raise EndlessSkyAgentError("es_legacy_db_mutated", "Legacy database changed during migration import.", status_code=409)

        export_refs = {
            name: self.artifacts.put(items)
            for name, items in exports.items()
        }
        manifest = {
            "migration_id": migration_id,
            "project_id": project_id,
            "actor": actor,
            "imported_at": time.time(),
            "legacy_db_path": str(db_path),
            "legacy_db_stat": before_stat,
            "read_only_verified": True,
            "translation_files_modified": 0,
            "archive_rows_modified": 0,
            "accounting": accounting,
            "artifact_refs": export_refs,
        }
        self.repository.put("es_legacy_tm_migration", {
            "id": migration_id,
            "project_id": project_id,
            "request_fingerprint": request_fp,
            "manifest": manifest,
        })
        return manifest

    def get_migration(self, project_id: str, migration_id: str) -> dict[str, Any]:
        record = self.repository.get(migration_id, "es_legacy_tm_migration")
        if record["project_id"] != project_id:
            raise EndlessSkyAgentError("es_migration_not_found", "Migration belongs to another project.", status_code=404)
        return record["manifest"]

    @staticmethod
    def _validate_db_path(legacy_db_path: str) -> Path:
        path = Path(legacy_db_path).resolve()
        if not path.is_file():
            raise EndlessSkyAgentError("es_legacy_db_missing", f"Legacy TM database not found: {path}", status_code=404)
        return path

    @staticmethod
    def _stat_signature(path: Path) -> dict[str, Any]:
        st = path.stat()
        return {"size_bytes": st.st_size, "mtime_ns": st.st_mtime_ns}

    def _collect_readonly(self, db_path: Path, *, sample_limit: int) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
        conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            results_acc, accepted_exp, unresolved_exp = self._classify_work_results(conn, tables, sample_limit)
            issues_acc, decided_exp = self._classify_issues(conn, tables, sample_limit)
            plans_acc, non_verified_exp = self._classify_writeback_plans(conn, tables, sample_limit)
        finally:
            conn.close()

        accounting = {
            "work_results": results_acc,
            "issues": issues_acc,
            "writeback_plans": plans_acc,
            "complete_accounting_verified": (
                results_acc["accounted_total"] == results_acc["raw_total"]
                and issues_acc["accounted_total"] == issues_acc["raw_total"]
                and plans_acc["accounted_total"] == plans_acc["raw_total"]
            ),
        }
        exports = {
            "accepted_results": accepted_exp,
            "unresolved_results": unresolved_exp,
            "decided_issues": decided_exp,
            "non_verified_plans": non_verified_exp,
        }
        return accounting, exports

    @staticmethod
    def _classify_work_results(
        conn: sqlite3.Connection, tables: set[str], limit: int,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        if "work_results" not in tables:
            return {"raw_total": 0, "accounted_total": 0, "by_class": {}}, [], []
        counts: Counter[str] = Counter()
        raw_total = 0
        for row in conn.execute(
            "SELECT action, accepted_at IS NOT NULL AS accepted, COUNT(*) AS cnt "
            "FROM work_results GROUP BY action, accepted"
        ):
            cnt = int(row["cnt"])
            raw_total += cnt
            action = str(row["action"] or "")
            accepted = bool(row["accepted"])
            if accepted and action in ("accept_current", "set_translation"):
                counts["accepted_applied"] += cnt
            elif accepted and action == "defer":
                counts["accepted_deferred"] += cnt
            elif not accepted and action in ("accept_current", "set_translation"):
                counts["unaccepted_pending"] += cnt
            elif not accepted and action == "defer":
                counts["unresolved_deferred"] += cnt
            else:
                counts["other"] += cnt

        has_tasks = "work_tasks" in tables
        accepted_exp = _fetch_results(conn, has_tasks, accepted=True, limit=limit)
        unresolved_exp = _fetch_results(conn, has_tasks, accepted=False, limit=limit)
        by_class = dict(sorted(counts.items()))
        return {
            "raw_total": raw_total,
            "accounted_total": sum(by_class.values()),
            "by_class": by_class,
        }, accepted_exp, unresolved_exp

    @staticmethod
    def _classify_issues(
        conn: sqlite3.Connection, tables: set[str], limit: int,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        if "issues" not in tables:
            return {"raw_total": 0, "accounted_total": 0, "by_state": {}, "top_open_rules": []}, []
        by_state: dict[str, int] = {}
        raw_total = 0
        for row in conn.execute("SELECT COALESCE(state, 'unknown') AS st, COUNT(*) AS cnt FROM issues GROUP BY st"):
            cnt = int(row["cnt"])
            by_state[str(row["st"])] = cnt
            raw_total += cnt
        top_open = [
            {"rule_code": str(r["rule_code"]), "count": int(r["cnt"])}
            for r in conn.execute(
                "SELECT rule_code, COUNT(*) AS cnt FROM issues WHERE state = 'open' "
                "GROUP BY rule_code ORDER BY cnt DESC LIMIT 25"
            )
        ]
        decided = [
            {
                "id": r["id"], "issue_key": r["issue_key"], "rule_code": r["rule_code"],
                "severity": r["severity"], "state": r["state"], "resolution_reason": r["resolution_reason"],
            }
            for r in conn.execute(
                "SELECT id, issue_key, rule_code, severity, state, resolution_reason "
                "FROM issues WHERE state IN ('acknowledged', 'suppressed') ORDER BY id LIMIT ?",
                (limit,),
            )
        ]
        return {
            "raw_total": raw_total,
            "accounted_total": sum(by_state.values()),
            "by_state": dict(sorted(by_state.items())),
            "top_open_rules": top_open,
        }, decided

    @staticmethod
    def _classify_writeback_plans(
        conn: sqlite3.Connection, tables: set[str], limit: int,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        if "writeback_plans" not in tables:
            return {"raw_total": 0, "accounted_total": 0, "by_status": {}}, []
        by_status: dict[str, int] = {}
        raw_total = 0
        for row in conn.execute("SELECT COALESCE(status, 'unknown') AS st, COUNT(*) AS cnt FROM writeback_plans GROUP BY st"):
            cnt = int(row["cnt"])
            by_status[str(row["st"])] = cnt
            raw_total += cnt
        non_verified = [
            {
                "id": r["id"], "normalized_scope": r["normalized_scope"],
                "status": r["status"], "created_at": r["created_at"], "updated_at": r["updated_at"],
            }
            for r in conn.execute(
                "SELECT id, normalized_scope, status, created_at, updated_at "
                "FROM writeback_plans WHERE status != 'verified' ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
        ]
        return {
            "raw_total": raw_total,
            "accounted_total": sum(by_status.values()),
            "by_status": dict(sorted(by_status.items())),
        }, non_verified


def _fetch_results(conn: sqlite3.Connection, has_tasks: bool, *, accepted: bool, limit: int) -> list[dict[str, Any]]:
    cond = "r.accepted_at IS NOT NULL" if accepted else "r.accepted_at IS NULL"
    if has_tasks:
        query = (
            "SELECT r.id, r.task_id, r.action, r.proposed_target, r.reason, r.created_at, r.accepted_at, "
            "t.unit_id, t.unit_kind, t.field_role, t.source, t.current_target "
            f"FROM work_results r LEFT JOIN work_tasks t ON t.id = r.task_id WHERE {cond} "
            "ORDER BY r.created_at DESC LIMIT ?"
        )
    else:
        query = (
            "SELECT r.id, r.task_id, r.action, r.proposed_target, r.reason, r.created_at, r.accepted_at "
            f"FROM work_results r WHERE {cond} ORDER BY r.created_at DESC LIMIT ?"
        )
    return [dict(row) for row in conn.execute(query, (limit,))]
