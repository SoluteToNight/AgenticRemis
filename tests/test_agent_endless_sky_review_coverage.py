"""Coverage follows current verified review receipts, not file save counts."""
from tests.test_agent_endless_sky_translate_job import (
    archive, client, es_translate_project, isolated_db, workspace, FILE_NAME, GOOD_TRANSLATIONS,
)
from tests.test_agent_endless_sky_review_workflow import (
    review_storage, BASE, create, claim, submit_body, admin_body, replace_fixture_files,
)
from tests.test_agent_endless_sky_project_context import _context
from tests.test_agent_endless_sky_archive_binding import changed_source, save_body


def coverage(client, es):
    response = client.get(BASE + "/coverage", params={"project_id": es.project_id})
    assert response.status_code == 200, response.text
    return response.json()


def finish(client, es, batch):
    from scripts.core.services.endless_sky_text_governance import normalize_translation
    while True:
        leased = claim(client, es, batch)
        if leased["task"] is None:
            break
        patch = {member["key"]: normalize_translation(GOOD_TRANSLATIONS[member["source"]], member["source"])
                 for member in leased["context"]["members"] if member["source"] in GOOD_TRANSLATIONS
                 and normalize_translation(GOOD_TRANSLATIONS[member["source"]], member["source"]) != member["target"]}
        result = client.post(BASE + "/submit", json=submit_body(es, leased, "set_translation" if patch else "accept_current", patch))
        assert result.status_code == 200, result.text
    accepted = client.post(BASE + "/accept", json=admin_body(es, batch, "accept"))
    assert accepted.status_code == 200, accepted.text
    planned = client.post(BASE + "/plans", json=admin_body(es, batch, "plan"))
    assert planned.status_code == 200, planned.text
    request = {"project_id": es.project_id, "plan_id": planned.json()["id"], "approved": True}
    applied = client.post(BASE + "/apply", json=request)
    assert applied.status_code == 200, applied.text
    return request, applied.json()


def test_project_completion_and_frozen_queue_pages_require_current_receipts(client, es_translate_project):
    es = es_translate_project
    before = coverage(client, es)
    assert before["counts"] == {"unreviewed": 3} and before["complete"] is False
    frozen_queue = client.get(BASE + "/queue", params={"project_id": es.project_id, "limit": 1}).json()
    assert frozen_queue["total"] == 3
    batch = create(client, es)
    request, _ = finish(client, es, batch)
    after = coverage(client, es)
    assert after["counts"] == {"reviewed": 3}
    assert after["complete"] is True
    files = client.get(f"/api/project/{es.project_id}/files").json()
    assert next(file for file in files if file["file_id"] == es.file_id)["status"] == "done"
    assert client.get(BASE + "/queue", params={"project_id": es.project_id}).json()["total"] == 0
    page = client.get(BASE + "/queue", params={"project_id": es.project_id, "queue_id": frozen_queue["queue_id"], "offset": 1}).json()
    assert page["frozen"] is True and page["total"] == 3
    assert page["units"][0]["status"] == "unreviewed"
    assert client.post(BASE + "/rollback", json=request).status_code == 200
    assert coverage(client, es)["complete"] is False


def test_unrelated_root_edit_preserves_other_reviewed_units_in_same_file(client, es_translate_project):
    es = es_translate_project
    source = 'outfit "First Device"\n\tdescription "Alpha."\noutfit "Second Device"\n\tdescription "Beta."\n'
    replace_fixture_files(client, es, {FILE_NAME: (source, source)})
    finish(client, es, create(client, es))
    assert coverage(client, es)["counts"] == {"reviewed": 2}
    context = _context(client, es, "Beta.")
    response = client.post("/api/agent/endless-sky/save", json={
        "project_id": es.project_id, "file_id": es.file_id, "approved": True,
        "source_revision": context["source_revision"], "base_revision": context["document_revision"],
        "config_revision": context["config_revision"], "entries": [{"key": context["key"], "translation": "fixture Beta."}]})
    assert response.status_code == 200, response.text
    report = coverage(client, es)
    assert report["counts"] == {"reviewed": 1, "stale": 1}
    assert report["complete"] is False
    pending = client.get(BASE + "/queue", params={"project_id": es.project_id}).json()
    assert pending["total"] == 1 and pending["units"][0]["root_identity"] == "Second Device"


def test_model_style_direct_save_does_not_clear_source_re_review_requirement(client, es_translate_project, tmp_path):
    es = es_translate_project
    current, _ = changed_source(client, es, tmp_path)
    assert coverage(client, es)["counts"].get("required") == 1
    saved = client.post("/api/agent/endless-sky/save", json=save_body(es, current))
    assert saved.status_code == 200, saved.text
    assert coverage(client, es)["counts"].get("required") == 1
    issues = client.get("/api/agent/endless-sky/issues", params={"project_id": es.project_id,
                                                               "error_code": "es.review_required", "review_queue": True}).json()
    assert issues["total"] == 1
    issue = issues["issues"][0]
    ignored = client.post("/api/agent/endless-sky/issues/decision", json={
        "project_id": es.project_id, "issue_id": issue["issue_id"], "decision": "ignored", "reason": "must not bypass review",
        "observation_fingerprint": issue["observation_fingerprint"]})
    assert ignored.status_code == 422, ignored.text
    finish(client, es, create(client, es, member_keys=[current["key"]]))
    assert coverage(client, es)["counts"].get("required", 0) == 0
    assert coverage(client, es)["counts"].get("reviewed") == 1


def test_newer_unchanged_review_prevents_older_rollback_and_restores_previous_receipt(client, es_translate_project):
    es = es_translate_project
    first, _ = finish(client, es, create(client, es, idempotency_key="first"))
    second, _ = finish(client, es, create(client, es, idempotency_key="second"))
    blocked = client.post(BASE + "/rollback", json=first)
    assert blocked.status_code == 409, blocked.text
    assert coverage(client, es)["complete"] is True
    rolled = client.post(BASE + "/rollback", json=second)
    assert rolled.status_code == 200, rolled.text
    assert coverage(client, es)["counts"] == {"reviewed": 3}
    assert coverage(client, es)["complete"] is True
    assert client.post(BASE + "/rollback", json=first).status_code == 200
    assert coverage(client, es)["counts"].get("reviewed", 0) == 0
