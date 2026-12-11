"""Project defaults and read-only evidence over the isolated ES HTTP stack."""
import json
import sqlite3

import pytest

from scripts.core.glossary_terminology_review import review_basis
from scripts.core.services.tm_reference_service import TmReferenceService
from scripts.core.services.endless_sky_knowledge_service import EndlessSkyKnowledgeService
from tests.test_agent_endless_sky_translate_job import (  # noqa: F401
    BLOCKED_SOURCE, DIALOG_SOURCE, FILE_NAME, NAME_SOURCE,
    archive, client, es_translate_project, isolated_db, workspace,
    _patch_provider, _scan, _issues,
)


@pytest.fixture
def bound_terms(es_translate_project, isolated_db):
    with sqlite3.connect(isolated_db) as connection:
        connection.execute(
            "INSERT INTO glossaries (glossary_id,game_id,name,is_main,sources,raw_metadata) "
            "VALUES (1,'endless_sky','ES reviewed',0,'[]','{}')")
        for identity, source, target, state in [
            ("job", "job", "任务", "reviewed"),
            ("candidate", "Intro", "候选", "candidate"),
            ("stale", "Fly", "旧译", "reviewed"),
        ]:
            detail = {"concept_id": identity, "sense": source, "locale": "zh-CN",
                      "review_state": state, "review_basis": review_basis(source, target, {"sense": source})}
            if identity == "stale":
                detail["review_basis"]["translation"] = "edited after review"
            connection.execute(
                "INSERT INTO entries (entry_id,glossary_id,translations,variants,raw_metadata) VALUES (?,1,?,'{}',?)",
                (identity, json.dumps({"en": source, "zh-CN": target}),
                 json.dumps({"source_text": source, "terminology": detail})))
        connection.execute("INSERT INTO project_glossary_bindings (project_id,glossary_id) VALUES (?,1)",
                           (es_translate_project.project_id,))
    return es_translate_project


def _context(client, es, source):
    from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
    key = next(entry.key for entry in EndlessSkyAdapter().parse(es.en_file).entries if entry.value == source)
    response = client.post("/api/agent/endless-sky/context", json={
        "project_id": es.project_id, "file_id": es.file_id, "key": key})
    assert response.status_code == 200, response.text
    return response.json()


def test_defaults_are_shared_by_scan_context_save_and_rescan(client, bound_terms):
    es = bound_terms
    scan = _scan(client, es)
    assert scan["project_context"]["glossary_ids"] == [1]
    assert scan["project_context"]["term_count"] == 1
    assert _issues(client, es, error_code="es.unregistered_english")["total"] >= 1
    context = _context(client, es, BLOCKED_SOURCE)
    assert context["related_terms"] == [{"term": "job", "rendering": "任务", "appears_in_source": True}]
    assert context["config_revision"] == scan["project_context"]["config_revision"]
    response = client.post("/api/agent/endless-sky/save", json={
        "project_id": es.project_id, "file_id": es.file_id, "approved": True,
        "base_revision": context["document_revision"], "config_revision": context["config_revision"],
        "source_revision": context["source_revision"],
        "entries": [{"key": context["key"], "translation": "暂时无法接受。"}]})
    assert response.status_code == 200, response.text
    assert any(row["error_code"] == "es.term_deviation" for row in response.json()["warnings"])
    assert _issues(client, es, error_code="es.term_deviation")["total"] == 1
    assert response.json()["config_revision"] == context["config_revision"]


def test_policy_persists_and_stale_context_is_rejected(client, bound_terms):
    es = bound_terms
    old = _context(client, es, DIALOG_SOURCE)
    before = es.zh_file.read_bytes()
    response = client.post(f"/api/project/{es.project_id}/config", json={
        "endless_sky": {"declared_retained": [DIALOG_SOURCE]}})
    assert response.status_code == 200, response.text
    assert client.get(f"/api/project/{es.project_id}/config").json()["endless_sky"]["declared_retained"] == [DIALOG_SOURCE]
    _scan(client, es)
    assert _issues(client, es, error_code="es.retained_english")["total"] == 1
    response = client.post("/api/agent/endless-sky/save", json={
        "project_id": es.project_id, "file_id": es.file_id, "approved": True,
        "base_revision": old["document_revision"], "config_revision": old["config_revision"],
        "source_revision": old["source_revision"],
        "entries": [{"key": old["key"], "translation": DIALOG_SOURCE}]})
    assert response.status_code == 409, response.text
    assert es.zh_file.read_bytes() == before


def test_bound_term_edit_invalidates_context_even_with_old_explicit_map(client, bound_terms, isolated_db):
    es = bound_terms
    old = _context(client, es, BLOCKED_SOURCE)
    before = es.zh_file.read_bytes()
    with sqlite3.connect(isolated_db) as connection:
        connection.execute("UPDATE entries SET translations = ? WHERE entry_id = 'job'",
                           (json.dumps({"en": "job", "zh-CN": "工作"}),))
    response = client.post("/api/agent/endless-sky/save", json={
        "project_id": es.project_id, "file_id": es.file_id, "approved": True,
        "base_revision": old["document_revision"], "config_revision": old["config_revision"],
        "source_revision": old["source_revision"],
        "glossary": {"job": "任务"},
        "entries": [{"key": old["key"], "translation": "任务"}]})
    assert response.status_code == 409, response.text
    assert es.zh_file.read_bytes() == before


def test_history_and_registered_references_reach_context_and_model(
        client, bound_terms, monkeypatch, tmp_path):
    es = bound_terms
    tm = TmReferenceService(str(tmp_path / "history.sqlite"))
    tm.import_variants([
        {"tm_variant_id": 1, "source": BLOCKED_SOURCE, "target": "历史审校译文", "content_status": "active"},
        {"tm_variant_id": 2, "source": BLOCKED_SOURCE, "target": "已淘汰译文", "content_status": "superseded"},
    ], "legacy.sqlite", "2026-11-16", progress_every=0)
    from scripts.core.services import endless_sky_knowledge_service as module
    monkeypatch.setattr(module, "TmReferenceService", lambda: tm)
    reference = tmp_path / "human_翻译依据.md"
    reference.write_text("# Naming\n\njob: project approved reference.", encoding="utf-8")
    (es.mod / ".remis_terminology_import_report.json").write_text(json.dumps({
        "reference_material": {"registered": [{"name": reference.name, "path": str(reference)}]}}), encoding="utf-8")
    history_before = (tmp_path / "history.sqlite").read_bytes()
    context = _context(client, es, BLOCKED_SOURCE)
    assert context["historical_translations"][0]["target"] == "历史审校译文"
    assert len(context["historical_translations"]) == 1
    assert "approved reference" in context["reference_material"][0]["excerpt"]
    prompts = []

    async def transport(prompt):
        prompts.append(prompt)
        return json.dumps(["你还不能接受这项任务。"])

    _patch_provider(monkeypatch, transport)
    response = client.post("/api/agent/endless-sky/translate-job", json={
        "project_id": es.project_id, "file_scope": [FILE_NAME], "limit": 1, "api_provider": "openai"})
    assert response.status_code == 200, response.text
    assert "历史审校译文" in prompts[0]
    assert "已淘汰译文" not in prompts[0]
    assert "approved reference" in prompts[0]
    assert "CURRENT TRANSLATION" in prompts[0] and "Preserve an accurate" in prompts[0]
    assert (tmp_path / "history.sqlite").read_bytes() == history_before
    assert _issues(client, es, error_code="es.term_deviation")["total"] == 0


def test_absent_history_is_not_created_and_evidence_is_bounded(tmp_path):
    missing = tmp_path / "missing.sqlite"
    service = EndlessSkyKnowledgeService(TmReferenceService(str(missing)))
    result = service.for_entry({"source_path": str(tmp_path)}, "human/hails.txt", "job", "dialog", [])
    assert result["historical_translations"] == []
    assert not missing.exists()
    assert len(service._excerpt("unrelated\n\n" + "job reference " * 10000, ["job"], 2000)) <= 2000


def test_request_reference_directory_does_not_make_save_revision_stale(client, bound_terms, tmp_path):
    es = bound_terms
    context = _context(client, es, BLOCKED_SOURCE)
    response = client.post("/api/agent/endless-sky/context", json={
        "project_id": es.project_id, "file_id": es.file_id, "key": context["key"],
        "reference_root": str(tmp_path)})
    assert response.status_code == 200, response.text
    assert response.json()["config_revision"] == context["config_revision"]
    response = client.post("/api/agent/endless-sky/save", json={
        "project_id": es.project_id, "file_id": es.file_id, "approved": True,
        "base_revision": context["document_revision"], "config_revision": response.json()["config_revision"],
        "source_revision": context["source_revision"],
        "entries": [{"key": context["key"], "translation": "任务"}]})
    assert response.status_code == 200, response.text


def test_unreadable_project_policy_aborts_scan_preserving_previous_issues(client, bound_terms):
    es = bound_terms
    scan = _scan(client, es)
    from pathlib import Path
    sidecar = Path(scan["sidecar_path"])
    before = sidecar.read_bytes()
    (es.mod / ".remis_project.json").write_text('{"config":', encoding="utf-8")
    response = client.post("/api/agent/endless-sky/scan", json={"project_id": es.project_id})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "es_invalid_project_policy"
    assert sidecar.read_bytes() == before


def test_conflicting_reviewed_renderings_are_reported_without_arbitration(client, bound_terms, isolated_db):
    es = bound_terms
    with sqlite3.connect(isolated_db) as connection:
        row = connection.execute("SELECT translations,raw_metadata FROM entries WHERE entry_id='job'").fetchone()
        translations, metadata = json.loads(row[0]), json.loads(row[1])
        translations["zh-CN"] = "工作"
        detail = metadata["terminology"]
        detail["concept_id"] = "other-job"
        detail["review_basis"] = review_basis("job", "工作", detail)
        connection.execute(
            "INSERT INTO entries (entry_id,glossary_id,translations,variants,raw_metadata) VALUES ('other-job',1,?,'{}',?)",
            (json.dumps(translations), json.dumps(metadata)))
    context = _scan(client, es)["project_context"]
    assert context["term_conflicts"] == ["job"]
    assert context["term_count"] == 0


def test_translation_job_rejects_policy_change_during_generation(client, bound_terms, monkeypatch):
    es = bound_terms
    before = es.zh_file.read_bytes()

    async def transport(prompt):
        policy_path = es.mod / ".remis_project.json"
        payload = json.loads(policy_path.read_text(encoding="utf-8"))
        payload["config"]["endless_sky"] = {"declared_retained": [DIALOG_SOURCE]}
        policy_path.write_text(json.dumps(payload), encoding="utf-8")
        return json.dumps(["任务"])

    _patch_provider(monkeypatch, transport)
    response = client.post("/api/agent/endless-sky/translate-job", json={
        "project_id": es.project_id, "file_scope": [FILE_NAME], "limit": 1, "api_provider": "openai"})
    assert response.status_code == 200, response.text
    assert response.json()["totals"] == {"saved": 0, "rejected": 0, "failed": 1}
    assert response.json()["entries"][0]["codes"] == ["proofreading_revision_conflict"]
    assert es.zh_file.read_bytes() == before


def test_project_context_extracts_shortened_previous_translation_as_forbidden():
    from scripts.core.services.endless_sky_project_context import EndlessSkyProjectContextService

    evidence = [
        {
            "translations": {"en": "Rand", "zh-CN": "兰德"},
            "variants": {"en": []},
            "metadata": {
                "source_text": "Rand",
                "terminology": {
                    "context_keys": ["es-slice:Republic/Planet.json"],
                    "evidence_refs": [
                        {"role": "es_slice_effective_selector", "selector": {"entity_type": "planet"}},
                    ],
                    "human_review": {"previous_translation": "兰德星"},
                },
            },
        },
        {
            "translations": {"en": "Tangled Shroud", "zh-CN": "纠缠帷幕"},
            "variants": {"en": []},
            "metadata": {
                "source_text": "Tangled Shroud",
                "terminology": {
                    "evidence_refs": [
                        {
                            "role": "es_slice_source_record",
                            "origin": "region.json",
                            "raw_term": {"zh": "纠缠帷幕", "policy": {"forbidden_forms": ["纠缠帷幕星"]}},
                        },
                    ],
                },
            },
        },
    ]
    meta = EndlessSkyProjectContextService._build_term_metadata(
        evidence, {"Rand": "兰德", "Tangled Shroud": "纠缠帷幕"},
    )
    assert meta["Rand"]["entity_type"] == "planet"
    assert meta["Rand"]["origin"] == "Republic/Planet.json"
    assert "兰德星" in meta["Rand"]["forbidden_forms"]
    assert "纠缠帷幕星" in meta["Tangled Shroud"]["forbidden_forms"]
