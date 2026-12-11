import json
import sqlite3

from tests.test_agent_endless_sky_translate_job import (
    archive, client, es_translate_project, isolated_db, workspace, BLOCKED_SOURCE, GOOD_TRANSLATIONS,
)
from tests.test_agent_endless_sky_review_workflow import review_storage, BASE, create
from tests.test_agent_endless_sky_review_coverage import finish
from tests.test_agent_endless_sky_project_context import _context, bound_terms


def lookup(client, es):
    response = client.get(BASE + "/examples", params={"project_id": es.project_id, "source": BLOCKED_SOURCE,
                                                     "field_role": "blocked_message"})
    assert response.status_code == 200, response.text
    return response.json()["examples"]


def test_only_current_verified_reviews_become_examples_and_enter_prompt_evidence(client, es_translate_project):
    es = es_translate_project
    assert lookup(client, es) == []
    request, _ = finish(client, es, create(client, es))
    examples = lookup(client, es)
    assert len(examples) == 1
    assert examples[0]["target"] == GOOD_TRANSLATIONS[BLOCKED_SOURCE]
    assert examples[0]["reference_only"] is True
    assert examples[0]["origin"] == "remis_current_review"
    context = _context(client, es, BLOCKED_SOURCE)
    assert context["reviewed_translations"] == examples
    from scripts.core.services.endless_sky_translation_service import EndlessSkyTranslationService
    prompt = EndlessSkyTranslationService._build_prompt(
        BLOCKED_SOURCE, [], [], source_lang_name="English", target_lang_name="Chinese",
        current_translation=GOOD_TRANSLATIONS[BLOCKED_SOURCE], knowledge=context)
    assert "remis_current_review" in prompt and examples[0]["result_id"] in prompt
    assert client.post(BASE + "/rollback", json=request).status_code == 200
    assert lookup(client, es) == []


def test_changed_or_unaccepted_targets_are_not_recalled_as_reviewed_examples(client, es_translate_project):
    es = es_translate_project
    finish(client, es, create(client, es))
    assert lookup(client, es)
    es.zh_file.write_bytes(es.zh_file.read_bytes().replace(GOOD_TRANSLATIONS[BLOCKED_SOURCE].encode("utf-8"), b"unaccepted fixture"))
    assert lookup(client, es) == []
    scanned = client.post("/api/agent/endless-sky/scan", json={"project_id": es.project_id})
    assert scanned.status_code == 200, scanned.text
    files = client.get(f"/api/project/{es.project_id}/files").json()
    assert next(file for file in files if file["file_id"] == es.file_id)["status"] == "proofreading"



def test_frozen_context_rechecks_reviewed_examples_after_glossary_edit(client, bound_terms, isolated_db, archive):
    es = bound_terms
    batch = create(client, es)
    finish(client, es, batch)
    params = {"project_id": es.project_id}
    tasks = client.get(f"{BASE}/batches/{batch['id']}/tasks", params=params).json()["tasks"]
    for task in tasks:
        path = f"{BASE}/tasks/{task['id']}/context"
        response = client.get(path, params=params)
        assert response.status_code == 200, response.text
        context = response.json()["context"]
        if any(member["source"] == BLOCKED_SOURCE for member in context["members"]):
            break
    else:
        raise AssertionError("The review batch must contain the blocked-message fixture.")

    assert context["reviewed_translations"] == lookup(client, es)
    assert context["current_review_status"] == "available"
    assert client.get(path, params=params).json()["context"] == context

    connection = archive.connection
    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.execute("UPDATE translated_entries SET translated_text = 'uncommitted fixture'")
        assert client.get(path, params=params).json()["context"] == context
    finally:
        connection.rollback()

    with sqlite3.connect(isolated_db) as connection:
        connection.execute("UPDATE entries SET translations = ? WHERE entry_id = 'job'",
                           (json.dumps({"en": "job", "zh-CN": "工作"}),))
    updated = client.get(path, params=params).json()["context"]
    assert updated == {**context, "reviewed_translations": [], "current_review_status": "no_match"}
