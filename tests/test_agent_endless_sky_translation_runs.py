"""End-to-end tests for Endless Sky over /api/agent/translation-runs.

Verifies:
- Main agent creates a frozen ES translation run, claims batches, dispatches leases,
  and worker subagents read context + submit translations directly.
- ES project reviewed terminology is automatically discovered without requiring a
  manual term_release_id, including anti-confusion disambiguation markers for
  conflicting term surfaces (e.g. Bounty: 赏金 vs 丰饶星).
- Workers can dynamically query GET /{run_id}/terminology?query=...
- ES structural guardrails (variable preservation, es-v2 backslash escapes, quote
  conflicts, legal empty word slots, declared_retained) are enforced on submit.
- Approved apply renders valid ES .txt output and archives translations cleanly.
"""
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from scripts.core.archive_manager import ArchiveManager
from scripts.core.batch_artifacts import BatchArtifacts
from scripts.core.term_release_service import TermReleaseService
from scripts.core.services.translation_run_repository import TranslationRunRepository
from scripts.core.services.translation_run_service import TranslationRunService
from scripts.routers import agent_translation_runs

ROOT = "/api/agent/translation-runs"


class FakeESManager:
    def __init__(self, project, files):
        self.project = project
        self.files = files
        self.registered_paths = []

    async def get_project(self, project_id):
        return self.project if project_id == self.project["project_id"] else None

    async def get_project_files(self, project_id):
        return list(self.files) if project_id == self.project["project_id"] else []

    async def add_translation_path(self, project_id, path):
        assert project_id == self.project["project_id"]
        self.registered_paths.append(path)
        for item in sorted(Path(path).rglob("*.txt")):
            self.files.append({"file_id": f"tr_{item.name}", "file_path": str(item), "file_type": "translation"})


def _init_es_glossary_db(db_path: Path, project_id: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE glossaries (
            glossary_id INTEGER PRIMARY KEY,
            game_id TEXT,
            raw_metadata TEXT
        );
        CREATE TABLE project_glossary_bindings (
            project_id TEXT,
            glossary_id INTEGER
        );
        CREATE TABLE entries (
            entry_id INTEGER PRIMARY KEY,
            glossary_id INTEGER,
            translations TEXT,
            variants TEXT,
            raw_metadata TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO glossaries (glossary_id, game_id, raw_metadata) VALUES (1, 'endless_sky', ?)",
        (json.dumps({"terminology_locale": "zh-CN"}),),
    )
    conn.execute(
        "INSERT INTO project_glossary_bindings (project_id, glossary_id) VALUES (?, 1)",
        (project_id,),
    )
    from scripts.core.glossary_terminology_entry import review_basis

    def _entry_row(entry_id, source, zh, sense, state, tags, aliases=None):
        aliases = list(aliases or [])
        detail = {
            "locale": "zh-CN",
            "review_state": state,
            "sense": sense,
        }
        detail["review_basis"] = review_basis(source, zh, detail)
        if aliases:
            detail["alias_review_basis"] = aliases
        return (
            entry_id,
            1,
            json.dumps({"en": source, "zh-CN": zh}, ensure_ascii=False),
            json.dumps({"en": aliases}, ensure_ascii=False),
            json.dumps({
                "source_text": source,
                "terminology": detail,
                "endless_sky": {"tags": tags},
            }, ensure_ascii=False),
        )

    rows = [
        _entry_row(101, "Bounty", "赏金", "Faction / government bounty", "reviewed", ["Faction", "Government"]),
        _entry_row(102, "Bounty", "丰饶星", "Planet in Republic space", "reviewed", ["Planet", "Republic"]),
        _entry_row(103, "Heliarch", "日政司", "Coalition governing order", "approved", ["Coalition", "Faction"], ["Heliarchs"]),
    ]
    conn.executemany(
        "INSERT INTO entries (entry_id, glossary_id, translations, variants, raw_metadata) VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()


@pytest.fixture
def es_run_env(tmp_path, monkeypatch):
    import scripts.core.archive_manager as am_module
    source_root = tmp_path / "source"
    data_dir = source_root / "data"
    data_dir.mkdir(parents=True)
    mission_file = data_dir / "missions.txt"
    mission_file.write_text(
        'mission "Bounty Patrol"\n'
        '\tdescription "Visit Bounty and report to the Heliarch on <planet>.\\tCarry <tons> tons."\n'
        '\ton offer\n'
        '\t\tconversation\n'
        '\t\t\t"OK"\n'
        'phrase "empty slot"\n'
        '\tword\n'
        '\t\t"hello"\n',
        encoding="utf-8",
    )
    (source_root / ".remis_project.json").write_text(
        json.dumps({"config": {"endless_sky": {"declared_retained": ["OK"]}}}),
        encoding="utf-8",
    )
    db_path = tmp_path / "remis.sqlite"
    _init_es_glossary_db(db_path, "es-proj-1")

    archive_db = tmp_path / "archive.sqlite"
    monkeypatch.setattr(am_module, "MODS_CACHE_DB_PATH", str(archive_db))
    archive = ArchiveManager()
    archive.initialize_database()
    manager = FakeESManager(
        {"project_id": "es-proj-1", "name": "ES Demo", "game_id": "endless_sky",
         "source_path": str(source_root), "source_language": "en"},
        [{"file_id": "f_missions", "file_path": str(mission_file), "file_type": "source"}],
    )
    storage = tmp_path / "runs_storage"
    output_root = tmp_path / "outputs"

    def build_service():
        repo = TranslationRunRepository(storage / "runs.sqlite")
        artifacts = BatchArtifacts(storage / "artifacts")
        terms = TermReleaseService(repo, artifacts)
        return TranslationRunService(repo, artifacts, manager, archive, output_root, terms, db_path=str(db_path))

    app = FastAPI()
    app.include_router(agent_translation_runs.router)
    app.dependency_overrides[agent_translation_runs.get_translation_run_service] = build_service
    yield TestClient(app), manager, output_root
    archive.close()


def test_es_translation_run_disambiguation_guardrails_and_apply(es_run_env):
    client, manager, _ = es_run_env
    created = client.post(ROOT, json={
        "project_id": "es-proj-1",
        "source_version": "0.10.14",
        "target_locale": "zh-CN",
        "style_guide": "Keep Endless Sky lore consistent.",
    })
    assert created.status_code == 200, created.text
    run = created.json()
    run_id = run["id"]
    assert run["es_policy"]["term_conflicts"] == ["Bounty"]
    assert run["es_policy"]["declared_retained"] == ["OK"]

    # Agent terminology lookup exposes disambiguation metadata for conflicting surface "Bounty".
    term_resp = client.get(f"{ROOT}/{run_id}/terminology", params={"query": "Bounty"})
    assert term_resp.status_code == 200
    bounty_terms = term_resp.json()["terms"]
    assert len(bounty_terms) == 2
    assert all(item.get("ambiguous") is True and item.get("disambiguation_required") is True for item in bounty_terms)
    assert all(item.get("conflicting_renderings") == ["丰饶星", "赏金"] for item in bounty_terms)

    # Main agent claims batch and hands lease to worker subagent.
    claim = client.post(f"{ROOT}/{run_id}/claim", json={"lease_seconds": 300}).json()["claim"]
    assert claim is not None
    batch_url = f"{ROOT}/{run_id}/batches/{claim['batch_id']}"
    payload = client.post(f"{batch_url}/read", json={"lease_token": claim["lease_token"]}).json()

    # Worker receives both Bounty disambiguation senses AND Heliarch term automatically.
    sources_seen = [t["source"] for t in payload["terms"]]
    assert sources_seen.count("Bounty") == 2
    assert "Heliarch" in sources_seen

    by_source = {e["source"]: e for e in payload["entries"]}
    desc_entry = next(e for s, e in by_source.items() if "Visit Bounty" in s)
    ok_entry = by_source["OK"]
    word_entry = by_source["hello"]
    assert word_entry.get("field_role") == "phrase_word"

    # Submit: bad escape (\t dropped) on desc_entry triggers retry; OK (declared_retained)
    # and legal empty string on phrase word slot both pass immediately.
    first_submit = client.post(f"{batch_url}/submit", json={
        "lease_token": claim["lease_token"],
        "entries": [
            {"entry_id": desc_entry["id"], "translation": "前往丰饶星并向<planet>上的日政司报告。携带<tons>吨货物。"},
            {"entry_id": ok_entry["id"], "translation": "OK"},
            {"entry_id": word_entry["id"], "translation": ""},
        ],
    })
    assert first_submit.status_code == 200, first_submit.text
    receipt1 = first_submit.json()
    assert receipt1["accepted"] == 2
    assert receipt1["retry"] == 1

    # Re-claim retry batch: only desc_entry remains pending, others are reference_entries.
    claim2 = client.post(f"{ROOT}/{run_id}/claim", json={"lease_seconds": 300}).json()["claim"]
    batch2_url = f"{ROOT}/{run_id}/batches/{claim2['batch_id']}"
    payload2 = client.post(f"{batch2_url}/read", json={"lease_token": claim2["lease_token"]}).json()
    assert [e["id"] for e in payload2["entries"]] == [desc_entry["id"]]

    # Submit valid translation preserving <planet>, <tons>, and literal \t escape.
    second_submit = client.post(f"{batch2_url}/submit", json={
        "lease_token": claim2["lease_token"],
        "entries": [
            {"entry_id": desc_entry["id"], "translation": "前往丰饶星并向<planet>上的日政司报告。\\t携带<tons>吨货物。"},
        ],
    })
    assert second_submit.status_code == 200
    assert second_submit.json()["accepted"] == 1

    # Plan and apply with explicit approval.
    preview = client.post(f"{ROOT}/{run_id}/apply/plan").json()
    assert preview["entry_count"] == 3
    applied = client.post(f"{ROOT}/{run_id}/apply", json={
        "apply_plan_id": preview["apply_plan_id"],
        "approved": True,
    }).json()
    assert applied["apply_status"] == "applied"
    assert applied["archived_entries"] == 3
    assert len(manager.registered_paths) == 1
    out_file = Path(manager.registered_paths[0]) / "missions.txt"
    rendered = out_file.read_text(encoding="utf-8")
    assert "前往丰饶星并向<planet>上的日政司报告。\\t携带<tons>吨货物。" in rendered
    assert '""' in rendered
