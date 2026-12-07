"""M6 第③步：内嵌模型路线端到端演练套件（零真实网络）。

TestClient 进程内在同一个隔离项目上把「内嵌模型的 translate-job 链路」与
「外部 Agent 手工链路」完整演练一遍。全部模型调用走注入的 stub transport
（零真实网络、零 key：provider 目录/解析器/transport 在测试中整体替换为
受控桩，并把 provider runtime 工厂设为触发即失败的绊线）：

1. 快乐路径：若干空词槽条目 → fake provider 按词条返回合格译文 →
   translate-job → 落盘字节保真（整文件期望字节 + document_revision =
   sha256(盘上字节)）+ 术语被使用（prompt 携带词条与要求译名、译文含译名）
   + 复扫后疑似漏译告警全部解决 + 任务逐条结果 saved；
2. 治理路径：fake provider 对某条返回丢变量译文 → 该条 rejected 记原因与
   规则码，其余条目正常落盘，坏译文不出现在中文文件与告警 sidecar 的任何
   字节里；
3. 失败路径：transport 永远抛错 → 502 如实失败，中文文件/sidecar/告警集合
   字节不变（无半写），换上可用 transport 重跑同一任务即成功（可重试）；
4. 与外部 Agent 路径的一致性：同一文件先 translate-job 再走 /save 人工修订
   （含 422 结构拒绝与 422 重复 key 两种场景），两条链路共用同一
   save_revision 契约（同规则组预检、同 es.* 规则码、同局部复扫与告警语义）；
5. agent 驱动与模型驱动汇合：translate-job 落盘后（含模型自带质量告警的
   译文）issues 里剩余告警逐条被外部 Agent 经 context → save 处理，告警集合
   清零。

测试用合成的隔离 fixture（英文源树 + 半成品中文树 + 来源 manifest + archive
导入，模式同 test_agent_endless_sky_translate_job.py），不触碰 es_translation/。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.workflow_bridge import MANIFEST, _manifest_text
from scripts.core.translation_input_encoding import encode_source_value

FILE_NAME = "human/hails.txt"

# 两个 mission、六个条目：4 个空词槽（Intro blocked + Cargo name/description/
# blocked）+ 2 个质量告警条目（name 双空格 whitespace_anomaly；dialog 译文等于
# 英文原文，在传入非空 declared_retained 时成为 unregistered_english）。
# 文件不含结构性错误，合格候选可以走完受控保存；dialog 含变量供坏译文破坏。
SOURCE_TEXT = (
    'mission "Intro"\r\n'
    '\tname "Intro"\r\n'
    '\tblocked "You cannot take this job yet."\r\n'
    '\tdialog `Fly to <destination> and deliver <commodity>.`\r\n'
    '\r\n'
    'mission "Cargo"\r\n'
    '\tname "Cargo Run"\r\n'
    '\tdescription "Deliver the goods before they spoil."\r\n'
    '\tblocked "The shipment is not ready yet."\r\n'
)
TARGET_TEXT = (
    'mission "Intro"\r\n'
    '\tname "入  门"\r\n'
    '\tblocked ""\r\n'
    '\tdialog `Fly to <destination> and deliver <commodity>.`\r\n'
    '\r\n'
    'mission "Cargo"\r\n'
    '\tname ""\r\n'
    '\tdescription ""\r\n'
    '\tblocked ""\r\n'
)

NAME_SOURCE = "Intro"
BLOCKED_SOURCE = "You cannot take this job yet."
DIALOG_SOURCE = "Fly to <destination> and deliver <commodity>."
CARGO_NAME_SOURCE = "Cargo Run"
CARGO_DESC_SOURCE = "Deliver the goods before they spoil."
CARGO_BLOCKED_SOURCE = "The shipment is not ready yet."
EMPTY_SLOT_SOURCES = [
    BLOCKED_SOURCE, CARGO_NAME_SOURCE, CARGO_DESC_SOURCE, CARGO_BLOCKED_SOURCE,
]

GLOSSARY = {"job": "任务"}
DECLARED_RETAINED = ["Some intentionally retained English line."]

GOOD_TRANSLATIONS = {
    NAME_SOURCE: "入门",
    BLOCKED_SOURCE: "你还没法接这个任务。",
    DIALOG_SOURCE: "飞往<destination>并交付<commodity>。",
    CARGO_NAME_SOURCE: "货运任务",
    CARGO_DESC_SOURCE: "在货物变质前送达。",
    CARGO_BLOCKED_SOURCE: "货物还没准备好。",
}
# 丢变量：<destination>/<commodity> 都不在 → es.placeholder_missing 结构错误。
BAD_TRANSLATIONS = {**GOOD_TRANSLATIONS, DIALOG_SOURCE: "飞抵目的地，交付商品。"}
# blocked 译文带内部双空格：相对源形状是 whitespace_anomaly 质量告警
# （不拦截；随受控保存的局部复扫进入审校集合）。
SLOPPY_TRANSLATIONS = {
    **GOOD_TRANSLATIONS, BLOCKED_SOURCE: "你还没法  接这个任务。",
}

# 快乐路径的期望整文件字节（render 对该文档逐字节稳定，已离线核对）。
EXPECTED_HAPPY_TEXT = (
    'mission "Intro"\r\n'
    '\tname "入门"\r\n'
    '\tblocked "你还没法接这个任务。"\r\n'
    '\tdialog `飞往<destination>并交付<commodity>。`\r\n'
    '\r\n'
    'mission "Cargo"\r\n'
    '\tname "货运任务"\r\n'
    '\tdescription "在货物变质前送达。"\r\n'
    '\tblocked "货物还没准备好。"\r\n'
)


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
def es_rehearsal_project(client, workspace):
    """隔离项目：英文源树 + 半成品中文树（4 空词槽 + 2 质量告警，无结构错误）。"""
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
        "name": "Hails M6 e2e rehearsal",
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


def _key_by_source(client, es, source):
    """The single active-issue key bound to one source value (scan first)."""
    keys = {item["key"] for item in _issues(client, es)["issues"]
            if item.get("source_str") == source}
    assert len(keys) == 1, (source, keys)
    return keys.pop()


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


def _revision(client, es) -> str:
    body = client.get(
        f"/api/proofread/{es.project_id}/{es.file_id}/revision").json()
    return body["document_revision"]


def _save_manual(client, es, entries, *, base_revision):
    """External-Agent manual revision over the same file (§4.4 save route)."""
    context = client.post("/api/agent/endless-sky/context", json={
        "project_id": es.project_id, "file_id": es.file_id,
        "key": EndlessSkyAdapter().parse(es.en_file).entries[0].key,
        "glossary": GLOSSARY, "declared_retained": DECLARED_RETAINED}).json()
    return client.post("/api/agent/endless-sky/save", json={
        "project_id": es.project_id,
        "file_id": es.file_id,
        "approved": True,
        "base_revision": base_revision,
        "source_revision": hashlib.sha256(es.en_file.read_bytes()).hexdigest(),
        "config_revision": context["config_revision"],
        "glossary": GLOSSARY,
        "declared_retained": DECLARED_RETAINED,
        "entries": entries,
    })


def _patch_provider(monkeypatch, transport):
    """受控 provider 桩：目录/解析器/transport 全部替换，不触任何真实凭据；
    provider runtime 工厂设为触发即失败的绊线（零真实网络的硬保证）。"""
    import scripts.routers.agent_endless_sky as es_agent_router

    def _tripwire(*args, **kwargs):
        raise AssertionError(
            "real provider runtime must not be reached; tests inject stub transports")

    monkeypatch.setattr(es_agent_router, "API_PROVIDERS", {
        "openai": {"name": "OpenAI", "api_key_env": "OPENAI_API_KEY"}})
    monkeypatch.setattr(es_agent_router, "agent_provider_catalog",
                        lambda providers: dict(providers))
    monkeypatch.setattr(es_agent_router, "get_api_key", lambda *args, **kwargs: "stub-key")
    monkeypatch.setattr(es_agent_router, "build_model_transport",
                        lambda provider, model: transport)
    monkeypatch.setattr(es_agent_router, "resolve_provider_runtime", _tripwire)
    monkeypatch.setattr(es_agent_router, "handler_for_selection", _tripwire)


def _fake_transport(mapping, prompts=None, *, error=None):
    """fake transport：按提示中的原文映射返回单元素 JSON 数组（模板输出契约）。"""
    async def transport(prompt: str) -> str:
        if prompts is not None:
            prompts.append(prompt)
        if error is not None:
            raise error
        for source, value in mapping.items():
            if encode_source_value(source) in prompt:
                return json.dumps([value], ensure_ascii=False)
        return json.dumps(["（未匹配来源）"], ensure_ascii=False)

    return transport


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# ① 快乐路径：空词槽 → fake provider 合格译文 → 落盘字节保真 + 术语被使用
#    + 复扫后疑似漏译告警解决 + 任务逐条结果 saved。
# ---------------------------------------------------------------------------
def test_happy_path_byte_fidelity_terminology_and_alert_resolution(
        client, es_rehearsal_project, monkeypatch):
    es = es_rehearsal_project
    _scan(client, es, glossary=GLOSSARY, declared_retained=DECLARED_RETAINED)
    baseline = _issues(client, es)
    assert baseline["total"] == 7
    assert Counter(item["error_code"] for item in baseline["issues"]) == Counter({
        "es.suspected_missing_translation": 4,
        "es.term_deviation": 1,
        "es.whitespace_anomaly": 1,
        "es.unregistered_english": 1,
    })
    zh_before = es.zh_file.read_bytes()

    prompts: list = []
    _patch_provider(monkeypatch, _fake_transport(GOOD_TRANSLATIONS, prompts))
    response = _job(client, es)
    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["status"] == "completed"
    assert payload["totals"] == {"saved": 6, "rejected": 0, "failed": 0}
    assert payload["candidate_counts"] == {
        "empty_slots": 4, "quality": 3, "selected": 6}

    entries = payload["entries"]
    # 空词槽优先（file/line/key 序），其后是剩余质量条目。
    assert [entry["source"] for entry in entries] == \
        EMPTY_SLOT_SOURCES + [NAME_SOURCE, DIALOG_SOURCE]
    assert [entry["candidate_reason"] for entry in entries[:4]] == \
        ["es.suspected_missing_translation"] * 4
    assert entries[4]["candidate_reason"] == "es.whitespace_anomaly"
    assert entries[5]["candidate_reason"] == "es.unregistered_english"
    # 任务逐条结果 saved。
    assert all(entry["status"] == "saved" for entry in entries)
    assert all(entry["file_id"] == es.file_id for entry in entries)
    assert all(entry["translation"] == GOOD_TRANSLATIONS[entry["source"]]
               for entry in entries)

    # 落盘字节保真：整文件与期望渲染逐字节一致；修订哈希 = 盘上字节 sha256；
    # CRLF 物理行结构原样保留。
    zh_after = es.zh_file.read_bytes()
    assert zh_after != zh_before
    assert zh_after.decode("utf-8") == EXPECTED_HAPPY_TEXT
    revision = payload["saved_files"][0]["document_revision"]
    assert revision == _sha256(zh_after)
    assert all(entry["document_revision"] == revision for entry in entries)
    assert zh_after.count(b"\r\n") == zh_before.count(b"\r\n")

    # 术语被使用：prompt 携带词条与要求译名，译文含译名，无 term_deviation。
    blocked_prompt = next(p for p in prompts
                          if encode_source_value(BLOCKED_SOURCE) in p)
    assert "PROJECT GLOSSARY" in blocked_prompt
    assert '"job" -> "任务"' in blocked_prompt
    blocked_row = next(entry for entry in entries if entry["source"] == BLOCKED_SOURCE)
    assert GLOSSARY["job"] in blocked_row["translation"]
    assert all(entry["codes"] == [] and entry["warnings"] == [] for entry in entries)

    # 复扫后：对应疑似漏译告警（及其余告警）全部解决，审校集合清零。
    rescan = payload["saved_files"][0]["rescan"]
    assert rescan["active_issues"] == 0
    assert rescan["resolved_issues"] == 7
    after = _issues(client, es)
    assert after["total"] == 0
    assert not any(item["error_code"] == "es.suspected_missing_translation"
                   for item in after["issues"])


# ---------------------------------------------------------------------------
# ② 治理路径：丢变量的译文 → 该条 rejected 记原因，其余正常落盘，
#    坏译文不出现在任何文件。
# ---------------------------------------------------------------------------
def test_governance_rejects_variable_dropping_entry_without_any_trace(
        client, es_rehearsal_project, monkeypatch):
    es = es_rehearsal_project
    _scan(client, es, glossary=GLOSSARY, declared_retained=DECLARED_RETAINED)
    dialog_key = _key_by_source(client, es, DIALOG_SOURCE)
    zh_before = es.zh_file.read_bytes()

    _patch_provider(monkeypatch, _fake_transport(BAD_TRANSLATIONS))
    response = _job(client, es)
    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["totals"] == {"saved": 5, "rejected": 1, "failed": 0}
    dialog_row = next(entry for entry in payload["entries"]
                      if entry["source"] == DIALOG_SOURCE)
    assert dialog_row["status"] == "rejected"
    assert dialog_row["key"] == dialog_key
    assert "es.placeholder_missing" in dialog_row["codes"]
    assert "placeholder" in dialog_row["reason"].lower()
    # 被拒译文连同原因记录在任务结果上（修复是后续批次）。
    assert dialog_row["translation"] == BAD_TRANSLATIONS[DIALOG_SOURCE]

    # 其余五条正常落盘。
    others = [entry for entry in payload["entries"]
              if entry["source"] != DIALOG_SOURCE]
    assert all(entry["status"] == "saved" for entry in others)

    # 坏译文不出现在任何文件：中文文件里 dialog 行原样保留（变量未丢），
    # sidecar 不含坏译文、也不含 placeholder_missing 记录。
    zh_after = es.zh_file.read_bytes()
    assert zh_after != zh_before
    text = zh_after.decode("utf-8")
    assert "飞抵目的地" not in text
    assert DIALOG_SOURCE in text
    assert all(GOOD_TRANSLATIONS[source] in text
               for source in EMPTY_SLOT_SOURCES + [NAME_SOURCE])
    sidecar_text = Path(payload["scan"]["sidecar_path"]).read_text(encoding="utf-8")
    assert "飞抵目的地" not in sidecar_text
    assert "es.placeholder_missing" not in sidecar_text

    # 落盘保真与告警语义：修订哈希 = 盘上字节；被拒条目的 unregistered_english
    # 告警仍在审校集合（留给外部 Agent 处理），其余告警全部解决。
    assert payload["saved_files"][0]["document_revision"] == _sha256(zh_after)
    after = _issues(client, es)
    assert after["total"] == 1
    assert after["issues"][0]["key"] == dialog_key
    assert after["issues"][0]["error_code"] == "es.unregistered_english"


# ---------------------------------------------------------------------------
# ③ 失败路径：transport 永远抛错 → 如实失败、无半写、可重试。
# ---------------------------------------------------------------------------
def test_transport_failure_honest_no_half_write_and_retryable(
        client, es_rehearsal_project, monkeypatch):
    es = es_rehearsal_project
    # 预扫描带同作业一致的规则数据，使 sidecar 基线与作业扫描字节等价，
    # 从而「sidecar 未被改写」成为可判定的断言。
    scan = _scan(client, es, glossary=GLOSSARY, declared_retained=DECLARED_RETAINED)
    sidecar = Path(scan["sidecar_path"])
    sidecar_before = _sha256(sidecar.read_bytes())
    zh_before = es.zh_file.read_bytes()
    before = [item["issue_id"] for item in _issues(client, es)["issues"]]

    _patch_provider(monkeypatch, _fake_transport(
        {}, error=RuntimeError("connection refused")))
    response = _job(client, es)
    assert response.status_code == 502, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "es_translate_transport_failed"
    assert "no translation was saved" in detail["message"]

    # 无半写：中文文件字节不变；sidecar 未被改写；告警集合原样。
    assert es.zh_file.read_bytes() == zh_before
    assert _sha256(sidecar.read_bytes()) == sidecar_before
    assert [item["issue_id"] for item in _issues(client, es)["issues"]] == before

    # 可重试：同一任务换上可用 transport 重跑即成功。
    _patch_provider(monkeypatch, _fake_transport(GOOD_TRANSLATIONS))
    retry = _job(client, es)
    assert retry.status_code == 200, retry.text
    retry_payload = retry.json()
    assert retry_payload["totals"] == {"saved": 6, "rejected": 0, "failed": 0}
    assert es.zh_file.read_bytes().decode("utf-8") == EXPECTED_HAPPY_TEXT
    assert retry_payload["saved_files"][0]["document_revision"] == \
        _sha256(es.zh_file.read_bytes())
    assert _issues(client, es)["total"] == 0


# ---------------------------------------------------------------------------
# ④ 与外部 Agent 路径的一致性：同一文件先 translate-job 再 /save 人工修订
#    （含 422 场景），两条链路共享同一预检与告警语义。
# ---------------------------------------------------------------------------
def test_translate_job_then_manual_save_share_precheck_and_alert_semantics(
        client, es_rehearsal_project, monkeypatch):
    es = es_rehearsal_project
    _scan(client, es, glossary=GLOSSARY, declared_retained=DECLARED_RETAINED)
    name_key = _key_by_source(client, es, NAME_SOURCE)
    dialog_key = _key_by_source(client, es, DIALOG_SOURCE)

    # 模型驱动：内嵌任务只处理四个空词槽（上限=4），质量条目留在审校集合。
    _patch_provider(monkeypatch, _fake_transport(GOOD_TRANSLATIONS))
    response = _job(client, es, limit=4)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["totals"] == {"saved": 4, "rejected": 0, "failed": 0}
    assert {entry["candidate_reason"] for entry in payload["entries"]} == \
        {"es.suspected_missing_translation"}
    remaining = _issues(client, es)
    assert {item["error_code"] for item in remaining["issues"]} == {
        "es.whitespace_anomaly", "es.unregistered_english"}

    zh_after_job = es.zh_file.read_bytes()
    sidecar_after_job = _sha256(
        Path(payload["scan"]["sidecar_path"]).read_bytes())

    # 外部 Agent 手工链路（同一文件），422 场景一：候选引入结构错误（丢占位符）
    # ——与内嵌路线逐条拒绝的是同一规则组、同一规则码，落盘前被拒。
    structural = _save_manual(client, es, [
        {"key": name_key, "translation": GOOD_TRANSLATIONS[NAME_SOURCE]},
        {"key": dialog_key, "translation": "飞抵目的地，交付商品。"},
    ], base_revision=_revision(client, es))
    assert structural.status_code == 422, structural.text
    detail = structural.json()["detail"]
    assert detail["code"] == "es_structural_rejected"
    assert any(finding["key"] == dialog_key
               and finding["error_code"] == "es.placeholder_missing"
               for finding in detail["findings"])
    assert es.zh_file.read_bytes() == zh_after_job
    assert _sha256(Path(payload["scan"]["sidecar_path"]).read_bytes()) == \
        sidecar_after_job

    # 422 场景二：重复 key（请求形状错误，与预检无关的显式拒绝）。
    duplicate = _save_manual(client, es, [
        {"key": name_key, "translation": GOOD_TRANSLATIONS[NAME_SOURCE]},
        {"key": name_key, "translation": GOOD_TRANSLATIONS[NAME_SOURCE]},
    ], base_revision=_revision(client, es))
    assert duplicate.status_code == 422, duplicate.text
    assert duplicate.json()["detail"]["code"] == "es_duplicate_candidate_keys"
    assert es.zh_file.read_bytes() == zh_after_job

    # 成功的人工修订：修复剩余两条质量告警 → 同一局部复扫语义更新告警集合，
    # 文档修订哈希 = 盘上字节 sha256；最终文件与快乐路径逐字节一致（两条链路
    # 在同一 save_revision 契约上汇合）。
    saved = _save_manual(client, es, [
        {"key": name_key, "translation": GOOD_TRANSLATIONS[NAME_SOURCE]},
        {"key": dialog_key, "translation": GOOD_TRANSLATIONS[DIALOG_SOURCE]},
    ], base_revision=_revision(client, es))
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["status"] == "success"
    assert sorted(body["saved_keys"]) == sorted([name_key, dialog_key])
    assert body["document_revision"] == _sha256(es.zh_file.read_bytes())
    assert body["rescan"]["active_issues"] == 0
    assert _issues(client, es)["total"] == 0
    assert es.zh_file.read_bytes().decode("utf-8") == EXPECTED_HAPPY_TEXT


# ---------------------------------------------------------------------------
# ⑤ agent 驱动与模型驱动汇合：跑完 translate-job 后 issues 里剩余告警
#    （含模型自带质量告警的译文产生的告警）逐条被外部 Agent 经 context/save
#    处理。
# ---------------------------------------------------------------------------
def test_remaining_alerts_after_job_resolvable_by_agent_via_context_save(
        client, es_rehearsal_project, monkeypatch):
    es = es_rehearsal_project
    _scan(client, es, glossary=GLOSSARY, declared_retained=DECLARED_RETAINED)
    blocked_key = _key_by_source(client, es, BLOCKED_SOURCE)
    name_key = _key_by_source(client, es, NAME_SOURCE)
    dialog_key = _key_by_source(client, es, DIALOG_SOURCE)

    # 模型驱动：四个空词槽全部落盘，其中 blocked 译文带内部双空格 → 质量告警
    # 随受控保存的局部复扫进入审校集合（模型驱动路线自己制造的新告警）。
    _patch_provider(monkeypatch, _fake_transport(SLOPPY_TRANSLATIONS))
    response = _job(client, es, limit=4)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["totals"] == {"saved": 4, "rejected": 0, "failed": 0}
    blocked_row = next(entry for entry in payload["entries"]
                       if entry["source"] == BLOCKED_SOURCE)
    assert blocked_row["status"] == "saved"
    assert any(warning["error_code"] == "es.whitespace_anomaly"
               for warning in blocked_row["warnings"])

    # 剩余告警：模型制造的一条 + 留在队列的两条，全部可被外部 Agent 取用。
    issues = _issues(client, es)["issues"]
    assert {(item["key"], item["error_code"]) for item in issues} == {
        (blocked_key, "es.whitespace_anomaly"),
        (name_key, "es.whitespace_anomaly"),
        (dialog_key, "es.unregistered_english"),
    }

    # 外部 Agent 逐条：context 取上下文（条目现值/原文/同块上下文/术语）
    # → save 提交修订（每步用 context 返回的 document_revision 作 base）。
    fixes = {
        blocked_key: GOOD_TRANSLATIONS[BLOCKED_SOURCE],
        name_key: GOOD_TRANSLATIONS[NAME_SOURCE],
        dialog_key: GOOD_TRANSLATIONS[DIALOG_SOURCE],
    }
    for issue in list(issues):
        context_response = client.post("/api/agent/endless-sky/context", json={
            "project_id": es.project_id, "file_id": es.file_id,
            "key": issue["key"], "glossary": GLOSSARY,
        })
        assert context_response.status_code == 200, context_response.text
        context = context_response.json()
        assert context["key"] == issue["key"]
        assert context["source"] == issue["source_str"]
        assert context["target"] == issue["target_str"]
        assert context["block_context"]
        if issue["key"] == blocked_key:
            # 汇合点：Agent 看到的现值正是模型驱动路线落盘的带告警译文。
            assert context["target"] == SLOPPY_TRANSLATIONS[BLOCKED_SOURCE]
            assert {"term": "job", "rendering": "任务",
                    "appears_in_source": True} in context["related_terms"]
        saved = _save_manual(client, es,
                             [{"key": issue["key"],
                               "translation": fixes[issue["key"]]}],
                             base_revision=context["document_revision"])
        assert saved.status_code == 200, saved.text

    # 汇合完成：模型制造与遗留的告警全部被 Agent 链路解决，告警集合清零；
    # 最终文件与快乐路径逐字节一致。
    assert _issues(client, es)["total"] == 0
    assert es.zh_file.read_bytes().decode("utf-8") == EXPECTED_HAPPY_TEXT
