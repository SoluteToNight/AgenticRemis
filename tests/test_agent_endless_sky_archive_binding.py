"""Current-English archive identity, absence/empty distinction and recovery."""
import json
import shutil

from tests.test_agent_endless_sky_translate_job import (
    archive, client, es_translate_project, isolated_db, workspace,
    BLOCKED_SOURCE, FILE_NAME, GOOD_TRANSLATIONS,
)
from tests.test_agent_endless_sky_project_context import _context
from tests.test_agent_endless_sky_review_workflow import (
    review_storage, BASE, create, claim, submit_body, admin_body,
)


def save_body(es, context):
    return {"project_id": es.project_id, "file_id": es.file_id, "approved": True,
            "base_revision": context["document_revision"], "source_revision": context["source_revision"],
            "config_revision": context["config_revision"],
            "entries": [{"key": context["key"], "translation": GOOD_TRANSLATIONS[BLOCKED_SOURCE]}]}


def changed_source(client, es, tmp_path):
    context = _context(client, es, BLOCKED_SOURCE)
    saved = client.post("/api/agent/endless-sky/save", json=save_body(es, context))
    assert saved.status_code == 200, saved.text
    previous = json.loads((es.mod / ".remis_es_operations" / (saved.json()["operation_id"] + ".json")).read_text(encoding="utf-8"))
    updated = tmp_path / "upstream"
    shutil.copytree(es.mod / "data", updated / "data")
    path = updated / "data" / FILE_NAME
    current = BLOCKED_SOURCE.replace("cannot", "can't")
    path.write_text(path.read_text(encoding="utf-8").replace(BLOCKED_SOURCE, current), encoding="utf-8", newline="")
    aligned = client.post("/api/agent/endless-sky/align", json={"project_id": es.project_id, "source_root": str(updated)})
    assert aligned.status_code == 200, aligned.text
    return _context(client, es, current), previous["archive_binding"]["version_id"]


def test_align_review_apply_binds_new_translation_to_new_english_without_changing_history(
        client, es_translate_project, tmp_path):
    es = es_translate_project
    current, old_version = changed_source(client, es, tmp_path)
    batch = create(client, es, member_keys=[current["key"]])
    leased = claim(client, es, batch)
    result = client.post(BASE + "/submit", json=submit_body(es, leased))
    assert result.status_code == 200, result.text
    assert client.post(BASE + "/accept", json=admin_body(es, batch, "accept")).status_code == 200
    planned = client.post(BASE + "/plans", json=admin_body(es, batch, "plan"))
    assert planned.status_code == 200, planned.text
    request = {"project_id": es.project_id, "plan_id": planned.json()["id"], "approved": True}
    applied = client.post(BASE + "/apply", json=request)
    assert applied.status_code == 200, applied.text
    operation_id = applied.json()["outputs"][es.file_id]["operation_id"]
    operation = json.loads((es.mod / ".remis_es_operations" / (operation_id + ".json")).read_text(encoding="utf-8"))
    new_version = operation["archive_binding"]["version_id"]
    assert new_version != old_version
    connection = es.workspace.archive.connection
    query = ("SELECT s.source_text,t.translated_text FROM source_entries s LEFT JOIN translated_entries t "
             "ON t.source_entry_id=s.source_entry_id AND t.language_code='zh-CN' WHERE s.version_id=? AND s.entry_key=?")
    old = connection.execute(query, (old_version, current["key"])).fetchone()
    new = connection.execute(query, (new_version, current["key"])).fetchone()
    assert tuple(old) == (BLOCKED_SOURCE, GOOD_TRANSLATIONS[BLOCKED_SOURCE])
    assert tuple(new) == (current["source"], GOOD_TRANSLATIONS[BLOCKED_SOURCE])
    rolled = client.post(BASE + "/rollback", json=request)
    assert rolled.status_code == 200, rolled.text
    assert connection.execute(query, (new_version, current["key"])).fetchone()["translated_text"] is None
    assert tuple(connection.execute(query, (old_version, current["key"])).fetchone()) == tuple(old)


def test_source_archive_seeding_is_transactional_and_does_not_import_external_target_edits(
        client, es_translate_project, tmp_path, monkeypatch):
    es = es_translate_project
    current, _ = changed_source(client, es, tmp_path)
    es.zh_file.write_bytes(es.zh_file.read_bytes().replace("入  门".encode("utf-8"), b"external-unaccepted-name"))
    current = _context(client, es, current["source"])
    manager = es.workspace.archive
    versions_before = manager.connection.execute("SELECT COUNT(*) FROM source_versions").fetchone()[0]
    from scripts.core.services.endless_sky_archive_binding import EndlessSkyArchiveBinding

    def fail_seed(*args):
        raise RuntimeError("injected seed failure")

    with monkeypatch.context() as scope:
        scope.setattr(EndlessSkyArchiveBinding, "_seed", staticmethod(fail_seed))
        failed = client.post("/api/agent/endless-sky/save", json=save_body(es, current))
    assert failed.status_code == 409, failed.text
    assert manager.connection.execute("SELECT COUNT(*) FROM source_versions").fetchone()[0] == versions_before
    operation_id = failed.json()["detail"]["operation_id"]
    recovered = client.post("/api/agent/endless-sky/operations/recover", json={
        "project_id": es.project_id, "operation_id": operation_id, "approved": True})
    assert recovered.status_code == 200, recovered.text
    assert manager.connection.execute("SELECT COUNT(*) FROM source_versions").fetchone()[0] == versions_before + 1
    operation = json.loads((es.mod / ".remis_es_operations" / (operation_id + ".json")).read_text(encoding="utf-8"))
    row = manager.connection.execute(
        "SELECT t.translated_text FROM source_entries s JOIN translated_entries t ON t.source_entry_id=s.source_entry_id "
        "WHERE s.version_id=? AND s.source_text='Intro' AND t.language_code='zh-CN'",
        (operation["archive_binding"]["version_id"],)).fetchone()
    assert row[0] == "入  门"
    assert "external-unaccepted-name" in es.zh_file.read_text(encoding="utf-8")


def test_nontext_source_revision_gets_distinct_archive_and_keeps_original_source_bytes(client, es_translate_project, tmp_path):
    es = es_translate_project
    initial = _context(client, es, BLOCKED_SOURCE)
    saved = client.post("/api/agent/endless-sky/save", json=save_body(es, initial))
    assert saved.status_code == 200, saved.text
    root = es.mod / ".remis_es_operations"
    before = json.loads((root / (saved.json()["operation_id"] + ".json")).read_text(encoding="utf-8"))
    upstream = tmp_path / "condition-update"
    shutil.copytree(es.mod / "data", upstream / "data")
    path = upstream / "data" / FILE_NAME
    path.write_bytes(path.read_bytes() + b'\tto offer\n\t\tnever\n')
    aligned = client.post("/api/agent/endless-sky/align", json={"project_id": es.project_id, "source_root": str(upstream)})
    assert aligned.status_code == 200, aligned.text
    current = _context(client, es, BLOCKED_SOURCE)
    body = save_body(es, current)
    body["entries"][0]["translation"] = "binding-fixture"
    updated = client.post("/api/agent/endless-sky/save", json=body)
    assert updated.status_code == 200, updated.text
    after = json.loads((root / (updated.json()["operation_id"] + ".json")).read_text(encoding="utf-8"))
    assert after["archive_binding"]["version_id"] != before["archive_binding"]["version_id"]
    from scripts.core.batch_artifacts import BatchArtifacts
    store = BatchArtifacts(root / "archive_sources")
    old_source = store.get(before["archive_binding"]["snapshot_ref"])
    new_source = store.get(after["archive_binding"]["snapshot_ref"])
    assert "never" not in store.get(old_source["files"][0]["content_ref"])["text"]
    assert "never" in store.get(new_source["files"][0]["content_ref"])["text"]
    row = es.workspace.archive.connection.execute(
        "SELECT t.translated_text FROM source_entries s JOIN translated_entries t ON t.source_entry_id=s.source_entry_id "
        "WHERE s.version_id=? AND s.entry_key=? AND t.language_code='zh-CN'",
        (before["archive_binding"]["version_id"], initial["key"])).fetchone()
    assert row[0] == GOOD_TRANSLATIONS[BLOCKED_SOURCE]
