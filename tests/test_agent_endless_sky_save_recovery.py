"""Durable save replay, process interruption and project write exclusion."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from scripts.core.services.endless_sky_save_operations import EndlessSkySaveOperations
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError
from tests.test_agent_endless_sky_translate_job import (  # noqa: F401
    archive, client, es_translate_project, isolated_db, workspace, BLOCKED_SOURCE, FILE_NAME,
)
from tests.test_agent_endless_sky_project_context import _context


def _body(es, context, key="replay-key"):
    return {"project_id": es.project_id, "file_id": es.file_id, "approved": True,
            "base_revision": context["document_revision"], "source_revision": context["source_revision"],
            "config_revision": context["config_revision"], "idempotency_key": key,
            "entries": [{"key": context["key"], "translation": "你还没法接这个任务。"}]}


def test_replay_and_idempotency_payload_conflict(client, es_translate_project):
    es = es_translate_project
    body = _body(es, _context(client, es, BLOCKED_SOURCE))
    first = client.post("/api/agent/endless-sky/save", json=body)
    assert first.status_code == 200, first.text
    after = es.zh_file.read_bytes()
    replay = client.post("/api/agent/endless-sky/save", json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    body["entries"][0]["translation"] = "different payload"
    conflict = client.post("/api/agent/endless-sky/save", json=body)
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"]["code"] == "es_idempotency_conflict"
    assert es.zh_file.read_bytes() == after
    status = client.get("/api/agent/endless-sky/operations/" + first.json()["operation_id"],
                        params={"project_id": es.project_id})
    assert status.status_code == 200, status.text
    assert status.json()["stage"] == "verified"
    verified = client.get("/api/agent/endless-sky/operations/" + first.json()["operation_id"] + "/verify",
                          params={"project_id": es.project_id})
    assert verified.status_code == 200, verified.text
    assert verified.json()["verified"] is True


def test_registered_file_cannot_redirect_save_outside_translation_tree(
        client, es_translate_project, tmp_path, monkeypatch):
    es = es_translate_project
    context = _context(client, es, BLOCKED_SOURCE)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(es.zh_file.read_bytes())
    before = outside.read_bytes()
    original = es.workspace.manager.get_project_files

    async def redirected(project_id):
        records = await original(project_id)
        return [{**record, "file_path": str(outside)} if record["file_id"] == es.file_id else record for record in records]

    monkeypatch.setattr(es.workspace.manager, "get_project_files", redirected)
    response = client.post("/api/agent/endless-sky/save", json=_body(es, context))
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "es_target_outside_project"
    assert outside.read_bytes() == before


def test_metadata_failure_has_operation_and_can_be_recovered(client, es_translate_project, monkeypatch):
    es = es_translate_project
    body = _body(es, _context(client, es, BLOCKED_SOURCE))
    import scripts.core.game_adapters.review_state as module

    def fail(*args, **kwargs):
        raise OSError("injected acknowledgement failure")

    with monkeypatch.context() as scope:
        scope.setattr(module, "acknowledge", fail)
        response = client.post("/api/agent/endless-sky/save", json=body)
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "es_save_recovery_required"
    assert detail["stage"] == "archive_committed"
    recovered = client.post("/api/agent/endless-sky/operations/recover", json={
        "project_id": es.project_id, "operation_id": detail["operation_id"], "approved": True})
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["operation_id"] == detail["operation_id"]
    files = client.get(f"/api/project/{es.project_id}/files").json()
    assert next(item for item in files if item["file_id"] == es.file_id)["status"] == "proofreading"


def test_external_edit_is_never_overwritten_by_recovery(client, es_translate_project, monkeypatch):
    es = es_translate_project
    body = _body(es, _context(client, es, BLOCKED_SOURCE))
    import scripts.core.game_adapters.review_state as module
    with monkeypatch.context() as scope:
        scope.setattr(module, "acknowledge", lambda *args: (_ for _ in ()).throw(OSError("injected")))
        response = client.post("/api/agent/endless-sky/save", json=body)
    operation_id = response.json()["detail"]["operation_id"]
    es.zh_file.write_bytes(es.zh_file.read_bytes() + b"\n# external change\n")
    external = es.zh_file.read_bytes()
    response = client.post("/api/agent/endless-sky/operations/recover", json={
        "project_id": es.project_id, "operation_id": operation_id, "approved": True})
    assert response.status_code == 409, response.text
    assert es.zh_file.read_bytes() == external


@pytest.mark.parametrize("stage", ["prepared", "file_committed", "archive_committed", "metadata_committed", "verified"])
def test_hard_exit_releases_lock_and_recovery_finishes_once(
        client, es_translate_project, isolated_db, tmp_path, stage):
    es = es_translate_project
    context = _context(client, es, BLOCKED_SOURCE)
    body = _body(es, context, "crash-" + stage)
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps(body), encoding="utf-8")
    archive_path = es.workspace.tmp_path / "archive.sqlite"
    driver = r'''
import asyncio,json,os,sys
from pathlib import Path
from scripts.core.services.endless_sky_save_operations import EndlessSkySaveOperations
from scripts.core import archive_manager as archive_module
from scripts.core.db_manager import db_manager
from scripts.core.project_manager import ProjectManager
from scripts.core.repositories.project_repository import ProjectRepository
from scripts.core.services.file_service import FileService
from scripts.core.services.proofreading_service import ProofreadingService
archive_module.MODS_CACHE_DB_PATH=sys.argv[2]
archive=archive_module.ArchiveManager()
archive.initialize_database()
db_manager.db_path=sys.argv[1]
manager=ProjectManager(file_service=FileService(),project_repository=ProjectRepository(sys.argv[1]),db_path=sys.argv[1])
service=ProofreadingService(manager,archive)
original=EndlessSkySaveOperations.write
def crash(self, operation, stage=None):
    original(self,operation,stage)
    if operation['stage']==sys.argv[4]:os._exit(73)
EndlessSkySaveOperations.write=crash
body=json.loads(Path(sys.argv[3]).read_text(encoding='utf-8'))
asyncio.run(service.save_proofread_data(body['project_id'],body['file_id'],body['entries'],[],body['base_revision'],source_revision=body['source_revision'],idempotency_key=body['idempotency_key'],config_revision=body['config_revision']))
'''
    process = subprocess.run([sys.executable, "-c", driver, str(isolated_db), str(archive_path),
                              str(request_path), stage], cwd=Path(__file__).resolve().parents[1],
                             env=os.environ.copy(), capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=45)
    assert process.returncode == 73, process.stderr
    journals = list((es.mod / ".remis_es_operations").glob("es_save_*.json"))
    assert len(journals) == 1
    journal = json.loads(journals[0].read_text(encoding="utf-8"))
    assert journal["stage"] == stage
    operation_id = journal["operation_id"]
    for _ in range(2):
        recovered = client.post("/api/agent/endless-sky/operations/recover", json={
            "project_id": es.project_id, "operation_id": operation_id, "approved": True})
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["document_revision"] == hashlib.sha256(es.zh_file.read_bytes()).hexdigest()
    rows = es.workspace.archive.get_entries(project_id=es.project_id, file_path=FILE_NAME, language="zh-CN")
    assert sum(row["key"] == context["key"] and row["translation"] == body["entries"][0]["translation"]
               for row in rows) == 1


def test_project_guard_rejects_another_owner_and_unlocks(tmp_path):
    store = EndlessSkySaveOperations({"project_id": "test", "source_path": str(tmp_path)})
    with store.guard():
        with pytest.raises(EndlessSkyAgentError) as error:
            with store.guard():
                pass
        assert error.value.code == "es_project_busy"
    with store.guard():
        pass


def test_verified_save_can_roll_back_scoped_file_archive_and_metadata(client, es_translate_project):
    es = es_translate_project
    context = _context(client, es, BLOCKED_SOURCE)
    before = es.zh_file.read_bytes()
    response = client.post("/api/agent/endless-sky/save", json=_body(es, context))
    assert response.status_code == 200, response.text
    operation_id = response.json()["operation_id"]
    for _ in range(2):
        rollback = client.post("/api/agent/endless-sky/operations/rollback", json={
            "project_id": es.project_id, "operation_id": operation_id, "approved": True})
        assert rollback.status_code == 200, rollback.text
        assert rollback.json()["status"] == "rolled_back"
    assert es.zh_file.read_bytes() == before
    rows = es.workspace.archive.get_entries(project_id=es.project_id, file_path=FILE_NAME, language="zh-CN")
    assert next(row for row in rows if row["key"] == context["key"])["translation"] == ""


def test_rollback_refuses_unrelated_new_content(client, es_translate_project):
    es = es_translate_project
    context = _context(client, es, BLOCKED_SOURCE)
    saved = client.post("/api/agent/endless-sky/save", json=_body(es, context))
    assert saved.status_code == 200, saved.text
    es.zh_file.write_bytes(es.zh_file.read_bytes() + b"\n# newer change\n")
    newer = es.zh_file.read_bytes()
    response = client.post("/api/agent/endless-sky/operations/rollback", json={
        "project_id": es.project_id, "operation_id": saved.json()["operation_id"], "approved": True})
    assert response.status_code == 409, response.text
    assert es.zh_file.read_bytes() == newer


def test_interrupted_rollback_is_resumable(client, es_translate_project, monkeypatch):
    es = es_translate_project
    context = _context(client, es, BLOCKED_SOURCE)
    before = es.zh_file.read_bytes()
    saved = client.post("/api/agent/endless-sky/save", json=_body(es, context))
    assert saved.status_code == 200, saved.text
    operation_id = saved.json()["operation_id"]

    async def fail_status(*args, **kwargs):
        raise OSError("injected rollback status failure")

    with monkeypatch.context() as scope:
        scope.setattr(es.workspace.manager, "update_file_status_with_kanban_sync", fail_status)
        failed = client.post("/api/agent/endless-sky/operations/rollback", json={
            "project_id": es.project_id, "operation_id": operation_id, "approved": True})
    assert failed.status_code == 409, failed.text
    assert failed.json()["detail"]["stage"] == "rolling_back"
    recovered = client.post("/api/agent/endless-sky/operations/recover", json={
        "project_id": es.project_id, "operation_id": operation_id, "approved": True})
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["status"] == "rolled_back"
    assert es.zh_file.read_bytes() == before
