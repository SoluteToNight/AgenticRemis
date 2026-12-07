"""Tests for M3 external-output observe -> explicit accept and deterministic audit parity."""
from pathlib import Path

from tests.test_agent_endless_sky_translate_job import (
    archive, client, es_translate_project, isolated_db, workspace, FILE_NAME,
)
from tests.test_agent_endless_sky_review_workflow import (
    review_storage, BASE, replace_fixture_files,
)


def _target_path(client, es) -> Path:
    files = client.get(f"/api/project/{es.project_id}/files").json()
    return Path(next(f["file_path"] for f in files if f["file_id"] == es.file_id))


def test_external_output_observe_accept_preserves_review_distinction(client, es_translate_project):
    es = es_translate_project
    source = 'outfit "First Device"\n\tdescription "Carry <tons> tons."\n'
    initial_zh = 'outfit "First Device"\n\tdescription "携带<tons>吨。"\n'
    replace_fixture_files(client, es, {FILE_NAME: (source, initial_zh)})

    # Simulate an external human edit on disk (valid ES syntax & variables).
    target = _target_path(client, es)
    edited_zh = 'outfit "First Device"\n\tdescription "运载<tons>吨货物。"\n'
    target.write_text(edited_zh, encoding="utf-8")

    # 1. Observe detects drift without mutating archive or granting review coverage.
    obs_resp = client.post(BASE + "/outputs/observe", json={"project_id": es.project_id})
    assert obs_resp.status_code == 200, obs_resp.text
    obs = obs_resp.json()
    assert obs["files_with_drift"] == 1
    assert obs["files_blocked"] == 0
    file_obs = obs["files"][0]
    assert file_obs["can_accept"] is True
    assert file_obs["changed_count"] == 1
    assert file_obs["changed_entries"][0]["translation"] == "运载<tons>吨货物。"

    # GET observation returns the same immutable record.
    fetched = client.get(BASE + f"/outputs/{obs['observation_id']}", params={"project_id": es.project_id})
    assert fetched.status_code == 200
    assert fetched.json()["observation_id"] == obs["observation_id"]

    # 2. Unapproved accept is rejected.
    denied = client.post(BASE + "/outputs/accept", json={
        "project_id": es.project_id,
        "observation_id": obs["observation_id"],
        "actor": "admin",
        "idempotency_key": "acc-1",
        "approved": False,
    })
    assert denied.status_code == 409
    assert denied.json()["detail"]["code"] == "approval_required"

    # 3. Approved accept commits archive, replays idempotently, and does NOT grant review coverage.
    accept_body = {
        "project_id": es.project_id,
        "observation_id": obs["observation_id"],
        "actor": "admin",
        "idempotency_key": "acc-1",
        "approved": True,
    }
    accepted = client.post(BASE + "/outputs/accept", json=accept_body)
    assert accepted.status_code == 200, accepted.text
    receipt = accepted.json()
    assert receipt["accepted_entry_count"] == 1
    assert receipt["review_coverage_granted"] is False

    # Replay with same key returns identical receipt.
    replay = client.post(BASE + "/outputs/accept", json=accept_body)
    assert replay.status_code == 200
    assert replay.json() == receipt

    # Different actor with same idempotency key is rejected.
    conflict = client.post(BASE + "/outputs/accept", json={**accept_body, "actor": "other-admin"})
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "es_idempotency_conflict"

    # Re-observing after acceptance shows zero drift!
    post_obs = client.post(BASE + "/outputs/observe", json={"project_id": es.project_id}).json()
    assert post_obs["files_with_drift"] == 0

    # Coverage still marks the unit unreviewed (external output acceptance != full review).
    cov = client.get(BASE + "/coverage", params={"project_id": es.project_id}).json()
    assert cov["counts"] == {"unreviewed": 1}
    assert cov["complete"] is False


def test_external_output_blocks_structural_errors_and_stale_edits(client, es_translate_project):
    es = es_translate_project
    source = 'outfit "First Device"\n\tdescription "Carry <tons> tons."\n'
    initial_zh = 'outfit "First Device"\n\tdescription "携带<tons>吨。"\n'
    replace_fixture_files(client, es, {FILE_NAME: (source, initial_zh)})
    target = _target_path(client, es)

    # Structural error: dropped <tons> variable.
    target.write_text('outfit "First Device"\n\tdescription "运载货物。"\n', encoding="utf-8")
    obs_bad = client.post(BASE + "/outputs/observe", json={"project_id": es.project_id}).json()
    assert obs_bad["files_blocked"] == 1
    assert obs_bad["files"][0]["can_accept"] is False

    bad_accept = client.post(BASE + "/outputs/accept", json={
        "project_id": es.project_id,
        "observation_id": obs_bad["observation_id"],
        "actor": "admin",
        "idempotency_key": "acc-bad",
        "approved": True,
    })
    assert bad_accept.status_code == 409
    assert bad_accept.json()["detail"]["code"] == "es_external_output_structural_error"

    # Deterministic audit separates structural blockers from review queue.
    audit = client.get(BASE + "/audit", params={"project_id": es.project_id}).json()
    assert audit["structural_blocker_files"] == 1
    assert audit["review_work_queue"]["counts"] == {"unreviewed": 1}
    assert audit["external_output_drift"]["files_blocked"] == 1

    # Fix structural error, observe, then mutate file again -> stale rejection.
    target.write_text('outfit "First Device"\n\tdescription "运载<tons>吨。"\n', encoding="utf-8")
    obs_ok = client.post(BASE + "/outputs/observe", json={"project_id": es.project_id}).json()
    assert obs_ok["files_blocked"] == 0
    target.write_text('outfit "First Device"\n\tdescription "再次修改<tons>吨。"\n', encoding="utf-8")

    stale = client.post(BASE + "/outputs/accept", json={
        "project_id": es.project_id,
        "observation_id": obs_ok["observation_id"],
        "actor": "admin",
        "idempotency_key": "acc-stale",
        "approved": True,
    })
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "es_external_output_stale"
