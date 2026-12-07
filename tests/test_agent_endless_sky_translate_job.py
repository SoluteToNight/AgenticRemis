"""M6 第②步：ES 翻译任务服务（候选 → 注入 transport → validate_entry 预检 → 受控保存）。

覆盖任务要求的四个断言点，全部使用注入的 fake transport（零真实网络、零 key，
服务与路由均不读取任何凭据——路由侧 provider 目录/解析器在测试中被替换为受控桩）：

- fake provider 返回合格译文 → 经 save_revision 受控落盘 + 局部复扫告警更新；
- 返回丢变量的坏译文 → validate_entry 预检拒绝、结果记 rejected+原因，
  被拒译文绝不落盘，dialog 观察在 sidecar 中原样保留；
- transport 永远抛错 → 任务以 502 es_translate_transport_failed 如实失败，
  中文文件字节不变（无半写；保存发生在全部译文产出之后）；
- 提示包含 ENDLESS_SKY 模板、命中术语及译名、同块只读上下文与完整原文
  （用可断言的 fake transport 捕获 prompt 验证）。

测试用合成的隔离 fixture（英文源树 + 半成品中文树 + 来源 manifest + archive
导入，模式同 test_agent_endless_sky_alert_loop.py），不触碰 es_translation/。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.workflow_bridge import MANIFEST, _manifest_text
from scripts.core.services.endless_sky_translation_service import (
    EndlessSkyTranslationError,
    EndlessSkyTranslationService,
)
from scripts.core.translation_input_encoding import encode_source_value

FILE_NAME = "human/hails.txt"
SOURCE_RELATIVE = f"data/{FILE_NAME}"

# name 双空格（whitespace anomaly，质量告警）、blocked 空译文（空词槽，
# 另因词表 job→任务 带 term_deviation）、dialog 译文等于英文原文：作业传入
# 非空 declared_retained（不匹配任何条目）使其成为 es.unregistered_english
# 质量告警候选，且源含变量供坏译文破坏。文件不含任何结构性错误，因此合格
# 候选可以走完受控保存。
SOURCE_TEXT = (
    'mission "Intro"\r\n'
    '\tname "Intro"\r\n'
    '\tblocked "You cannot take this job yet."\r\n'
    '\tdialog `Fly to <destination> and deliver <commodity>.`\r\n'
)
TARGET_TEXT = (
    'mission "Intro"\r\n'
    '\tname "入  门"\r\n'
    '\tblocked ""\r\n'
    '\tdialog `Fly to <destination> and deliver <commodity>.`\r\n'
)
DIALOG_SOURCE = "Fly to <destination> and deliver <commodity>."
BLOCKED_SOURCE = "You cannot take this job yet."
NAME_SOURCE = "Intro"

GLOSSARY = {"job": "任务"}
DECLARED_RETAINED = ["Some intentionally retained English line."]
# name 译文故意多包一层引号：输出治理应去包裹引号后落盘。
GOOD_TRANSLATIONS = {
    BLOCKED_SOURCE: "你还没法接这个任务。",
    NAME_SOURCE: '"入门"',
    DIALOG_SOURCE: "飞往<destination>并交付<commodity>。",
}
BAD_TRANSLATIONS = {
    **GOOD_TRANSLATIONS,
    # 丢变量：<destination>/<commodity> 都不在 → es.placeholder_missing 结构错误。
    DIALOG_SOURCE: "飞抵目的地，交付商品。",
}


@pytest.fixture
def client():
    from scripts.web_server import app

    return TestClient(app)


@pytest.fixture
def archive(tmp_path, monkeypatch):
    """Isolated translation archive database (pattern of the M2 loop test)."""
    import scripts.core.archive_manager as module

    monkeypatch.setattr(module, "MODS_CACHE_DB_PATH", str(tmp_path / "archive.sqlite"))
    manager = module.ArchiveManager()
    manager.initialize_database()
    yield manager
    manager.close()


@pytest.fixture
def isolated_db(tmp_path):
    """Point the project database at tmp_path (pattern of the M2 loop test)."""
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
def es_translate_project(client, workspace):
    """隔离项目：英文源树 + 半成品中文树（空词槽 + 质量告警，无结构错误）。"""
    mod = workspace.tmp_path / "hails-mod"
    en_file = mod / "data" / "human" / "hails.txt"
    zh_file = mod / "zh_cn" / "human" / "hails.txt"
    en_file.parent.mkdir(parents=True)
    zh_file.parent.mkdir(parents=True)
    en_file.write_text(SOURCE_TEXT, encoding="utf-8", newline="")
    zh_file.write_text(TARGET_TEXT, encoding="utf-8", newline="")
    zh_bytes = zh_file.read_bytes()

    adapter = EndlessSkyAdapter()
    en_doc = adapter.parse(en_file, {"project_root": str(mod), "source_root": str(mod)})
    manifest_text = _manifest_text(
        mod / "zh_cn", en_doc, "endless_sky",
        {FILE_NAME: zh_bytes.decode("utf-8")}, {"code": "zh-CN"},
    )
    (mod / "zh_cn" / MANIFEST).write_text(manifest_text, encoding="utf-8", newline="")

    plan = client.post("/api/agent/projects/plan", json={
        "name": "Hails M6 translate",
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
    assert upload.json()["match_count"] == len(en_doc.entries), upload.json()

    files = client.get(f"/api/project/{project_id}/files").json()
    translation = next(item for item in files if item["file_type"] == "translation")
    assert Path(translation["file_path"]).resolve() == zh_file.resolve()

    return SimpleNamespace(
        mod=mod, en_file=en_file, zh_file=zh_file,
        project_id=project_id, file_id=translation["file_id"],
        zh_bytes=zh_bytes,
        workspace=workspace,
    )


# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------
def _scan(client, es, **overrides):
    body = {"project_id": es.project_id}
    body.update(overrides)
    response = client.post("/api/agent/endless-sky/scan", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _issues(client, es, **params):
    response = client.get(
        "/api/agent/endless-sky/issues",
        params={"project_id": es.project_id, **params},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _job(client, es, *, limit=None, provider="openai"):
    body = {
        "project_id": es.project_id,
        "api_provider": provider,
        "model": "stub-model",
        "glossary": GLOSSARY,
        "declared_retained": DECLARED_RETAINED,
        "file_scope": [str(es.zh_file)],
    }
    if limit is not None:
        body["limit"] = limit
    return client.post("/api/agent/endless-sky/translate-job", json=body)


def _patch_provider(monkeypatch, transport):
    """受控 provider 桩：目录/解析器/transport 全部替换，不触任何真实凭据。"""
    import scripts.routers.agent_endless_sky as es_agent_router

    monkeypatch.setattr(es_agent_router, "API_PROVIDERS", {
        "openai": {"name": "OpenAI", "api_key_env": "OPENAI_API_KEY"}})
    monkeypatch.setattr(es_agent_router, "agent_provider_catalog",
                        lambda providers: dict(providers))
    monkeypatch.setattr(es_agent_router, "get_api_key", lambda *args, **kwargs: "stub-key")
    monkeypatch.setattr(es_agent_router, "build_model_transport",
                        lambda provider, model: transport)


def _fake_transport(mapping, prompts=None, *, error=None, raw=None):
    """fake transport：按提示中的原文映射返回单元素 JSON 数组（模板输出契约）。"""
    async def transport(prompt: str) -> str:
        if prompts is not None:
            prompts.append(prompt)
        if error is not None:
            raise error
        if raw is not None:
            return raw
        for source, value in mapping.items():
            if encode_source_value(source) in prompt:
                return json.dumps([value], ensure_ascii=False)
        return json.dumps(["（未匹配来源）"], ensure_ascii=False)

    return transport


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# ① 合格译文 → 受控落盘 + 局部复扫告警更新；提示捕获断言。
# ---------------------------------------------------------------------------
def test_translate_job_saves_good_translations_updates_alerts_and_prompts(
        client, es_translate_project, monkeypatch):
    es = es_translate_project
    scan = _scan(client, es)
    sidecar = Path(scan["sidecar_path"])
    sidecar_before = _sha256(sidecar.read_bytes())
    zh_before = es.zh_file.read_bytes()
    # 起点告警（无词表扫描）：空词槽 + 空白异常。
    assert {item["error_code"] for item in _issues(client, es)["issues"]} == {
        "es.suspected_missing_translation", "es.whitespace_anomaly", "es.unregistered_english"}

    prompts: list = []
    _patch_provider(monkeypatch, _fake_transport(GOOD_TRANSLATIONS, prompts))
    response = _job(client, es)
    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["status"] == "completed"
    assert payload["totals"] == {"saved": 3, "rejected": 0, "failed": 0}
    assert payload["candidate_counts"]["selected"] == 3

    entries = payload["entries"]
    # 空词槽优先；每条都带 file_id 且经 save_revision 落盘。
    assert entries[0]["candidate_reason"] == "es.suspected_missing_translation"
    assert entries[0]["key"] == next(
        e["key"] for e in entries if e["source"] == BLOCKED_SOURCE)
    assert all(entry["status"] == "saved" for entry in entries)
    assert all(entry["file_id"] == es.file_id for entry in entries)

    # 文件已更新：三条译文都在；包裹引号在保存值上被去掉（盘上的引号是
    # ES token 定界符，不属于译文值）。
    zh_after = es.zh_file.read_bytes()
    assert zh_after != zh_before
    text = zh_after.decode("utf-8")
    assert "你还没法接这个任务。" in text
    assert "入  门" not in text
    assert "飞往<destination>并交付<commodity>。" in text
    name_row = next(entry for entry in entries if entry["source"] == NAME_SOURCE)
    assert name_row["translation"] == "入门"

    # 局部复扫：该文件活动告警清零；保存返回的 revision 与盘上字节一致。
    report = payload["saved_files"][0]
    assert report["file_id"] == es.file_id
    assert report["rescan"]["active_issues"] == 0
    assert report["document_revision"] == _sha256(zh_after)
    # 复扫后告警集合更新：质量告警全部退出。
    assert _issues(client, es)["total"] == 0
    assert _sha256(sidecar.read_bytes()) != sidecar_before

    # 提示捕获：每条一个 prompt，含模板、命中术语及译名、同块上下文与原文。
    assert len(prompts) == 3
    blocked_prompt = next(p for p in prompts if encode_source_value(BLOCKED_SOURCE) in p)
    assert "Endless Sky" in blocked_prompt and "Protected Tokens:" in blocked_prompt
    assert "Terminology:" in blocked_prompt
    assert '"job" -> "任务"' in blocked_prompt
    assert "READ-ONLY CONTEXT" in blocked_prompt
    assert "入  门" in blocked_prompt  # 同物理块兄弟 token（目标文档现值）
    dialog_prompt = next(p for p in prompts if encode_source_value(DIALOG_SOURCE) in p)
    assert "PROJECT GLOSSARY" not in dialog_prompt  # dialog 源无命中术语
    assert encode_source_value(DIALOG_SOURCE) in dialog_prompt  # 原文完整可见
    assert "READ-ONLY CONTEXT" in dialog_prompt
    name_prompt = next(p for p in prompts if encode_source_value(NAME_SOURCE) in p)
    assert "PROJECT GLOSSARY" not in name_prompt  # 无命中术语则不出现在提示中


# ---------------------------------------------------------------------------
# ② 丢变量的坏译文 → 预检拒绝，不落盘、不写坏文件与 sidecar 观察。
# ---------------------------------------------------------------------------
def test_translate_job_rejects_variable_dropping_output_before_write(
        client, es_translate_project, monkeypatch):
    es = es_translate_project
    _scan(client, es)
    zh_before = es.zh_file.read_bytes()

    _patch_provider(monkeypatch, _fake_transport(BAD_TRANSLATIONS))
    response = _job(client, es)
    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["totals"] == {"saved": 2, "rejected": 1, "failed": 0}
    dialog_row = next(entry for entry in payload["entries"]
                      if entry["source"] == DIALOG_SOURCE)
    assert dialog_row["status"] == "rejected"
    assert "es.placeholder_missing" in dialog_row["codes"]
    assert "placeholder" in dialog_row["reason"].lower()
    assert dialog_row["translation"] == "飞抵目的地，交付商品。"

    # 其余两条正常落盘；被拒译文与其所在 dialog 行原样保留（变量未丢）。
    text = es.zh_file.read_bytes().decode("utf-8")
    assert "飞抵目的地" not in text
    assert "你还没法接这个任务。" in text and "入门" in text
    assert DIALOG_SOURCE in text

    # sidecar 观察：dialog 的 unregistered_english 原样保留（目标未变），
    # 绝不新增被拒译文对应的 placeholder_missing 记录。复扫带同作业规则数据。
    records = json.loads(Path(_scan(
        client, es, glossary=GLOSSARY,
        declared_retained=DECLARED_RETAINED)["sidecar_path"]).read_text(encoding="utf-8"))
    dialog_issues = [record for record in records
                     if record.get("key") == dialog_row["key"]]
    assert {record["error_code"] for record in dialog_issues} == {"es.unregistered_english"}
    assert all(record["target_str"] == DIALOG_SOURCE for record in dialog_issues)
    assert all(record["status"] == "detected" for record in dialog_issues)
    assert not any(record["error_code"] == "es.placeholder_missing" for record in records)
    assert zh_before != es.zh_file.read_bytes()  # 其余候选确已落盘


# ---------------------------------------------------------------------------
# ③ transport 永远抛错 → 任务如实失败、无半写。
# ---------------------------------------------------------------------------
def test_transport_failure_fails_job_honestly_without_half_write(
        client, es_translate_project, monkeypatch):
    es = es_translate_project
    # 预扫描带同作业一致的规则数据，使 sidecar 基线与作业扫描字节等价，
    # 从而「sidecar 未被改写」成为可判定的断言。
    scan = _scan(client, es, glossary=GLOSSARY, declared_retained=DECLARED_RETAINED)
    sidecar = Path(scan["sidecar_path"])
    sidecar_before = _sha256(sidecar.read_bytes())
    zh_before = es.zh_file.read_bytes()
    before = [item["issue_id"] for item in _issues(client, es)["issues"]]

    _patch_provider(monkeypatch, _fake_transport({}, error=RuntimeError("connection refused")))
    response = _job(client, es)
    assert response.status_code == 502, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "es_translate_transport_failed"
    assert "no translation was saved" in detail["message"]

    # 无半写：中文文件字节不变；扫描字节等价（sidecar 未被改写）；告警集合原样。
    assert es.zh_file.read_bytes() == zh_before
    assert _sha256(sidecar.read_bytes()) == sidecar_before
    after = _issues(client, es)
    assert [item["issue_id"] for item in after["issues"]] == before


# ---------------------------------------------------------------------------
# ④ 条数上限：空词槽优先于质量告警条目。
# ---------------------------------------------------------------------------
def test_limit_prefers_empty_slots_over_quality_entries(
        client, es_translate_project, monkeypatch):
    es = es_translate_project
    _scan(client, es)
    _patch_provider(monkeypatch, _fake_transport(GOOD_TRANSLATIONS))
    response = _job(client, es, limit=1)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["candidate_counts"]["selected"] == 1
    assert payload["entries"][0]["candidate_reason"] == "es.suspected_missing_translation"
    assert payload["totals"]["saved"] == 1
    # 质量条目未被处理，仍在审校队列。
    codes = {item["error_code"] for item in _issues(client, es)["issues"]}
    assert "es.whitespace_anomaly" in codes
    assert "es.unregistered_english" in codes


# ---------------------------------------------------------------------------
# ⑤ 不可解析的模型输出 → 全部拒绝、零写入。
# ---------------------------------------------------------------------------
def test_unparsable_model_output_rejected_without_write(
        client, es_translate_project, monkeypatch):
    es = es_translate_project
    # 同上：与作业一致的规则数据基线，使 sidecar 字节等价断言成立。
    scan = _scan(client, es, glossary=GLOSSARY, declared_retained=DECLARED_RETAINED)
    sidecar = Path(scan["sidecar_path"])
    sidecar_before = _sha256(sidecar.read_bytes())
    zh_before = es.zh_file.read_bytes()

    _patch_provider(monkeypatch, _fake_transport({}, raw='{"reason": "nope"}'))
    response = _job(client, es)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["totals"] == {"saved": 0, "rejected": 3, "failed": 0}
    assert all(entry["status"] == "rejected" for entry in payload["entries"])
    assert all(entry["codes"] == ["es_model_output_unparsable"]
               for entry in payload["entries"])
    assert es.zh_file.read_bytes() == zh_before
    assert _sha256(sidecar.read_bytes()) == sidecar_before


# ---------------------------------------------------------------------------
# ④b 质量告警不拦截：带质量警告的合格译文照常落盘，告警进审校队列。
# ---------------------------------------------------------------------------
def test_quality_warning_output_still_saves_into_review_queue(
        client, es_translate_project, monkeypatch):
    es = es_translate_project
    _scan(client, es, glossary=GLOSSARY, declared_retained=DECLARED_RETAINED)
    # blocked 译文带内部双空格：相对源形状是 double_space 质量告警（不拦截；
    # 边缘空白会被 normalize 去掉，内部空白按规则如实保留为告警）。
    mapping = {**GOOD_TRANSLATIONS, BLOCKED_SOURCE: "你还没法  接这个任务。"}
    _patch_provider(monkeypatch, _fake_transport(mapping))
    response = _job(client, es)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["totals"]["saved"] == 3
    blocked_row = next(entry for entry in payload["entries"]
                       if entry["source"] == BLOCKED_SOURCE)
    assert blocked_row["status"] == "saved"
    assert any(warning["error_code"] == "es.whitespace_anomaly"
               for warning in blocked_row["warnings"])
    # 受控保存的局部复扫把该质量告警写回审校集合。
    blocked_issues = [issue for issue in _issues(client, es)["issues"]
                      if issue["key"] == blocked_row["key"]]
    assert any(issue["error_code"] == "es.whitespace_anomaly"
               for issue in blocked_issues)


# ---------------------------------------------------------------------------
# ⑤ provider 门禁：未知 provider 400；未配 key 409（同 jobs/plan 契约）。
# ---------------------------------------------------------------------------
def test_translate_job_provider_gates(client, es_translate_project, monkeypatch):
    es = es_translate_project
    _scan(client, es)
    import scripts.routers.agent_endless_sky as es_agent_router

    monkeypatch.setattr(es_agent_router, "API_PROVIDERS", {
        "openai": {"name": "OpenAI", "api_key_env": "OPENAI_API_KEY"}})
    monkeypatch.setattr(es_agent_router, "agent_provider_catalog",
                        lambda providers: dict(providers))
    monkeypatch.setattr(es_agent_router, "get_api_key", lambda *args, **kwargs: None)

    unknown = client.post("/api/agent/endless-sky/translate-job", json={
        "project_id": es.project_id, "api_provider": "does_not_exist"})
    assert unknown.status_code == 400, unknown.text
    assert unknown.json()["detail"]["code"] == "invalid_provider"

    keyless = client.post("/api/agent/endless-sky/translate-job", json={
        "project_id": es.project_id, "api_provider": "openai"})
    assert keyless.status_code == 409, keyless.text
    assert keyless.json()["detail"]["code"] == "provider_setup_required"
    assert es.zh_file.read_bytes() == es.zh_bytes


# ---------------------------------------------------------------------------
# ⑦ 服务级：未注入 transport → 类型化失败（不触碰任何项目数据）。
# ---------------------------------------------------------------------------
def test_service_requires_injected_transport():
    service = EndlessSkyTranslationService(agent_service=None)
    with pytest.raises(EndlessSkyTranslationError) as excinfo:
        asyncio.run(service.run_translation_job("project", transport=None))
    assert excinfo.value.code == "es_translate_transport_unavailable"
    assert excinfo.value.status_code == 409
    with pytest.raises(EndlessSkyTranslationError) as excinfo:
        asyncio.run(service.run_translation_job("project", transport="not-callable"))
    assert excinfo.value.code == "es_translate_transport_unavailable"


# ---------------------------------------------------------------------------
# ⑧ 输出治理：源条目有意义的首尾空白与引号必须保留（否则 ES 对话丢缩进/引号）。
# ---------------------------------------------------------------------------
def test_normalize_translation_mirrors_source_edge_whitespace():
    normalize = EndlessSkyTranslationService._normalize_translation
    # 源以空格结尾（hail 拼接片段）→ 译文保留同一空格。
    assert normalize("你逃不掉的 ", "Your attempt is futile; ") == "你逃不掉的 "
    # 源没有边界空白 → 回复的包裹空白照旧去掉。
    assert normalize("  入门  ", "Intro") == "入门"
    # 源以制表符缩进开头 → 回复里的缩进不许被 strip() 吞掉；引号对同时补齐。
    assert normalize("\t“你好。”", "\t\"Hello.\"") == "\t“你好。”"


def test_normalize_translation_keeps_the_quoted_dialogue_wrapper():
    normalize = EndlessSkyTranslationService._normalize_translation
    source = '\t"Hail, captain!"'
    # 模型给了中文引号 → 原样保留，不重复包裹。
    assert normalize("\t“致意，船长！”", source) == "\t“致意，船长！”"
    # 模型没给引号 → 源是引用句，补一对中文引号。
    assert normalize("致意，船长！", source) == "\t“致意，船长！”"
    # 模型用了单引号/日式括号 → 归一到中文引号。
    assert normalize("「致意，船长！」", source) == "\t“致意，船长！”"
    # 不配对的回复 → 先清掉残留引号，保证恰好一对。
    assert normalize("“致意，船长！", source) == "\t“致意，船长！”"
    # 源不是引用句 → 回复的包裹引号仍按噪声去掉（既有行为）。
    assert normalize("“入门”", "Intro") == "入门"
    assert normalize('"\t你好"', "Intro") == "你好"
    # 源用中文引号包裹时同样保留，且缩进一起镜像。
    assert normalize("致意。", "\t“Hail.”") == "\t“致意。”"
    # 引号内侧的空白是排版约定（占位符前的空格）→ 不许被吃掉。
    assert normalize("\t“ <last> 舰长。”", source) == "\t“ <last> 舰长。”"


def test_normalize_translation_does_not_nest_quotes_around_own_quotation():
    normalize = EndlessSkyTranslationService._normalize_translation
    source = '\t"She explained, \\"About a thousand years ago…\\""'
    # 译文自己已经收尾在引号上（带叙述引子）→ 不再套外层，避免 “她解释道：“…”
    assert normalize('她解释道：“大约一千年前。”', source) == '\t她解释道：“大约一千年前。”'
    # 整句是一段引用、内部另有引用 → 保留外层那一对。
    whole = '\t“我们可不是探险者，”她开始说道。“这是一个头衔。”'
    assert normalize(whole, source) == whole
