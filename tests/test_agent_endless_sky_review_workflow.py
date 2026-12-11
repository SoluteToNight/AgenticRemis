"""External reviewer results, Admin acceptance and verified application, offline."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import sqlite3

import pytest

from scripts.core.services.endless_sky_review_service import EndlessSkyReviewService
from tests.test_agent_endless_sky_translate_job import (  # noqa: F401
    archive, client, es_translate_project, isolated_db, workspace,
    BLOCKED_SOURCE, FILE_NAME, GOOD_TRANSLATIONS,
)
from tests.test_agent_endless_sky_project_context import bound_terms  # noqa: F401

BASE = "/api/agent/endless-sky/reviews"


@pytest.fixture(autouse=True)
def review_storage(tmp_path, monkeypatch):
    from scripts.routers import agent_endless_sky as agent_router
    from scripts.routers import agent_endless_sky_reviews as review_router
    from scripts.core.services import endless_sky_knowledge_service as knowledge_module
    from scripts.core.services.tm_reference_service import TmReferenceService
    monkeypatch.setattr(knowledge_module, "TmReferenceService", lambda: TmReferenceService(str(tmp_path / "history.sqlite")))
    factory = lambda: EndlessSkyReviewService(agent_router._service(), tmp_path / "agent_batch")
    monkeypatch.setattr(review_router, "_service", factory)
    monkeypatch.setattr(agent_router, "build_model_transport", lambda *args: pytest.fail("Unexpected model call"))
    return factory


def create(client, es, **changes):
    body = {"project_id": es.project_id, "approved": True, "actor": "admin",
            "idempotency_key": "batch-1", "file_scope": [FILE_NAME], **changes}
    response = client.post(BASE + "/batches", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def claim(client, es, batch, session="session"):
    response = client.post(BASE + "/claim", json={"project_id": es.project_id, "batch_id": batch["id"],
                                                "reviewer": "reviewer", "session_id": session})
    assert response.status_code == 200, response.text
    return response.json()


def submit_body(es, leased, action="accept_current", patch=None, key=None):
    task, context = leased["task"], leased["context"]
    return {"project_id": es.project_id, "task_id": task["id"], "reviewer": "reviewer",
            "session_id": task["session_id"], "attempt": task["attempt"], "action": action,
            "baseline": context["baseline"], "reason": "deterministic offline workflow fixture",
            "member_patch": patch or {}, "reviewed_member_keys": [member["key"] for member in context["members"]],
            "idempotency_key": key or f"result-{task['id']}-{task['attempt']}"}


def admin_body(es, batch, key):
    return {"project_id": es.project_id, "batch_id": batch["id"], "approved": True,
            "actor": "admin", "idempotency_key": key}


def replace_fixture_files(client, es, files):
    from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
    from scripts.core.game_adapters.workflow_bridge import MANIFEST, _manifest_text
    manifest = None
    for relative, (source, target) in files.items():
        source_path, target_path = es.mod / "data" / relative, es.mod / "zh_cn" / relative
        source_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        source_path.write_text(source, encoding="utf-8", newline="")
        target_path.write_text(target, encoding="utf-8", newline="")
        document = EndlessSkyAdapter().parse(source_path, {"project_root": str(es.mod), "source_root": str(es.mod),
                                                         "relative_path": relative})
        payload = json.loads(_manifest_text(es.mod / "zh_cn", document, "endless_sky",
                                            {relative: target}, {"code": "zh-CN"}))
        if manifest is None:
            manifest = payload
        else:
            manifest["files"][relative] = payload["files"][relative]
    (es.mod / "zh_cn" / MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    response = client.post(f"/api/project/{es.project_id}/config", json={"translation_dirs": [str(es.mod / "zh_cn")]})
    assert response.status_code == 200, response.text
    response = client.post(f"/api/project/{es.project_id}/upload-translations")
    assert response.status_code == 200, response.text


def test_reviewer_submit_and_admin_accept_do_not_write_until_application(client, es_translate_project):
    es = es_translate_project
    before = es.zh_file.read_bytes()
    source_hash = hashlib.sha256(es.en_file.read_bytes()).hexdigest()
    batch = create(client, es)
    assert batch["task_count"] == 3
    submitted = []
    while True:
        leased = claim(client, es, batch)
        if leased["task"] is None:
            break
        member = leased["context"]["members"][0]
        patch = {member["key"]: GOOD_TRANSLATIONS[BLOCKED_SOURCE]} if member["source"] == BLOCKED_SOURCE else {}
        body = submit_body(es, leased, "set_translation" if patch else "accept_current", patch)
        result = client.post(BASE + "/submit", json=body)
        assert result.status_code == 200, result.text
        assert result.json()["disposition"] == "submitted"
        assert client.post(BASE + "/submit", json=body).json() == result.json()
        submitted.append(result.json())
    assert len(submitted) == 3
    assert es.zh_file.read_bytes() == before
    accepted = client.post(BASE + "/accept", json=admin_body(es, batch, "accept-1"))
    assert accepted.status_code == 200, accepted.text
    assert es.zh_file.read_bytes() == before
    plan = client.post(BASE + "/plans", json=admin_body(es, batch, "plan-1"))
    assert plan.status_code == 200, plan.text
    assert len(plan.json()["files"]) == 1
    assert es.zh_file.read_bytes() == before
    request = {"project_id": es.project_id, "plan_id": plan.json()["id"], "approved": True}
    applied = client.post(BASE + "/apply", json=request)
    assert applied.status_code == 200, applied.text
    assert applied.json()["stage"] == "completed"
    assert GOOD_TRANSLATIONS[BLOCKED_SOURCE] in es.zh_file.read_text(encoding="utf-8")
    assert client.get(BASE + "/batches/" + batch["id"], params={"project_id": es.project_id}).json()["counts"] == {"applied": 3}
    assert client.post(BASE + "/apply", json=request).status_code == 200
    rolled = client.post(BASE + "/rollback", json=request)
    assert rolled.status_code == 200, rolled.text
    assert rolled.json()["stage"] == "rolled_back"
    assert es.zh_file.read_bytes() == before
    assert hashlib.sha256(es.en_file.read_bytes()).hexdigest() == source_hash


def test_stale_candidate_is_preserved_as_conflict_and_replay_is_stable(client, es_translate_project):
    es = es_translate_project
    batch = create(client, es)
    leased = claim(client, es, batch)
    body = submit_body(es, leased)
    es.en_file.write_bytes(es.en_file.read_bytes() + b"\n# upstream revision\n")
    response = client.post(BASE + "/submit", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["disposition"] == "conflict"
    assert response.json()["stale"]
    assert response.json()["snapshot_ref"] == leased["task"]["artifact_ref"]
    assert client.post(BASE + "/submit", json=body).json() == response.json()
    accepted = client.post(BASE + "/accept", json={**admin_body(es, batch, "accept-stale"),
                                                   "task_ids": [leased["task"]["id"]]})
    assert accepted.status_code == 409, accepted.text
    assert es.zh_file.read_bytes() == es.zh_bytes


def test_warm_validation_rejects_same_size_target_edits(client, es_translate_project):
    es = es_translate_project
    source = 'outfit "Fixture"\n\tdescription "original."\n'
    replace_fixture_files(client, es, {FILE_NAME: (source, source)})
    batch = create(client, es)
    leased = claim(client, es, batch)
    target = es.zh_file
    stat = target.stat()
    altered = target.read_bytes().replace(b"original.", b"modified.")
    assert len(altered) == stat.st_size
    target.write_bytes(altered)
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    result = client.post(BASE + "/submit", json=submit_body(es, leased))
    assert result.status_code == 200, result.text
    assert result.json()["disposition"] == "conflict"
    assert target.read_bytes() == altered


def test_warm_validation_still_verifies_persisted_topology(client, es_translate_project, review_storage):
    es = es_translate_project
    batch = create(client, es)
    leased = claim(client, es, batch)
    artifacts = review_storage().artifacts
    frozen = artifacts.get(leased["task"]["artifact_ref"])
    artifact = artifacts.path(frozen["unit"]["context_artifacts"][0])
    artifact.write_bytes(b"{}")
    result = client.post(BASE + "/submit", json=submit_body(es, leased))
    assert result.status_code == 200, result.text
    assert result.json()["disposition"] == "conflict"
    assert result.json()["stale"] == "A persisted artifact changed."


def test_managed_review_uses_exact_single_file_discovery(client, es_translate_project, review_storage, monkeypatch):
    from scripts.core.game_adapters.endless_sky_review_discovery import locate_review_translation
    from scripts.core.game_adapters.workflow_bridge import MANIFEST

    es = es_translate_project
    batch = create(client, es)
    service = review_storage()
    project = {"game_id": "endless_sky", "source_path": str(es.mod),
               "translation_dirs": [str(es.mod / "zh_cn")]}
    expected = {"file_id": es.file_id, "file_path": str(es.zh_file), "file_type": "translation"}
    assert locate_review_translation(project, es.file_id, FILE_NAME) == expected
    assert locate_review_translation(project, es.file_id, "../data/" + FILE_NAME) is None
    nested_manifest = es.mod / "zh_cn" / "nested" / MANIFEST
    nested_manifest.parent.mkdir()
    nested_manifest.write_text("broken manifest", encoding="utf-8")
    assert locate_review_translation(project, es.file_id, FILE_NAME) is None
    nested_manifest.unlink()

    manager_type = type(service.agent.proofreading.project_manager)
    def unexpected_discovery(*args):
        pytest.fail("A managed review claim or submission should locate its file directly.")
    monkeypatch.setattr(manager_type, "get_project_files", unexpected_discovery)
    leased = claim(client, es, batch)
    response = client.post(BASE + "/submit", json=submit_body(es, leased))
    assert response.status_code == 200, response.text
    assert response.json()["disposition"] == "submitted"


def test_defer_retract_and_expired_lease_do_not_apply(client, es_translate_project, review_storage):
    es = es_translate_project
    batch = create(client, es)
    leased = claim(client, es, batch)
    body = submit_body(es, leased, "defer")
    body["reviewed_member_keys"] = []
    deferred = client.post(BASE + "/submit", json=body)
    assert deferred.status_code == 200, deferred.text
    retracted = client.post(BASE + "/retract", json={"project_id": es.project_id, "task_id": leased["task"]["id"],
                                                    "approved": True, "actor": "admin", "reason": "evidence clarified"})
    assert retracted.status_code == 200, retracted.text
    history = client.get(BASE + f"/tasks/{leased['task']['id']}/history", params={"project_id": es.project_id})
    assert history.status_code == 200, history.text
    assert history.json()["results"][0]["action"] == "defer"
    assert history.json()["retractions"][0]["reason"] == "evidence clarified"
    original = client.get(BASE + "/results/" + deferred.json()["id"], params={"project_id": es.project_id})
    assert original.status_code == 200 and original.json() == deferred.json()
    again = claim(client, es, batch)
    service = review_storage()
    with service.repository.transaction() as connection:
        connection.execute("UPDATE es_review_tasks SET lease_until=0 WHERE id=?", (again["task"]["id"],))
    rejected = client.post(BASE + "/submit", json=submit_body(es, again))
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["detail"]["code"] == "review_lease_invalid"
    assert es.zh_file.read_bytes() == es.zh_bytes


def test_group_pagination_requires_explicit_confirmation_of_all_members(client, es_translate_project):
    es = es_translate_project
    from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
    adapter = EndlessSkyAdapter()
    key = next(entry.key for entry in adapter.parse(es.en_file).entries if entry.value == BLOCKED_SOURCE)
    batch = create(client, es, member_keys=[key])
    leased = claim(client, es, batch)
    bad = submit_body(es, leased)
    bad["reviewed_member_keys"] = []
    response = client.post(BASE + "/submit", json=bad)
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "review_members_incomplete"
    assert client.post(BASE + "/submit", json=submit_body(es, leased)).status_code == 200


def test_batch_and_task_identities_cannot_be_read_through_another_project(client, es_translate_project):
    es = es_translate_project
    batch = create(client, es)
    leased = claim(client, es, batch)
    response = client.get(BASE + "/tasks/" + leased["task"]["id"] + "/context", params={"project_id": "other"})
    assert response.status_code == 404, response.text
    response = client.get(BASE + "/batches/" + batch["id"], params={"project_id": "other"})
    assert response.status_code == 404, response.text


def test_long_description_pages_are_complete_and_partial_confirmation_is_rejected(client, es_translate_project):
    es = es_translate_project
    source = 'outfit "Fixture"\n' + ''.join(f'\tdescription "paragraph {index}"\n' for index in range(12))
    replace_fixture_files(client, es, {FILE_NAME: (source, source)})
    from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
    first_key = EndlessSkyAdapter().parse(es.en_file).entries[0].key
    batch = create(client, es, member_keys=[first_key])
    assert batch["task_count"] == 1
    leased = claim(client, es, batch)
    assert leased["context"]["member_count"] == 12
    task_id = leased["task"]["id"]
    first = client.get(BASE + f"/tasks/{task_id}/context", params={"project_id": es.project_id, "limit": 5}).json()
    assert first["context"]["truncated"] is True
    assert first["context"]["next_offset"] == 5
    body = submit_body(es, first)
    rejected = client.post(BASE + "/submit", json=body)
    assert rejected.status_code == 422, rejected.text
    body["reviewed_member_keys"] = []
    for offset in (0, 5, 10):
        page = client.get(BASE + f"/tasks/{task_id}/context",
                          params={"project_id": es.project_id, "offset": offset, "limit": 5}).json()
        body["reviewed_member_keys"].extend(member["key"] for member in page["context"]["members"])
    assert len(body["reviewed_member_keys"]) == 12
    accepted = client.post(BASE + "/submit", json=body)
    assert accepted.status_code == 200, accepted.text


def test_large_groups_can_confirm_complete_review_with_small_page_receipts(client, es_translate_project):
    es = es_translate_project
    source = 'outfit "Fixture"\n' + ''.join(f'\tdescription "paragraph {index}"\n' for index in range(101))
    replace_fixture_files(client, es, {FILE_NAME: (source, source)})
    batch = create(client, es)
    leased = claim(client, es, batch)
    assert leased["context"]["truncated"] is True
    body = submit_body(es, leased)
    body["reviewed_member_keys"] = []
    body["reviewed_pages"] = [leased["context"]["member_page_receipt"]]
    rejected = client.post(BASE + "/submit", json=body)
    assert rejected.status_code == 422, rejected.text
    remaining = client.get(BASE + f"/tasks/{leased['task']['id']}/context",
                           params={"project_id": es.project_id, "offset": 100}).json()
    body["reviewed_pages"].append(remaining["context"]["member_page_receipt"])
    assert len(json.dumps(body["reviewed_pages"])) < 300
    accepted = client.post(BASE + "/submit", json=body)
    assert accepted.status_code == 200, accepted.text
    assert len(accepted.json()["values"]) == 101


def test_cross_file_phrase_cycles_and_replacements_are_frozen(client, es_translate_project):
    es = es_translate_project
    source = 'phrase "first"\n\tword\n\t\t"${second}"\n\treplace\n\t\t"a e" "an e"\n'
    other = 'phrase "second"\n\tword\n\t\t"${first}" 2\n'
    replace_fixture_files(client, es, {FILE_NAME: (source, source), "other.txt": (other, other)})
    batch = create(client, es)
    leased = claim(client, es, batch)
    frozen = client.get(BASE + f"/tasks/{leased['task']['id']}/context", params={"project_id": es.project_id}).json()
    runtime = client.get(BASE + f"/tasks/{leased['task']['id']}/dependencies",
                         params={"project_id": es.project_id}).json()["dependencies"]
    assert any(item["role"] == "source_inventory" for item in runtime)
    from scripts.routers import agent_endless_sky_reviews as router
    service = router._service()
    snapshot = service.artifacts.get(leased["task"]["artifact_ref"])
    runtime_context = service.snapshots.runtime(snapshot)
    assert len(runtime_context["definitions"]) == 2
    assert runtime_context["cycles"]
    for digest in runtime_context["definitions"]:
        response = client.get(BASE + f"/tasks/{leased['task']['id']}/runtime/{digest}",
                              params={"project_id": es.project_id})
        assert response.status_code == 200, response.text
    (es.mod / "data" / "other.txt").write_text(other.replace('"${first}" 2', '"${first}" 3'), encoding="utf-8")
    response = client.post(BASE + "/submit", json=submit_body(es, leased))
    assert response.status_code == 200, response.text
    assert response.json()["disposition"] == "conflict"


def test_same_name_news_definitions_and_new_runtime_files_are_dependencies(client, es_translate_project, review_storage):
    es = es_translate_project
    source = 'news "bulletin"\n\tname\n\t\tword\n\t\t\t"Title"\n\tmessage\n\t\tword\n\t\t\t"Body"\n\tto show\n\t\thas "flag"\n'
    extension = 'news "bulletin"\n\tadd message\n\t\tword\n\t\t\t"Extra"\n'
    replace_fixture_files(client, es, {FILE_NAME: (source, source), "extension.txt": (extension, extension)})
    batch = create(client, es)
    leased = claim(client, es, batch)
    snapshot = review_storage().artifacts.get(leased["task"]["artifact_ref"])
    runtime_context = review_storage().snapshots.runtime(snapshot)
    assert len(runtime_context["definitions"]) == 2
    definitions = [review_storage().artifacts.get(digest) for digest in runtime_context["definitions"]]
    assert any(node["tokens"] == ["add", "message"] for definition in definitions for node in definition["source_nodes"])
    assert any(node["tokens"] == ["has", "flag"] for definition in definitions for node in definition["source_nodes"])
    (es.mod / "data" / "new-definition.txt").write_text(extension, encoding="utf-8")
    response = client.post(BASE + "/submit", json=submit_body(es, leased))
    assert response.status_code == 200, response.text
    assert response.json()["disposition"] == "conflict"


def test_term_policy_evidence_is_frozen_and_versioned_even_without_rendering_change(
        client, bound_terms, isolated_db):
    es = bound_terms
    from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
    key = next(entry.key for entry in EndlessSkyAdapter().parse(es.en_file).entries if entry.value == BLOCKED_SOURCE)
    batch = create(client, es, member_keys=[key])
    leased = claim(client, es, batch)
    assert any(item["term"] == "job" for item in leased["context"]["related_terms"])
    with sqlite3.connect(isolated_db) as connection:
        row = connection.execute("SELECT raw_metadata FROM entries WHERE entry_id='job'").fetchone()
        metadata = json.loads(row[0])
        metadata["terminology"]["evidence_refs"] = [{"role": "policy", "selector": {"entity_type": "mission"}}]
        connection.execute("UPDATE entries SET raw_metadata=? WHERE entry_id='job'", (json.dumps(metadata),))
    response = client.post(BASE + "/submit", json=submit_body(es, leased))
    assert response.status_code == 200, response.text
    assert response.json()["disposition"] == "conflict"


def test_related_entity_description_is_available_as_frozen_l2_evidence(client, es_translate_project):
    es = es_translate_project
    source = 'outfit "Fixture"\n\tdescription "This refers to Related Device."\n'
    related = 'outfit "Related Device"\n\tdescription "Related specification."\n'
    replace_fixture_files(client, es, {FILE_NAME: (source, source), "related.txt": (related, related)})
    batch = create(client, es)
    leased = claim(client, es, batch)
    references = leased["context"]["runtime_context"]["related"]
    assert references
    evidence = client.get(BASE + f"/tasks/{leased['task']['id']}/runtime/{references[0]}",
                          params={"project_id": es.project_id})
    assert evidence.status_code == 200, evidence.text
    assert evidence.json()["identity"] == "Related Device"
    assert any("Related specification." in node["raw_line"] for node in evidence.json()["source_nodes"])


def test_runtime_freeze_rejects_a_source_change_during_catalog_creation(
        client, es_translate_project, monkeypatch):
    es = es_translate_project
    source = 'phrase "fixture"\n\tword\n\t\t"Text"\n'
    replace_fixture_files(client, es, {FILE_NAME: (source, source)})
    from scripts.core.batch_artifacts import BatchArtifacts
    original = BatchArtifacts.put
    changed = []

    def mutate(self, value):
        result = original(self, value)
        if isinstance(value, dict) and value.get("root_type") == "phrase" and not changed:
            changed.append(True)
            es.en_file.write_bytes(es.en_file.read_bytes() + b"\n# changed during freeze\n")
        return result

    monkeypatch.setattr(BatchArtifacts, "put", mutate)
    response = client.post(BASE + "/batches", json={"project_id": es.project_id, "approved": True,
                                                   "actor": "admin", "idempotency_key": "freeze-race",
                                                   "file_scope": [FILE_NAME]})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "review_dependency_stale"


def test_explicit_empty_selections_never_expand_scope(client, es_translate_project):
    es = es_translate_project
    for changes in ({"file_scope": []}, {"member_keys": []}):
        response = client.post(BASE + "/batches", json={"project_id": es.project_id, "approved": True,
                                                       "actor": "admin", "idempotency_key": "empty",
                                                       "file_scope": [FILE_NAME], **changes})
        assert response.status_code == 422, response.text
    batch = create(client, es)
    leased = claim(client, es, batch)
    assert client.post(BASE + "/submit", json=submit_body(es, leased)).status_code == 200
    response = client.post(BASE + "/accept", json={**admin_body(es, batch, "empty-accept"), "task_ids": []})
    assert response.status_code == 422, response.text
    assert client.get(BASE + f"/batches/{batch['id']}", params={"project_id": es.project_id}).json()["counts"]["submitted"] == 1


def test_accept_current_without_any_issue_is_a_real_review_result(client, es_translate_project):
    es = es_translate_project
    source = 'outfit "Fixture"\n\tdescription "<player>"\n\tdescription "<ship>"\n'
    replace_fixture_files(client, es, {FILE_NAME: (source, source)})
    batch = create(client, es)
    issues = client.get("/api/agent/endless-sky/issues", params={"project_id": es.project_id}).json()
    assert issues["total"] == 0
    leased = claim(client, es, batch)
    response = client.post(BASE + "/submit", json=submit_body(es, leased))
    assert response.status_code == 200, response.text
    assert response.json()["action"] == "accept_current"
    assert len(response.json()["values"]) == 2


def test_source_change_after_acceptance_prevents_plan_and_keeps_translations(client, es_translate_project):
    es = es_translate_project
    batch = create(client, es)
    leased = claim(client, es, batch)
    assert client.post(BASE + "/submit", json=submit_body(es, leased)).status_code == 200
    assert client.post(BASE + "/accept", json=admin_body(es, batch, "accept")).status_code == 200
    es.en_file.write_bytes(es.en_file.read_bytes() + b"\n# changed before application planning\n")
    response = client.post(BASE + "/plans", json=admin_body(es, batch, "plan"))
    assert response.status_code == 409, response.text
    assert es.zh_file.read_bytes() == es.zh_bytes


def test_cross_file_application_rebases_owned_dependency_updates_and_rolls_back(client, es_translate_project):
    es = es_translate_project
    first = 'phrase "first"\n\tword\n\t\t"First ${second}"\n'
    second = 'phrase "second"\n\tword\n\t\t"Second ${first}" 2\n'
    replace_fixture_files(client, es, {FILE_NAME: (first, first), "other.txt": (second, second)})
    original = {str(path): path.read_bytes() for path in (es.mod / "zh_cn").rglob("*.txt")}
    batch = create(client, es, file_scope=None)
    assert batch["task_count"] == 2
    for _ in range(2):
        leased = claim(client, es, batch)
        patch = {member["key"]: "fixture " + member["target"] for member in leased["context"]["members"]}
        response = client.post(BASE + "/submit", json=submit_body(es, leased, "set_translation", patch))
        assert response.status_code == 200, response.text
    assert client.post(BASE + "/accept", json=admin_body(es, batch, "accept")).status_code == 200
    planned = client.post(BASE + "/plans", json=admin_body(es, batch, "plan"))
    assert planned.status_code == 200, planned.text
    assert len(planned.json()["files"]) == 2
    request = {"project_id": es.project_id, "plan_id": planned.json()["id"], "approved": True}
    applied = client.post(BASE + "/apply", json=request)
    assert applied.status_code == 200, applied.text
    assert applied.json()["stage"] == "completed"
    assert len(applied.json()["outputs"]) == 2
    rollback = client.post(BASE + "/rollback", json=request)
    assert rollback.status_code == 200, rollback.text
    assert rollback.json()["stage"] == "rolled_back"
    assert all(Path(path).read_bytes() == content for path, content in original.items())


def test_hard_exit_after_file_save_before_plan_receipt_is_recovered(
        client, es_translate_project, review_storage, isolated_db, tmp_path):
    es = es_translate_project
    batch = create(client, es)
    for _ in range(3):
        leased = claim(client, es, batch)
        assert client.post(BASE + "/submit", json=submit_body(es, leased)).status_code == 200
    assert client.post(BASE + "/accept", json=admin_body(es, batch, "accept")).status_code == 200
    plan = client.post(BASE + "/plans", json=admin_body(es, batch, "plan")).json()
    storage = review_storage().repository.path.parent
    driver = r'''
import asyncio,os,sys
from scripts.core import archive_manager as module
from scripts.core.db_manager import db_manager
from scripts.core.project_manager import ProjectManager
from scripts.core.repositories.project_repository import ProjectRepository
from scripts.core.services.file_service import FileService
from scripts.core.services.proofreading_service import ProofreadingService
from scripts.core.services.endless_sky_agent_service import EndlessSkyAgentService
from scripts.core.services.endless_sky_review_service import EndlessSkyReviewService
from scripts.core.services.endless_sky_review_application import EndlessSkyReviewApplication
from scripts.core.endless_sky_review_repository import EndlessSkyReviewRepository
module.MODS_CACHE_DB_PATH=sys.argv[2]
archive=module.ArchiveManager();archive.initialize_database()
db_manager.db_path=sys.argv[1]
manager=ProjectManager(file_service=FileService(),project_repository=ProjectRepository(sys.argv[1]),db_path=sys.argv[1])
reviews=EndlessSkyReviewService(EndlessSkyAgentService(ProofreadingService(manager,archive)),sys.argv[3])
original=EndlessSkyReviewRepository.put
def crash(self,kind,body):
    if kind=='es_review_apply' and body['stage']=='applying' and body['outputs']:os._exit(73)
    return original(self,kind,body)
EndlessSkyReviewRepository.put=crash
asyncio.run(EndlessSkyReviewApplication(reviews).apply(sys.argv[4],sys.argv[5]))
'''
    process = subprocess.run([sys.executable, "-c", driver, str(isolated_db), str(es.workspace.tmp_path / "archive.sqlite"),
                              str(storage), es.project_id, plan["id"]], cwd=Path(__file__).resolve().parents[1],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45,
                             env=os.environ.copy())
    assert process.returncode == 73, process.stderr
    blocked = client.post(BASE + "/batches", json={"project_id": es.project_id, "approved": True,
                                                 "actor": "admin", "idempotency_key": "blocked-during-recovery",
                                                 "file_scope": [FILE_NAME]})
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"]["code"] == "es_review_recovery_required"
    assert blocked.json()["detail"]["plan_id"] == plan["id"]
    response = client.post(BASE + "/apply", json={"project_id": es.project_id, "plan_id": plan["id"], "approved": True})
    assert response.status_code == 200, response.text
    assert response.json()["stage"] == "completed"
    assert len(list((es.mod / ".remis_es_operations").glob("es_save_*.json"))) == 1
