"""M1 评审第二步：真实 Endless Sky 文件走 Agent 校对接口的离线闭环。

覆盖 remis_migration_review.md §3.3 的「已有译文绑定 / 包来源信息 / 源与目标修订 /
首次登记已有译文」边界，以及 schemas/proofreading.py:34 的 Agent 保存约束
（approved: true + 非空 base_revision）。全程不配置任何翻译 provider、不调用模型。

- 英文源树：从只读参考树 ``es_translation/data/wanderer/wanderers.txt`` 原样复制
  （普通文本 = 778 行 description、901 行 spaceport 长句；重复 token = ``"sek"``
  在 32/42 行、``Vek'`` 在 22/27 行；合法空词槽 = 902 行 ``spaceport ""`` 与
  493/527 行空 word 选择）。es_translation/ 只读，测试只在 tmp_path 中操作副本。
- 已有中文树：zh_cn/ 下的半成品译文（只译第 32 行的第一个 "sek"），按相对路径
  + 绑定表导入 archive；来源 manifest 复用 workflow_bridge 的现有 manifest 机制
  （.remis-localization-manifest.json）并冻结英文源哈希。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from scripts.core.agent_service import AgentRegistry
from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.workflow_bridge import MANIFEST, _manifest_text

# 只读参考树中的真实源文件（测试里注明来源路径）。
SOURCE_ORIGIN = (
    Path(__file__).resolve().parents[2]
    / "es_translation" / "data" / "wanderer" / "wanderers.txt"
)
SOURCE_RELATIVE = "data/wanderer/wanderers.txt"   # 相对项目 mod 根
TREE_RELATIVE = "wanderer/wanderers.txt"          # 相对 data/ 或 zh_cn/ 树根
NEW_SEK = "秒级跃迁"
NEW_DESCRIPTION = (
    "瓦鲁凯斯特是一片干旱而古老的星球，高原纵横、峡谷深邃，降雨稀少，"
    "只有最顽强的灌木才能存活。"
)


@pytest.fixture
def client():
    from scripts.web_server import app

    return TestClient(app)


@pytest.fixture
def archive(tmp_path, monkeypatch):
    """Isolated translation archive database (pattern of tests/core/game_adapters)."""
    import scripts.core.archive_manager as module

    monkeypatch.setattr(module, "MODS_CACHE_DB_PATH", str(tmp_path / "archive.sqlite"))
    manager = module.ArchiveManager()
    manager.initialize_database()
    yield manager
    manager.close()


@pytest.fixture
def isolated_db(tmp_path):
    """Point the project database at tmp_path (pattern of test_agent_batch_workflow)."""
    from sqlmodel import SQLModel

    from scripts.core.db_manager import db_manager

    old_db_path = db_manager.db_path
    old_async_engine = getattr(db_manager, "_async_engine", None)
    old_sync_engine = getattr(db_manager, "_sync_engine", None)
    if old_async_engine is not None:
        old_async_engine.dispose()
        del db_manager._async_engine
    if old_sync_engine is not None:
        old_sync_engine.dispose()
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
    """Wire the HTTP routers to a real project/proofreading stack on tmp databases."""
    from scripts.core.project_manager import ProjectManager
    from scripts.core.repositories.project_repository import ProjectRepository
    from scripts.core.services.file_service import FileService
    from scripts.core.services.proofreading_service import ProofreadingService
    from scripts.core.services.translation_archive_service import TranslationArchiveService
    from scripts.routers import agent as agent_router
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
    registry = AgentRegistry(str(tmp_path / "agent-registry.json"))
    monkeypatch.setattr(agent_router, "project_manager", manager)
    monkeypatch.setattr(agent_router, "agent_registry", registry)
    monkeypatch.setattr(agent_router.validation_projection, "project_manager", manager)
    monkeypatch.setattr(proofreading_router, "proofreading_service", service)
    monkeypatch.setattr(projects_router, "project_manager", manager)
    # 模拟「没有配置任何 provider」：所有凭据查询都返回空。
    monkeypatch.setattr(agent_router, "get_api_key", lambda *args, **kwargs: None)
    return SimpleNamespace(manager=manager, archive=archive, tmp_path=tmp_path)


@pytest.fixture
def es_project(client, workspace):
    """隔离项目：真实英文源树 + 半成品中文树 + 来源 manifest + archive 导入。"""
    mod = workspace.tmp_path / "wanderer-mod"
    en_file = mod / "data" / "wanderer" / "wanderers.txt"
    zh_file = mod / "zh_cn" / "wanderer" / "wanderers.txt"
    assert SOURCE_ORIGIN.is_file(), SOURCE_ORIGIN
    en_file.parent.mkdir(parents=True)
    shutil.copyfile(SOURCE_ORIGIN, en_file)  # 只读参考树 → 工作区副本（字节一致）
    source_bytes = en_file.read_bytes()
    source_text = source_bytes.decode("utf-8")

    # 半成品译文：只翻译第 32 行的第一个 "sek"；第 42 行的重复 token、
    # 注释头、缩进与空词槽（902 行 spaceport ""、493/527 行）保持原样。
    assert source_text.count('"sek"') == 2
    zh_text = source_text.replace('"sek"', '"赛克"', 1)
    zh_file.parent.mkdir(parents=True)
    zh_file.write_bytes(zh_text.encode("utf-8"))

    # 来源 manifest（评审 §3.3「包来源信息」）：复用 workflow_bridge 现有机制，
    # 绑定表记录英文源相对路径、语言与冻结的英文源哈希。
    adapter = EndlessSkyAdapter()
    en_doc = adapter.parse(en_file, {"project_root": str(mod), "source_root": str(mod)})
    manifest_text = _manifest_text(
        mod / "zh_cn", en_doc, "endless_sky",
        {TREE_RELATIVE: zh_text}, {"code": "zh-CN"},
    )
    (mod / "zh_cn" / MANIFEST).write_text(manifest_text, encoding="utf-8", newline="")
    manifest = json.loads(manifest_text)
    record = manifest["files"][TREE_RELATIVE]
    assert manifest["game_id"] == "endless_sky"
    assert record["source_path"] == SOURCE_RELATIVE
    assert record["language"] == "zh-CN"
    assert record["source_hash"] == hashlib.sha256(source_bytes).hexdigest()

    # /api/agent/projects/plan → /api/agent/projects：英文源以 reference 模式只读登记
    plan = client.post("/api/agent/projects/plan", json={
        "name": "Wanderer M1",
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
    assert created.json()["game_id"] == "endless_sky"

    # 登记 zh_cn 为已有译文目录，并首次登记（导入）已有中文到 archive（评审 §3.3）
    config = client.post(
        f"/api/project/{project_id}/config",
        json={"translation_dirs": [str(mod / "zh_cn")]},
    )
    assert config.status_code == 200, config.text
    upload = client.post(f"/api/project/{project_id}/upload-translations")
    assert upload.status_code == 200, upload.text
    assert upload.json()["status"] == "success", upload.json()
    assert upload.json()["match_count"] == len(en_doc.entries)

    files = client.get(f"/api/project/{project_id}/files").json()
    by_type = {item["file_type"]: item for item in files}
    assert set(by_type) == {"source", "translation"}
    assert Path(by_type["source"]["file_path"]).resolve() == en_file.resolve()
    file_id = by_type["translation"]["file_id"]
    assert Path(by_type["translation"]["file_path"]).resolve() == zh_file.resolve()

    return SimpleNamespace(
        mod=mod, en_file=en_file, zh_file=zh_file,
        project_id=project_id, file_id=file_id,
        source_bytes=source_bytes, entry_count=len(en_doc.entries),
        adapter=adapter, workspace=workspace,
    )


def _proofread_payload(client, es):
    response = client.get(f"/api/agent/proofread/{es.project_id}/{es.file_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _entry(payload, *, line_number, original=None):
    matches = [entry for entry in payload["entries"]
               if entry["line_number"] == line_number
               and (original is None or entry["original"] == original)]
    assert len(matches) == 1, (line_number, original, len(matches))
    return matches[0]


def _save_body(es, payload, entries):
    return {
        "project_id": es.project_id,
        "file_id": es.file_id,
        "approved": True,               # schemas/proofreading.py:34 约束
        "base_revision": payload["document_revision"],
        "source_revision": payload["source_revision"],
        "config_revision": payload["config_revision"],
        "entries": entries,
    }


def test_agent_loop_imports_existing_zh_reads_and_saves_offline(client, es_project):
    es = es_project
    en_hash_before = hashlib.sha256(es.en_file.read_bytes()).hexdigest()
    zh_before = es.zh_file.read_bytes()

    payload = _proofread_payload(client, es)
    assert payload["target_language"] == "zh-CN"
    assert payload["document_revision"] == hashlib.sha256(zh_before).hexdigest()
    # 冻结的英文源来自 manifest；已有中文原样读出，未翻译的重复 token 保持英文。
    sek_line32 = _entry(payload, line_number=32, original="sek")
    sek_line42 = _entry(payload, line_number=42, original="sek")
    assert sek_line32["translation"] == "赛克"
    assert sek_line42["translation"] == "sek"
    assert sek_line32["key"] != sek_line42["key"]
    description = _entry(payload, line_number=778)  # 778 行只有 description 一个条目
    assert description["original"].startswith("Varu K'est is a spare, ancient planet")
    assert description["translation"] == description["original"]  # 半成品未译
    empty_slot = _entry(payload, line_number=902, original="")
    assert empty_slot["translation"] == ""  # 合法空词槽是值，不是缺失

    # 英文源是只读的：对 source 文件提交保存被接口拒绝
    source_file_id = next(
        item["file_id"] for item in client.get(f"/api/project/{es.project_id}/files").json()
        if Path(item["file_path"]).resolve() == es.en_file.resolve())
    source_save = client.post("/api/agent/proofread/save", json={
        "project_id": es.project_id, "file_id": source_file_id,
        "approved": True, "base_revision": payload["document_revision"],
        "entries": [],
    })
    assert source_save.status_code == 409
    assert source_save.json()["detail"]["code"] == "proofreading_target_not_translation"

    response = client.post("/api/agent/proofread/save", json=_save_body(es, payload, [
        {"key": sek_line42["key"], "translation": NEW_SEK},
        {"key": description["key"], "translation": NEW_DESCRIPTION},
        {"key": empty_slot["key"], "translation": ""},  # 空词槽按空值往返
    ]))
    assert response.status_code == 200, response.text

    zh_after = es.zh_file.read_bytes()
    assert response.json()["document_revision"] == hashlib.sha256(zh_after).hexdigest()

    # 字节级：除被选中的 42 行（sek）与 778 行（description）外，所有行保持原字节，
    # 换行（CRLF）数量不变；注释头、缩进、空词槽、未选中的重复 token 均未被触碰。
    before_lines = zh_before.split(b"\r\n")
    after_lines = zh_after.split(b"\r\n")
    assert len(after_lines) == len(before_lines)
    assert zh_after.count(b"\r\n") == zh_before.count(b"\r\n")
    changed = [index for index, (before, after) in enumerate(zip(before_lines, after_lines))
               if before != after]
    assert changed == [41, 777]  # 0-based → 第 42、778 行（1-based）
    assert after_lines[41] == '\t\t"秒级跃迁"'.encode("utf-8")
    assert after_lines[777] == before_lines[777].replace(
        description["original"].encode("utf-8"), NEW_DESCRIPTION.encode("utf-8"))
    assert after_lines[31] == '\t\t"赛克"'.encode("utf-8")      # 半成品已有中文
    assert after_lines[21] == after_lines[26] == '\t\t"Vek\'"'.encode("utf-8")
    assert after_lines[901] == b'\tspaceport ""'                # 空词槽原字节
    assert after_lines[492] == b'\t\t""'
    assert after_lines[526] == b'\t\t"" 3'
    assert all(after_lines[index] == before_lines[index] for index in range(13))  # 注释头

    # 重新解析：条目总数不变，未选中条目的值逐一保持
    doc_before = es.adapter.parse_text(zh_before.decode("utf-8"), es.zh_file)
    doc_after = es.adapter.parse_text(zh_after.decode("utf-8"), es.zh_file)
    assert [entry.key for entry in doc_after.entries] == [entry.key for entry in doc_before.entries]
    submitted = {sek_line42["key"], description["key"], empty_slot["key"]}
    for before_entry, after_entry in zip(doc_before.entries, doc_after.entries):
        if before_entry.key in submitted:
            continue
        assert after_entry.value == before_entry.value
    values_after = {entry.key: entry.value for entry in doc_after.entries}
    assert values_after[sek_line42["key"]] == NEW_SEK
    assert values_after[description["key"]] == NEW_DESCRIPTION
    assert values_after[empty_slot["key"]] == ""

    # 英文源文件哈希不变（只读英文源）
    assert hashlib.sha256(es.en_file.read_bytes()).hexdigest() == en_hash_before
    assert hashlib.sha256(es.en_file.read_bytes()).hexdigest() == \
        hashlib.sha256(es.source_bytes).hexdigest()

    # archive 基线：提交条目更新、未提交条目保留导入值（含空词槽）
    rows = {row["key"]: row["translation"] for row in es.workspace.archive.get_entries(
        project_id=es.project_id, file_path=TREE_RELATIVE, language="zh-CN")}
    assert len(rows) == es.entry_count
    assert rows[sek_line42["key"]] == NEW_SEK
    assert rows[description["key"]] == NEW_DESCRIPTION
    assert rows[empty_slot["key"]] == ""  # 空词槽在导入→保存往返中不丢失
    assert rows[sek_line32["key"]] == "赛克"
    # 未选中的重复 token（Vek'）保留导入值
    vek_keys = [entry["key"] for entry in payload["entries"] if entry["original"] == "Vek'"]
    assert len(vek_keys) == 2
    assert all(rows[key] == "Vek'" for key in vek_keys)

    # 保存后再读取：修订推进、内容一致
    payload_after = _proofread_payload(client, es)
    assert payload_after["document_revision"] == hashlib.sha256(zh_after).hexdigest()
    assert _entry(payload_after, line_number=42, original="sek")["translation"] == NEW_SEK
    assert _entry(payload_after, line_number=902, original="")["translation"] == ""


def test_agent_save_rejects_stale_base_revision_and_keeps_file_bytes(client, es_project):
    es = es_project
    payload = _proofread_payload(client, es)
    sek_line42 = _entry(payload, line_number=42, original="sek")
    zh_before = es.zh_file.read_bytes()

    stale = client.post("/api/agent/proofread/save", json={
        **_save_body(es, payload, [{"key": sek_line42["key"], "translation": NEW_SEK}]),
        "base_revision": "f" * 64,  # 过期的目标修订
    })
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "proofreading_revision_conflict"
    assert es.zh_file.read_bytes() == zh_before
    revision = client.get(f"/api/proofread/{es.project_id}/{es.file_id}/revision")
    assert revision.status_code == 200
    assert revision.json()["document_revision"] == hashlib.sha256(zh_before).hexdigest()

    # 正确的 base_revision 通过（确认现有保存服务的乐观并发检查，评审 §3.3）
    ok = client.post("/api/agent/proofread/save", json=_save_body(
        es, payload, [{"key": sek_line42["key"], "translation": NEW_SEK}]))
    assert ok.status_code == 200, ok.text
    assert es.zh_file.read_bytes() != zh_before


def test_agent_save_rejects_changed_frozen_english_source_until_restored(client, es_project):
    """评审 §3.3「源与目标修订」：冻结英文源变化时保存必须失败，恢复后放行。"""
    es = es_project
    payload = _proofread_payload(client, es)
    sek_line42 = _entry(payload, line_number=42, original="sek")
    zh_before = es.zh_file.read_bytes()
    body = _save_body(es, payload, [{"key": sek_line42["key"], "translation": NEW_SEK}])

    es.en_file.write_bytes(es.source_bytes + 'planet "Drift"\r\n'.encode("utf-8"))
    conflict = client.post("/api/agent/proofread/save", json=body)
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "proofreading_revision_conflict"
    assert "English source" in conflict.json()["detail"]["message"]
    assert es.zh_file.read_bytes() == zh_before  # 目标文件未被触碰

    es.en_file.write_bytes(es.source_bytes)  # 恢复冻结的英文源
    ok = client.post("/api/agent/proofread/save", json=body)
    assert ok.status_code == 200, ok.text
    assert es.zh_file.read_bytes() != zh_before


def test_agent_loop_completes_with_no_provider_configured(client, es_project):
    """不配置任何 provider 也能完成「导入 → 读取 → 保存」闭环。"""
    preflight = client.get("/api/agent/preflight")
    assert preflight.status_code == 200, preflight.text
    setup = preflight.json()["provider_setup"]
    assert setup["api_key_configured"] is False
    assert setup["setup_required"] is True
    assert setup["configured_cloud_providers"] == []

    es = es_project
    payload = _proofread_payload(client, es)
    sek_line42 = _entry(payload, line_number=42, original="sek")
    response = client.post("/api/agent/proofread/save", json=_save_body(
        es, payload, [{"key": sek_line42["key"], "translation": NEW_SEK}]))
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "success"
