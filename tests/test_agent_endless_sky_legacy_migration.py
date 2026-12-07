"""Tests for M4 classified read-only legacy TM migration and accounting."""
import sqlite3
from pathlib import Path

from tests.test_agent_endless_sky_translate_job import (
    archive, client, es_translate_project, isolated_db, workspace, FILE_NAME,
)
from tests.test_agent_endless_sky_review_workflow import review_storage, BASE


def _build_legacy_tm_db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE work_tasks (
            id TEXT PRIMARY KEY,
            unit_id TEXT,
            unit_kind TEXT,
            field_role TEXT,
            source TEXT,
            current_target TEXT
        );
        CREATE TABLE work_results (
            id TEXT PRIMARY KEY,
            task_id TEXT,
            action TEXT,
            proposed_target TEXT,
            reason TEXT,
            created_at TEXT,
            accepted_at TEXT
        );
        CREATE TABLE issues (
            id INTEGER PRIMARY KEY,
            issue_key TEXT,
            rule_code TEXT,
            severity TEXT,
            state TEXT,
            resolution_reason TEXT
        );
        CREATE TABLE writeback_plans (
            id TEXT PRIMARY KEY,
            normalized_scope TEXT,
            status TEXT,
            created_at TEXT,
            updated_at TEXT
        );
        """
    )
    conn.executemany(
        "INSERT INTO work_tasks VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("t1", "u1", "description", "description", "Alpha", "阿尔法"),
            ("t2", "u2", "description", "description", "Beta", "贝塔"),
            ("t3", "u3", "description", "description", "Gamma", "伽马"),
            ("t4", "u4", "description", "description", "Delta", "德尔塔"),
        ],
    )
    conn.executemany(
        "INSERT INTO work_results VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("r1", "t1", "accept_current", None, "ok", "2026-10-01", "2026-10-01"),
            ("r2", "t2", "set_translation", "新贝塔", "fix", "2026-10-02", "2026-10-02"),
            ("r3", "t3", "set_translation", "待审伽马", "draft", "2026-10-03", None),
            ("r4", "t4", "defer", None, "ambiguous", "2026-10-04", None),
        ],
    )
    conn.executemany(
        "INSERT INTO issues VALUES (?, ?, ?, ?, ?, ?)",
        [
            (1, "k1", "es.var", "error", "resolved", "fixed"),
            (2, "k2", "es.term", "warning", "open", None),
            (3, "k3", "es.term", "warning", "acknowledged", "intentional"),
            (4, "k4", "es.style", "warning", "suppressed", "false positive"),
        ],
    )
    conn.executemany(
        "INSERT INTO writeback_plans VALUES (?, ?, ?, ?, ?)",
        [
            ("p1", "human/missions.txt", "verified", "2026-10-01", "2026-10-01"),
            ("p2", "human/ships.txt", "blocked", "2026-10-02", "2026-10-02"),
            ("p3", "human/outfits.txt", "failed", "2026-10-03", "2026-10-03"),
        ],
    )
    conn.commit()
    conn.close()
    return path


def test_legacy_migration_inspect_and_idempotent_import(client, es_translate_project, tmp_path):
    es = es_translate_project
    legacy_db = _build_legacy_tm_db(tmp_path / "legacy_tm.sqlite3")
    before_bytes = legacy_db.read_bytes()

    # 1. Read-only inspect accounts for 100% of every table.
    insp = client.post(BASE + "/legacy-migration/inspect", json={
        "project_id": es.project_id,
        "legacy_db_path": str(legacy_db),
    })
    assert insp.status_code == 200, insp.text
    report = insp.json()
    acc = report["accounting"]
    assert acc["complete_accounting_verified"] is True
    assert acc["work_results"]["raw_total"] == 4
    assert acc["work_results"]["by_class"] == {
        "accepted_applied": 2,
        "unaccepted_pending": 1,
        "unresolved_deferred": 1,
    }
    assert acc["issues"]["by_state"] == {"acknowledged": 1, "open": 1, "resolved": 1, "suppressed": 1}
    assert acc["writeback_plans"]["by_status"] == {"blocked": 1, "failed": 1, "verified": 1}
    assert report["translation_files_modified"] == 0
    assert legacy_db.read_bytes() == before_bytes

    # 2. Unapproved import is refused.
    denied = client.post(BASE + "/legacy-migration/import", json={
        "project_id": es.project_id,
        "legacy_db_path": str(legacy_db),
        "actor": "admin",
        "idempotency_key": "mig-1",
        "approved": False,
    })
    assert denied.status_code == 409
    assert denied.json()["detail"]["code"] == "approval_required"

    # 3. Approved import is idempotent, queryable, and mutates zero text/archive/legacy DB.
    body = {
        "project_id": es.project_id,
        "legacy_db_path": str(legacy_db),
        "actor": "admin",
        "idempotency_key": "mig-1",
        "approved": True,
    }
    imported = client.post(BASE + "/legacy-migration/import", json=body)
    assert imported.status_code == 200, imported.text
    manifest = imported.json()
    assert manifest["read_only_verified"] is True
    assert manifest["translation_files_modified"] == 0
    assert manifest["archive_rows_modified"] == 0
    assert manifest["accounting"]["complete_accounting_verified"] is True
    assert legacy_db.read_bytes() == before_bytes

    # Replay returns exact same manifest.
    replay = client.post(BASE + "/legacy-migration/import", json=body)
    assert replay.status_code == 200
    assert replay.json() == manifest

    # Conflicting payload with same key is rejected.
    conflict = client.post(BASE + "/legacy-migration/import", json={**body, "sample_limit": 10})
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "es_idempotency_conflict"

    # Manifest is retrievable via GET.
    fetched = client.get(BASE + f"/legacy-migration/{manifest['migration_id']}", params={"project_id": es.project_id})
    assert fetched.status_code == 200
    assert fetched.json()["migration_id"] == manifest["migration_id"]
