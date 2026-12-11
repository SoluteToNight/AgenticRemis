from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from scripts.core.batch_artifacts import BatchArtifacts
from scripts.core.batch_project_guard import BatchProjectGuard
from scripts.core.services import translation_run_repository
from scripts.core.services.translation_run_repository import TranslationRunRepository
from scripts.core.services.translation_run_service import TranslationRunService
from scripts.routers import agent_translation_runs
from scripts.schemas.agent_batch import TermReleaseRequest
from tests.test_agent_batch_workflow import batch_environment


ROOT = "/api/agent/translation-runs"
SETTINGS = {"project_id": "project-mars", "source_version": "v1.2", "target_locale": "zh-CN",
            "style_guide": "Use the game's established interface terms."}


@pytest.fixture
def make_client(batch_environment):
    environment = batch_environment
    stored = environment["tmp_path"] / "runs"

    def build(*, raise_server_exceptions=True):
        service = TranslationRunService(
            TranslationRunRepository(stored / "runs.sqlite"), BatchArtifacts(stored / "artifacts"),
            environment["manager"], environment["archive"], stored / "output", environment["service"]().terms,
            BatchProjectGuard(environment["task_repository"]),
        )
        app = FastAPI()
        app.include_router(agent_translation_runs.router)
        app.dependency_overrides[agent_translation_runs.get_translation_run_service] = lambda: service
        return TestClient(app, raise_server_exceptions=raise_server_exceptions)

    return build


def create(client, **settings):
    response = client.post(ROOT, json={**SETTINGS, **settings})
    assert response.status_code == 200, response.text
    return response.json()


def claim(client, run_url, **settings):
    response = client.post(run_url + "/claim", json=settings)
    assert response.status_code == 200, response.text
    return response.json()["claim"]


def read_batch(client, run_url, claimed):
    batch_url = f"{run_url}/batches/{claimed['batch_id']}"
    lease = {"lease_token": claimed["lease_token"]}
    response = client.post(batch_url + "/read", json=lease)
    assert response.status_code == 200, response.text
    return batch_url, lease, response.json()


def test_game_adapter_can_supply_run_policy(make_client, monkeypatch):
    from scripts.app_settings import GAME_PROFILES_BY_ID
    from scripts.core.game_adapters import legacy, registry
    from scripts.core.game_adapters.translation_run_policy import RunPreparation, TranslationRunPolicy

    class FixturePolicy(TranslationRunPolicy):
        modes = frozenset({"full", "sample"})
        entry_keys = (*TranslationRunPolicy.entry_keys, "sample_row")

        def entry_metadata(self, entry):
            return {"sample_row": entry.metadata["row_index"]}

        async def prepare(self, manager, db_path, snapshot, settings):
            if settings["mode"] == "sample":
                snapshot["files"][0]["entries"] = snapshot["files"][0]["entries"][:1]
            return RunPreparation(terms=[{"concept_id": "concrete", "source": "Concrete",
                                          "translation": "混凝土"}], state={"fixture": True})

        def batch_evidence(self, snapshot, state, project):
            return lambda relative, entries, terms: {"sample_evidence": state}

        def validate_entry(self, entry, translation):
            return [] if translation.startswith("混凝土") else [{"code": "sample_term_required"}]

    class FixtureAdapter(legacy.LegacyAdapter):
        def __init__(self):
            super().__init__(GAME_PROFILES_BY_ID["surviving_mars"])

        def translation_run_policy(self):
            return FixturePolicy()

    monkeypatch.setattr(legacy, "FixtureAdapter", FixtureAdapter, raising=False)
    monkeypatch.setitem(registry.ADAPTER_FACTORIES, "surviving_mars", ("legacy", "FixtureAdapter"))
    client = make_client()
    result = create(client, mode="sample")
    assert result["adapter_policy"] == {"fixture": True}
    assert result["progress"]["entries"] == 1
    run_url = f"{ROOT}/{result['id']}"
    assert client.get(run_url + "/terminology", params={"query": "Concrete"}).json()["total"] == 1
    batch_url, lease, batch = read_batch(client, run_url, claim(client, run_url))
    assert batch["sample_evidence"] == {"fixture": True}
    entry = batch["entries"][0]
    assert isinstance(entry["sample_row"], int)
    response = client.post(batch_url + "/submit", json={
        **lease, "entries": [{"entry_id": entry["id"], "translation": "其他资源"}],
    })
    assert response.json()["retry"] == 1
    assert client.get(run_url + "/problems").json()["batches"][0]["entries"][0]["codes"] == [
        "sample_term_required",
    ]



def test_restart_resumes_only_failed_entries_and_applies_approved_result(make_client, batch_environment):
    client = make_client()
    run = create(client)
    run_url = f"{ROOT}/{run['id']}"
    assert run["progress"]["entries"] == 2
    assert run["apply_blockers"] == ["pending_entries"]
    assert "Concrete source" not in client.get(run_url).text
    assert client.post(run_url + "/apply/plan").status_code == 409

    claimed = claim(client, run_url)
    assert "entries" not in claimed
    batch_url, lease, payload = read_batch(client, run_url, claimed)
    first, second = payload["entries"]
    assert first["source"] == "Concrete source" and "context-a" in first["context"]
    assert payload["style_guide"] == SETTINGS["style_guide"]
    results = {**lease, "entries": [{"entry_id": first["id"], "translation": "混凝土资源"},
                                      {"entry_id": second["id"], "translation": ""}]}
    assert client.post(batch_url + "/submit", json=results).json() == {
        "batch_id": 1, "accepted": 1, "retry": 1, "needs_review": 0,
    }
    assert client.get(run_url).json()["progress"]["retry_entries"] == 1
    problems = client.get(run_url + "/problems").json()["batches"][0]["entries"]
    assert problems == [{"entry_id": second["id"], "codes": ["empty_output"], "needs_review": False}]
    client.close()

    resumed = make_client()
    assert create(resumed)["id"] == run["id"]
    assert resumed.get(ROOT, params={"project_id": SETTINGS["project_id"]}).json()["runs"][0]["id"] == run["id"]
    same_batch = claim(resumed, run_url)
    assert same_batch["batch_id"] == claimed["batch_id"]
    assert resumed.post(batch_url + "/submit", json=results).json()["accepted"] == 1
    results["entries"][0]["translation"] = "冲突结果"
    assert resumed.post(batch_url + "/submit", json=results).status_code == 409
    _, lease, payload = read_batch(resumed, run_url, same_batch)
    assert [item["id"] for item in payload["entries"]] == [second["id"]]
    assert [(item["id"], item["translation"]) for item in payload["reference_entries"]] == [(first["id"], "混凝土资源")]
    response = resumed.post(batch_url + "/submit", json={**lease, "entries": [
        {"entry_id": second["id"], "translation": "第二项资源"},
    ]})
    assert response.json()["accepted"] == 1
    ready = resumed.get(run_url).json()
    assert ready["apply_ready"] and ready["allowed_actions"] == ["plan_apply"]
    preview = resumed.post(run_url + "/apply/plan").json()
    assert resumed.get(run_url).json()["can_apply"] is True
    assert preview["entry_count"] == 2 and preview["archive_overwrite_count"] == 0
    application = {"apply_plan_id": preview["apply_plan_id"]}
    assert resumed.post(run_url + "/apply", json=application).status_code == 409
    assert batch_environment["manager"].registered_paths == []
    applied = resumed.post(run_url + "/apply", json={**application, "approved": True})
    assert applied.status_code == 200, applied.text
    assert applied.json()["apply_status"] == "applied"
    assert applied.json()["archived_entries"] == 2
    output = Path(applied.json()["output_paths"][0]) / "Game.csv"
    assert "1001,Concrete source,混凝土资源,voice-a,context-a" in output.read_text(encoding="utf-8")
    assert resumed.post(run_url + "/apply", json={**application, "approved": True}).json() == applied.json()


def test_concurrent_claims_and_expired_lease_fencing(make_client, monkeypatch):
    client = make_client()
    now = translation_run_repository.time.time()
    monkeypatch.setattr(translation_run_repository, "time", type("Clock", (), {"time": staticmethod(lambda: now)}))
    run = create(client, group_size=1)
    run_url = f"{ROOT}/{run['id']}"
    with ThreadPoolExecutor(max_workers=3) as workers:
        claims = list(workers.map(lambda _: claim(client, run_url, lease_seconds=30), range(3)))
    assert sorted(item["batch_id"] for item in claims if item) == [1, 2]
    first_lease = next(item for item in claims if item and item["batch_id"] == 1)
    batch_url, lease, payload = read_batch(client, run_url, first_lease)
    entry = payload["entries"][0]["id"]
    now += 31
    restarted = make_client()
    renewed_claim = claim(restarted, run_url)
    assert renewed_claim["batch_id"] == 1 and renewed_claim["lease_token"] != lease["lease_token"]
    assert restarted.post(batch_url + "/submit", json={**lease, "entries": [
        {"entry_id": entry, "translation": "已经过期"},
    ]}).json()["detail"]["code"] == "translation_lease_inactive"
    assert restarted.post(batch_url + "/release", json=lease).status_code == 409
    assert restarted.post(batch_url + "/release", json={"lease_token": renewed_claim["lease_token"]}).status_code == 200


def test_review_blocks_apply_and_same_version_with_changed_source_gets_new_snapshot(make_client, batch_environment):
    client = make_client()
    run = create(client, max_entry_attempts=1)
    run_url = f"{ROOT}/{run['id']}"
    batch_url, lease, payload = read_batch(client, run_url, claim(client, run_url))
    first, second = payload["entries"]
    assert client.post(batch_url + "/submit", json={**lease, "entries": [
        {"entry_id": first["id"], "translation": "", "review_note": "The glossary has two senses."},
        {"entry_id": "unknown", "translation": "无效"},
    ]}).status_code == 400
    result = client.post(batch_url + "/submit", json={**lease, "entries": [
        {"entry_id": first["id"], "translation": "资源", "review_note": "The glossary has two senses."},
        {"entry_id": second["id"], "translation": ""},
    ]}).json()
    assert result["needs_review"] == 2
    assert claim(client, run_url) is None
    assert client.get(run_url).json()["apply_blockers"] == ["review_required"]
    issue = client.get(batch_url + "/problems").json()["entries"][1]["problem"]
    assert "retry_limit_reached" in issue["codes"]
    review = {"entries": [{"entry_id": first["id"], "translation": "核定资源"},
                          {"entry_id": second["id"], "translation": "核定第二项"}]}
    assert client.post(batch_url + "/resolve", json=review).status_code == 409
    assert client.post(batch_url + "/resolve", json={**review, "approved": True}).json()["accepted"] == 2
    preview = client.post(run_url + "/apply/plan").json()

    source = batch_environment["source_file"]
    source.write_text(source.read_text(encoding="utf-8").replace("Second source", "Updated source"), encoding="utf-8")
    assert client.get(run_url).json()["apply_blockers"] == ["source_revision_conflict"]
    assert client.post(run_url + "/apply", json={"apply_plan_id": preview["apply_plan_id"], "approved": True}).status_code == 409
    replacement = create(client, max_entry_attempts=1)
    assert replacement["source_revision"] != run["source_revision"]
    assert replacement["id"] != run["id"] and replacement["progress"]["accepted"] == 0


def test_worker_gets_frozen_terms_and_verbatim_paradox_tokens(make_client, batch_environment):
    manager = batch_environment["manager"]
    manager.project["game_id"] = "victoria3"
    source = Path(manager.project["source_path"]) / "fixture_l_english.yml"
    original = 'Use $KEY$ for [GetName] and §Yhighlight§!.'
    source.write_text(f'l_english:\n demo.token:0 "{original}"\n', encoding="utf-8")
    manager.files[0]["file_path"] = str(source)
    term_release = batch_environment["service"]().terms.publish(TermReleaseRequest(
        game_id="victoria3", locale="zh-CN", version="test-1", maturity="approved", approved=True,
        terms=[{"concept_id": "highlight", "source": "highlight", "translation": "高亮", "sense": "Interface emphasis"}],
    ))
    client = make_client()
    run = create(client, term_release_id=term_release["id"])
    run_url = f"{ROOT}/{run['id']}"
    batch_url, lease, payload = read_batch(client, run_url, claim(client, run_url))
    entry = payload["entries"][0]
    assert entry["source"] == original
    assert payload["terms"][0]["translation"] == "高亮"
    dropped_tokens = client.post(batch_url + "/submit", json={**lease, "entries": [
        {"entry_id": entry["id"], "translation": "请使用普通文本。"},
    ]})
    assert dropped_tokens.json()["retry"] == 1
    _, renewed, _ = read_batch(client, run_url, claim(client, run_url))
    correct = client.post(batch_url + "/submit", json={**renewed, "entries": [
        {"entry_id": entry["id"], "translation": "使用 $KEY$ 表示 [GetName] 和 §Y高亮§!。"},
    ]})
    assert correct.json()["accepted"] == 1
    assert client.post(run_url + "/apply/plan").status_code == 200


def test_interrupted_archive_apply_recovers_using_same_plan(make_client, batch_environment):
    client = make_client(raise_server_exceptions=False)
    run = create(client)
    run_url = f"{ROOT}/{run['id']}"
    batch_url, lease, payload = read_batch(client, run_url, claim(client, run_url))
    results = [{"entry_id": entry["id"], "translation": f"火星资源 {entry['key']}"} for entry in payload["entries"]]
    assert client.post(batch_url + "/submit", json={**lease, "entries": results}).json()["accepted"] == 2
    preview = client.post(run_url + "/apply/plan").json()
    application = {"apply_plan_id": preview["apply_plan_id"], "approved": True}
    batch_environment["manager"].fail_next_registration = True
    assert client.post(run_url + "/apply", json=application).status_code == 500
    client.close()

    resumed = make_client()
    status = resumed.get(run_url).json()
    assert status["apply_status"] == "recovery_required"
    assert status["allowed_actions"] == ["recover_apply"]
    assert status["apply_plan_id"] == preview["apply_plan_id"]
    applied = resumed.post(run_url + "/apply", json=application).json()
    assert applied["apply_status"] == "applied" and applied["archived_entries"] == 2
    assert len(batch_environment["manager"].registered_paths) == 1


def test_run_uses_provisional_term_release_only_when_explicitly_allowed(make_client, batch_environment):
    term_release = batch_environment["service"]().terms.publish(TermReleaseRequest(
        game_id="surviving_mars", locale="zh-CN", version="test-provisional", maturity="provisional",
        approved=True, terms=[{"concept_id": "concrete", "source": "Concrete source",
                              "translation": "Concrete terminology", "sense": "Fixture interface label"}],
    ))
    client = make_client()
    settings = {**SETTINGS, "term_release_id": term_release["id"]}
    denied = client.post(ROOT, json=settings)
    assert denied.status_code == 409, denied.text
    run = create(client, term_release_id=term_release["id"], allow_provisional_terms=True)
    run_url = f"{ROOT}/{run['id']}"
    _, _, payload = read_batch(client, run_url, claim(client, run_url))
    assert [(term["source"], term["translation"]) for term in payload["terms"]] == [
        ("Concrete source", "Concrete terminology"),
    ]
