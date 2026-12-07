from tests.test_agent_endless_sky_translate_job import (
    archive, client, es_translate_project, isolated_db, workspace,
)


def issue(client, es):
    scanned = client.post("/api/agent/endless-sky/scan", json={"project_id": es.project_id})
    assert scanned.status_code == 200, scanned.text
    response = client.get("/api/agent/endless-sky/issues", params={"project_id": es.project_id,
                                                                "error_code": "es.whitespace_anomaly"})
    assert response.status_code == 200, response.text
    return response.json()["issues"][0]


def test_decision_rechecks_disk_even_if_sidecar_fingerprint_is_still_old(client, es_translate_project):
    es = es_translate_project
    observed = issue(client, es)
    sidecar = es.mod / ".remis_errors.json"
    before = sidecar.read_bytes()
    es.zh_file.write_bytes(es.zh_file.read_bytes().replace("入  门".encode("utf-8"), "入门".encode("utf-8")))
    response = client.post("/api/agent/endless-sky/issues/decision", json={
        "project_id": es.project_id, "issue_id": observed["issue_id"], "decision": "accepted",
        "reason": "decision based on the old observation", "observation_fingerprint": observed["observation_fingerprint"]})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "es_decision_stale"
    assert sidecar.read_bytes() == before


def test_missing_observation_cannot_accept_a_newer_sidecar_value(client, es_translate_project):
    es = es_translate_project
    observed = issue(client, es)
    response = client.post("/api/agent/endless-sky/issues/decision", json={
        "project_id": es.project_id, "issue_id": observed["issue_id"], "decision": "ignored", "reason": "no baseline"})
    assert response.status_code == 422, response.text


def test_corrupt_issue_file_is_an_error_instead_of_an_empty_queue(client, es_translate_project):
    es = es_translate_project
    issue(client, es)
    (es.mod / ".remis_errors.json").write_text("{broken", encoding="utf-8")
    response = client.get("/api/agent/endless-sky/issues", params={"project_id": es.project_id})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "es_issue_state_unreadable"
