"""Source revision must identify the English actually read by a reviewer."""
import shutil

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from tests.test_agent_endless_sky_translate_job import (  # noqa: F401
    archive, client, es_translate_project, isolated_db, workspace, BLOCKED_SOURCE, FILE_NAME,
)
from tests.test_agent_endless_sky_project_context import _context


def test_managed_rebind_rejects_old_review_even_when_target_bytes_are_unchanged(
        client, es_translate_project, tmp_path):
    es = es_translate_project

    def align_new(name, replacement):
        new = tmp_path / name
        shutil.copytree(es.mod / "data", new / "data")
        path = new / "data" / FILE_NAME
        document = EndlessSkyAdapter().parse(path)
        entry = next(item for item in document.entries if item.value.startswith("You "))
        path.write_text(path.read_text(encoding="utf-8").replace(entry.value, replacement),
                        encoding="utf-8", newline="")
        response = client.post("/api/agent/endless-sky/align", json={
            "project_id": es.project_id, "source_root": str(new)})
        assert response.status_code == 200, response.text

    align_new("update-1", "You cannot take this task yet.")
    old = _context(client, es, "You cannot take this task yet.")
    target_before = es.zh_file.read_bytes()
    align_new("update-2", "You can take this task now.")
    assert es.zh_file.read_bytes() == target_before
    current = _context(client, es, "You can take this task now.")
    assert current["source_revision"] != old["source_revision"]
    assert current["document_revision"] == old["document_revision"]
    for route in ("/api/agent/endless-sky/save", "/api/agent/proofread/save", "/api/proofread/save"):
        response = client.post(route, json={
            "project_id": es.project_id, "file_id": es.file_id, "approved": True,
            "base_revision": old["document_revision"], "source_revision": old["source_revision"],
            "config_revision": old["config_revision"],
            "entries": [{"key": old["key"], "translation": "旧基线测试值"}]})
        assert response.status_code == 409, (route, response.text)
        assert es.zh_file.read_bytes() == target_before


def test_missing_source_revision_requires_context_refresh(client, es_translate_project):
    es = es_translate_project
    context = _context(client, es, BLOCKED_SOURCE)
    before = es.zh_file.read_bytes()
    for route in ("/api/agent/endless-sky/save", "/api/agent/proofread/save", "/api/proofread/save"):
        response = client.post(route, json={
            "project_id": es.project_id, "file_id": es.file_id, "approved": True,
            "base_revision": context["document_revision"],
            "entries": [{"key": context["key"], "translation": "测试值"}]})
        assert response.status_code == 428, (route, response.text)
        assert response.json()["detail"]["code"] == "source_revision_required"
    assert es.zh_file.read_bytes() == before


def test_missing_config_revision_cannot_downgrade_save_checks(client, es_translate_project):
    es = es_translate_project
    context = _context(client, es, BLOCKED_SOURCE)
    before = es.zh_file.read_bytes()
    for route in ("/api/agent/endless-sky/save", "/api/agent/proofread/save", "/api/proofread/save"):
        response = client.post(route, json={
            "project_id": es.project_id, "file_id": es.file_id, "approved": True,
            "base_revision": context["document_revision"], "source_revision": context["source_revision"],
            "entries": [{"key": context["key"], "translation": "测试值"}]})
        assert response.status_code == 428, (route, response.text)
        assert response.json()["detail"]["code"] == "config_revision_required"
    assert es.zh_file.read_bytes() == before
