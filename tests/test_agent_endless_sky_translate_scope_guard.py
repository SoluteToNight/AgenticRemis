"""translate-job 范围守卫回归测试（review round 2 发现 2/3/10 的固化）。

缺陷回顾：候选过滤的两个守卫都以 ``scanned_names``/``scanned_ids`` 真值为
前提——扫描层对 ``file_scope=[]``/幽灵路径/全文件扫描失败的语义是「零文件」，
候选层却把空过滤集合解释成「不过滤」，上一轮全量扫描遗留的 sidecar 告警于
是成为候选并被受控保存：实际写入范围静默宽于 ``file_scope``，与 docstring
「failed files are reported and contribute no candidates」相悖。

修复后契约（本文件逐条固化）：

- 幽灵路径 scope → 本轮扫描 ``scanned_files=[]``、该 scope 项如实报 failed，
  候选为零、transport 零调用、任何 zh 文件字节不变；
- ``file_scope=[]`` → 扫描零文件零失败，同样候选为零、零写入；
- 真实路径 scope（对照）：候选只来自该文件的告警，范围外文件字节不变。

真实栈 + 注入 fake transport：零真实网络、零 key（路由侧 provider 目录/
解析器/transport 全部替换为受控桩，模式同 test_agent_endless_sky_translate_job.py）。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.workflow_bridge import MANIFEST, _manifest_text

HAILS_SOURCE_TEXT = (
    'mission "Intro"\r\n'
    '\tname "Intro"\r\n'
    '\tblocked "You cannot take this job yet."\r\n'
)
HAILS_TARGET_TEXT = (
    'mission "Intro"\r\n'
    '\tname "入门"\r\n'
    '\tblocked ""\r\n'
)
OTHER_SOURCE_TEXT = (
    'mission "Other"\r\n'
    '\tname "Other"\r\n'
    '\tblocked "You cannot take this job yet."\r\n'
)
OTHER_TARGET_TEXT = (
    'mission "Other"\r\n'
    '\tname "其他"\r\n'
    '\tblocked ""\r\n'
)
BLOCKED_SOURCE = "You cannot take this job yet."
BLOCKED_TRANSLATION = "你还没法接这个任务。"
GLOSSARY = {"job": "任务"}
DECLARED_RETAINED = ["Some intentionally retained English line."]
# 幽灵 scope：源树相对名——既不匹配目标树的树相对名（human/hails.txt）也不在
# 绝对路径索引里 → 解析失败 → 本轮扫描零 ok 文件（发现人探针的同一形态）。
GHOST_SCOPE = ["data/human/hails.txt"]


@pytest.fixture
def client():
    from scripts.web_server import app

    return TestClient(app)


@pytest.fixture
def archive(tmp_path, monkeypatch):
    import scripts.core.archive_manager as module

    monkeypatch.setattr(module, "MODS_CACHE_DB_PATH", str(tmp_path / "archive.sqlite"))
    manager = module.ArchiveManager()
    manager.initialize_database()
    yield manager
    manager.close()


@pytest.fixture
def isolated_db(tmp_path):
    from sqlmodel import SQLModel

    from scripts.core.db_manager import db_manager

    old_db_path = db_manager.db_path
    old_async_engine = getattr(db_manager, "_async_engine", None)
    old_sync_engine = getattr(db_manager, "_sync_engine", None)
    if old_async_engine is not None:
        db_manager._async_engine.dispose()
        del db_manager._async_engine
    if old_sync_engine is not None:
        db_manager._sync_engine.dispose()
        del db_manager._sync_engine
    db_manager.db_path = str(tmp_path / "projects.sqlite3")

    async def _create_tables():
        engine = db_manager.get_async_engine()
        async with engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.create_all)
        await engine.dispose()

    asyncio.run(_create_tables())
    yield db_manager.db_path
    asyncio.run(db_manager.close_async_engine())
    db_manager.db_path = old_db_path


@pytest.fixture
def workspace(tmp_path, isolated_db, archive, monkeypatch):
    from scripts.core.project_manager import ProjectManager
    from scripts.core.repositories.project_repository import ProjectRepository
    from scripts.core.services.file_service import FileService
    from scripts.core.services.proofreading_service import ProofreadingService
    from scripts.core.services.translation_archive_service import TranslationArchiveService
    from scripts.routers import agent as agent_router
    from scripts.routers import agent_endless_sky as es_agent_router
    from scripts.routers import proofreading as proofreading_router
    from scripts.routers import projects as projects_router

    repository = ProjectRepository(str(isolated_db))
    manager = ProjectManager(
        file_service=FileService(),
        project_repository=repository,
        archive_service=TranslationArchiveService(am=archive),
        db_path=str(isolated_db),
    )
    service = ProofreadingService(project_manager=manager, archive_manager=archive)
    from scripts.core.agent_service import AgentRegistry
    registry = AgentRegistry(str(tmp_path / "agent-registry.json"))
    monkeypatch.setattr(agent_router, "project_manager", manager)
    monkeypatch.setattr(agent_router, "agent_registry", registry)
    monkeypatch.setattr(agent_router.validation_projection, "project_manager", manager)
    monkeypatch.setattr(proofreading_router, "proofreading_service", service)
    monkeypatch.setattr(projects_router, "project_manager", manager)
    monkeypatch.setattr(es_agent_router, "proofreading_service", service)
    monkeypatch.setattr(agent_router, "get_api_key", lambda *args, **kwargs: None)
    return SimpleNamespace(manager=manager, archive=archive, tmp_path=tmp_path)


@pytest.fixture
def two_empty_slot_project(client, workspace, tmp_path):
    """两个文件对，中文侧各带一个空词槽（无结构性错误）。"""
    mod = tmp_path / "scope-guard-mod"
    en_hails = mod / "data" / "human" / "hails.txt"
    en_other = mod / "data" / "other" / "other.txt"
    zh_hails = mod / "zh_cn" / "human" / "hails.txt"
    zh_other = mod / "zh_cn" / "other" / "other.txt"
    en_hails.parent.mkdir(parents=True)
    en_other.parent.mkdir(parents=True)
    zh_hails.parent.mkdir(parents=True)
    zh_other.parent.mkdir(parents=True)
    en_hails.write_text(HAILS_SOURCE_TEXT, encoding="utf-8", newline="")
    en_other.write_text(OTHER_SOURCE_TEXT, encoding="utf-8", newline="")
    zh_hails.write_text(HAILS_TARGET_TEXT, encoding="utf-8", newline="")
    zh_other.write_text(OTHER_TARGET_TEXT, encoding="utf-8", newline="")

    adapter = EndlessSkyAdapter()
    # manifest 分两次写：每个 zh 文件的 source_path 绑定各自的英文源。
    doc_other = adapter.parse(en_other, {"project_root": str(mod), "source_root": str(mod)})
    manifest_text = _manifest_text(
        mod / "zh_cn", doc_other, "endless_sky",
        {"other/other.txt": OTHER_TARGET_TEXT}, {"code": "zh-CN"},
    )
    (mod / "zh_cn" / MANIFEST).write_text(manifest_text, encoding="utf-8", newline="")
    doc_hails = adapter.parse(en_hails, {"project_root": str(mod), "source_root": str(mod)})
    manifest_text2 = _manifest_text(
        mod / "zh_cn", doc_hails, "endless_sky",
        {"human/hails.txt": HAILS_TARGET_TEXT}, {"code": "zh-CN"},
    )
    (mod / "zh_cn" / MANIFEST).write_text(manifest_text2, encoding="utf-8", newline="")

    plan = client.post("/api/agent/projects/plan", json={
        "name": "Scope guard",
        "folder_path": str(mod),
        "game_id": "endless_sky",
        "source_language": "en",
        "import_mode": "reference",
    })
    assert plan.status_code == 200, plan.text
    created = client.post(
        "/api/agent/projects",
        json={"plan_id": plan.json()["plan_id"], "approved": True},
    )
    assert created.status_code == 200, created.text
    project_id = created.json()["project_id"]

    config = client.post(
        f"/api/project/{project_id}/config",
        json={"translation_dirs": [str(mod / "zh_cn")]},
    )
    assert config.status_code == 200, config.text
    upload = client.post(f"/api/project/{project_id}/upload-translations")
    assert upload.status_code == 200, upload.text

    files = client.get(f"/api/project/{project_id}/files").json()
    translation_files = [item for item in files if item["file_type"] == "translation"]
    by_name = {Path(item["file_path"]).name: item for item in translation_files}
    assert set(by_name) == {"hails.txt", "other.txt"}, translation_files

    return SimpleNamespace(
        mod=mod, en_hails=en_hails, en_other=en_other,
        zh_hails=zh_hails, zh_other=zh_other,
        project_id=project_id,
        hails_file_id=by_name["hails.txt"]["file_id"],
        other_file_id=by_name["other.txt"]["file_id"],
        zh_hails_bytes=zh_hails.read_bytes(),
        zh_other_bytes=zh_other.read_bytes(),
    )


def _prescan(client, es) -> dict:
    response = client.post("/api/agent/endless-sky/scan",
                           json={"project_id": es.project_id})
    assert response.status_code == 200, response.text
    return response.json()


def _patch_provider(monkeypatch, transport, calls: list):
    """受控 provider 桩：目录/解析器/transport 全部替换，并记录调用次数。"""
    import scripts.routers.agent_endless_sky as es_agent_router

    async def counting(prompt: str) -> str:
        calls.append(prompt)
        return await transport(prompt)

    monkeypatch.setattr(es_agent_router, "API_PROVIDERS", {
        "openai": {"name": "OpenAI", "api_key_env": "OPENAI_API_KEY"}})
    monkeypatch.setattr(es_agent_router, "agent_provider_catalog",
                        lambda providers: dict(providers))
    monkeypatch.setattr(es_agent_router, "get_api_key", lambda *args, **kwargs: "stub-key")
    monkeypatch.setattr(es_agent_router, "build_model_transport",
                        lambda provider, model: counting)


def _mapping_transport(mapping):
    async def transport(prompt: str) -> str:
        from scripts.core.translation_input_encoding import encode_source_value
        for source, value in mapping.items():
            if encode_source_value(source) in prompt:
                return json.dumps([value], ensure_ascii=False)
        return json.dumps(["（未匹配来源）"], ensure_ascii=False)

    return transport


def _job(client, es, *, file_scope):
    return client.post("/api/agent/endless-sky/translate-job", json={
        "project_id": es.project_id,
        "api_provider": "openai",
        "model": "stub-model",
        "glossary": GLOSSARY,
        "declared_retained": DECLARED_RETAINED,
        "file_scope": file_scope,
    })


# ---------------------------------------------------------------------------
# 幽灵路径 scope：本轮扫描零 ok 文件 → 候选为零、零写入
# ---------------------------------------------------------------------------
def test_ghost_path_scope_reports_failed_and_contributes_no_candidates(
        client, two_empty_slot_project, monkeypatch):
    es = two_empty_slot_project

    # 预扫（无 scope）：两文件的空词槽告警进 sidecar（陈旧告警集就位）。
    prescan = _prescan(client, es)
    assert len(prescan["scanned_files"]) == 2, prescan
    issues = client.get("/api/agent/endless-sky/issues", params={
        "project_id": es.project_id, "review_queue": "true"}).json()
    empty_slot_files = sorted({i["file_name"] for i in issues["issues"]
                               if i.get("error_code") == "es.suspected_missing_translation"})
    assert empty_slot_files == ["human/hails.txt", "other/other.txt"]

    calls: list = []
    _patch_provider(monkeypatch, _mapping_transport({BLOCKED_SOURCE: BLOCKED_TRANSLATION}),
                    calls)
    response = _job(client, es, file_scope=GHOST_SCOPE)
    assert response.status_code == 200, response.text
    payload = response.json()

    # 本轮扫描：scope 项如实报 failed，零 ok 文件。
    assert payload["scan"]["scanned_files"] == []
    assert len(payload["scan"]["failed_files"]) == 1
    assert payload["scan"]["failed_files"][0]["status"] == "failed"
    assert payload["scan"]["failed_files"][0]["file_name"] == "data/human/hails.txt"

    # 候选为零（修复前：陈旧告警集全量成为候选并被保存），transport 零调用。
    assert payload["candidate_counts"] == {"empty_slots": 0, "quality": 0, "selected": 0}
    assert payload["entries"] == []
    assert payload["saved_files"] == []
    assert payload["totals"] == {"saved": 0, "rejected": 0, "failed": 0}
    assert calls == []

    # 磁盘零写入：两个 zh 文件字节均不变。
    assert es.zh_hails.read_bytes() == es.zh_hails_bytes
    assert es.zh_other.read_bytes() == es.zh_other_bytes


# ---------------------------------------------------------------------------
# file_scope=[]：扫描层语义是「零文件」→ 候选为零（不再退化为全项目）
# ---------------------------------------------------------------------------
def test_empty_scope_list_yields_no_candidates_and_no_writes(
        client, two_empty_slot_project, monkeypatch):
    es = two_empty_slot_project
    assert len(_prescan(client, es)["scanned_files"]) == 2

    calls: list = []
    _patch_provider(monkeypatch, _mapping_transport({BLOCKED_SOURCE: BLOCKED_TRANSLATION}),
                    calls)
    response = _job(client, es, file_scope=[])
    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["scan"]["scanned_files"] == []
    assert payload["scan"]["failed_files"] == []
    assert payload["candidate_counts"] == {"empty_slots": 0, "quality": 0, "selected": 0}
    assert payload["entries"] == []
    assert payload["saved_files"] == []
    assert calls == []
    assert es.zh_hails.read_bytes() == es.zh_hails_bytes
    assert es.zh_other.read_bytes() == es.zh_other_bytes


# ---------------------------------------------------------------------------
# 对照：真实路径 scope 仍然过滤——候选只来自该文件，范围外文件字节不变
# ---------------------------------------------------------------------------
def test_real_scope_still_translates_only_the_requested_file(
        client, two_empty_slot_project, monkeypatch):
    es = two_empty_slot_project
    assert len(_prescan(client, es)["scanned_files"]) == 2

    calls: list = []
    _patch_provider(monkeypatch, _mapping_transport({
        BLOCKED_SOURCE: BLOCKED_TRANSLATION,
        "Intro": "入门",
    }), calls)
    response = _job(client, es, file_scope=[str(es.zh_hails)])
    assert response.status_code == 200, response.text
    payload = response.json()

    scanned = {item["file_name"] for item in payload["scan"]["scanned_files"]}
    assert scanned == {"human/hails.txt"}
    assert payload["candidate_counts"]["selected"] >= 1
    assert {entry["file_name"] for entry in payload["entries"]} == {"human/hails.txt"}
    saved = {item["file_name"] for item in payload["saved_files"]}
    assert saved == {"human/hails.txt"}
    # 非空过滤集合下，范围外文件的陈旧告警不再是候选，字节不变。
    assert es.zh_other.read_bytes() == es.zh_other_bytes
    assert es.zh_hails.read_bytes() != es.zh_hails_bytes
    assert BLOCKED_TRANSLATION.encode("utf-8") in es.zh_hails.read_bytes()
    # 保存仍走完整受控保存（局部复扫在）。
    assert all(item.get("rescan") is not None for item in payload["saved_files"])
