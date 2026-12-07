"""M4 评审版：完整 Agent 审校演练与重启恢复（remis_migration_review.md §6-M4）。

一个端到端套件，TestClient 进程内跑完「外部 Agent 取告警 → 读上下文 → 提交修改 →
处理质量误报/暂缓 → 重启 Remis → 恢复验证」，验收边界（§6-M4）逐条覆盖：

- 模型 transport 替换为「调用即失败」的测试桩（autouse fixture，直接打在
  ``scripts.core.api_handler.get_handler`` 工厂及所有按值导入它的模块上），
  整个演练在桩保持武装的情况下全部通过 → 证明全流程不依赖任何模型调用；
- 扫描对象是 endless-sky-zh 的代表性子集：从只读参考树 ``es_translation/``
  原样复制的真实文件对 ``substitutions.txt``（es_translation/ 只读，测试只在
  tmp_path 副本上注入缺陷）， defects 全部落在告警指向的条目上；
- 重启语义（TestClient 等价方案）：拆除进程内存储会话（db_manager 引擎、
  archive sqlite 连接、全部路由层服务单例），再只从持久化路径重建应用上下文
  ——项目库 sqlite、archive sqlite、zh 树、来源 manifest、告警 sidecar 全部
  重新从磁盘加载，验证修改、archive、告警状态与版本一致。真实重启需要
  服务器进程（超出 TestClient 能力），见模块尾注与 StageReport notes；
- 陈旧修订被拒绝（过期 base_revision → 409，字节与 sidecar 不动）；
- 注入保存失败（IO 层两次注入：文件写入失败 / archive 更新失败）→ 状态可
  恢复、不产生半写（game_adapters/proofreading.py:134 的回滚路径被真实执行）；
- 结构错误候选在落盘前被拒（§4.4 预检=保存）；决定接口不能豁免结构错误
  （§4.1/§5）。

全程不配置任何 provider、不调用模型；preflight 仍如实报告 provider 未配置
（§5 末段：不设假 provider）。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sys
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from scripts.core.agent_service import AgentRegistry
from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.workflow_bridge import MANIFEST, _manifest_text

# ---------------------------------------------------------------------------
# 代表性子集：真实 es_translation 文件对（只读参考树 → tmp 副本注入缺陷）。
# substitutions.txt 探针结论：4 条目、规则零告警（干净基线），另两个真实
# 候选文件不可用——human/hails.txt 带 593 条存量质量告警（噪声不可控），
# confusions.txt 解析为 0 条目，故选它做确定性子集。
# ---------------------------------------------------------------------------
ES_TRANSLATION_ROOT = Path(__file__).resolve().parents[2] / "es_translation"
REAL_PAIR = "substitutions.txt"
TREE_RELATIVE = REAL_PAIR

GLOSSARY = {"start planet": "起始星球"}
PH_TOKEN = "<start planet>"
REFERENCE_ROOT = ES_TRANSLATION_ROOT / "翻译依据"

# 真实 zh 文件的确定缺陷（只改 zh 副本，英文源树不动）：
# 第 16 行丢掉 <start planet> 占位符 → es.placeholder_missing（结构，blocking）
#   + es.term_deviation（质量误报：术语只出现在占位符 token 内）；
# 第 22 行译文清空 → es.suspected_missing_translation（质量，暂缓决定对象）。
_LINE16_DIRTY = ('\t"<home planet>" "<start planet>"',
                 '\t"<home planet>" "初始星球"')
_LINE22_DIRTY = ('\t"<home system>" "Sol"',
                 '\t"<home system>" ""')
# 真实修改（提交给保存接口的候选）：
# 修复 = 恢复占位符 token（与冻结英文源一致，whitespace/英文保留规则静默）；
# 收尾 = 空译文补成「索尔」（疑似漏译消除）。
_LINE16_FIX = '\t"<home planet>" "<start planet>"'
_LINE22_FINAL = '\t"<home system>" "索尔"'

LINE16 = 16   # 1-based 物理行号（与真实文件一致）
LINE17 = 17
LINE21 = 21
LINE22 = 22


def _defect_zh(text: str) -> str:
    for old, new in (_LINE16_DIRTY, _LINE22_DIRTY):
        assert text.count(old) == 1, old
        text = text.replace(old, new, 1)
    return text


# ---------------------------------------------------------------------------
# 模型 transport「调用即失败」测试桩（评审 §6-M4 验收项）。
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def failing_model_transport(monkeypatch):
    """把模型 transport 换成调用即失败的桩：工厂本身 + 所有已按值导入的模块。

    覆盖边界（如实声明）：``get_handler`` 工厂（scripts/core/api_handler.py:62）
    与此刻 sys.modules 中按值绑定了它的 scripts.* 模块全部被替换；参数默认值
    形式引用（handler_factory=get_handler）无法重绑，但 ES 审校链路不经过它们。
    桩武装状态下整套演练必须全部通过 —— 任何模型调用都会让测试爆炸。
    """
    import scripts.core.api_handler as api_handler_module

    def _transport_must_not_be_called(*args, **kwargs):
        raise AssertionError(
            "model transport invoked during the Endless Sky review rehearsal; "
            "the M4 loop must complete without any model call")

    original = api_handler_module.get_handler
    monkeypatch.setattr(api_handler_module, "get_handler", _transport_must_not_be_called)
    rebound = ["scripts.core.api_handler"]
    for name, module in list(sys.modules.items()):
        if (name.startswith("scripts.") and module is not None
                and getattr(module, "get_handler", None) is original):
            monkeypatch.setattr(module, "get_handler", _transport_must_not_be_called)
            rebound.append(name)
    yield SimpleNamespace(rebound=sorted(set(rebound)))


# ---------------------------------------------------------------------------
# 隔离夹具（M1/M2 套件同一模式：tmp 库 + 路由重接 + 无 provider）。
# ---------------------------------------------------------------------------
@pytest.fixture
def client():
    from scripts.web_server import app

    return TestClient(app)


@pytest.fixture
def archive(tmp_path, monkeypatch):
    """Isolated translation archive database."""
    import scripts.core.archive_manager as module

    monkeypatch.setattr(module, "MODS_CACHE_DB_PATH", str(tmp_path / "archive.sqlite"))
    manager = module.ArchiveManager()
    manager.initialize_database()
    yield manager
    manager.close()


@pytest.fixture
def isolated_db(tmp_path):
    """Point the project database at tmp_path."""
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
    registry = AgentRegistry(str(tmp_path / "agent-registry.json"))
    monkeypatch.setattr(agent_router, "project_manager", manager)
    monkeypatch.setattr(agent_router, "agent_registry", registry)
    monkeypatch.setattr(agent_router.validation_projection, "project_manager", manager)
    monkeypatch.setattr(proofreading_router, "proofreading_service", service)
    monkeypatch.setattr(projects_router, "project_manager", manager)
    monkeypatch.setattr(es_agent_router, "proofreading_service", service)
    # 模拟「没有配置任何 provider」：凭据查询一律为空（preflight 如实上报）。
    monkeypatch.setattr(agent_router, "get_api_key", lambda *args, **kwargs: None)
    return SimpleNamespace(
        manager=manager, archive=archive, tmp_path=tmp_path,
        db_path=str(isolated_db), registry_path=str(tmp_path / "agent-registry.json"),
    )


@pytest.fixture
def es_project(client, workspace):
    """endless-sky-zh 代表性子集项目：真实文件对 + zh 副本缺陷 + manifest + 导入。"""
    mod = workspace.tmp_path / "es-zh-mod"
    en_file = mod / "data" / REAL_PAIR
    zh_file = mod / "zh_cn" / REAL_PAIR
    origin_en = ES_TRANSLATION_ROOT / "data" / PurePosixPath(REAL_PAIR)
    origin_zh = ES_TRANSLATION_ROOT / "zh_cn" / PurePosixPath(REAL_PAIR)
    assert origin_en.is_file() and origin_zh.is_file(), "es_translation real pair missing"
    en_file.parent.mkdir(parents=True)
    zh_file.parent.mkdir(parents=True)
    shutil.copyfile(origin_en, en_file)  # 只读参考树 → 工作区副本（字节一致）
    source_bytes = en_file.read_bytes()

    zh_dirty = _defect_zh(origin_zh.read_bytes().decode("utf-8"))
    zh_file.write_bytes(zh_dirty.encode("utf-8"))
    zh_bytes = zh_file.read_bytes()
    assert zh_bytes.count(b"\r\n") == 23  # 真实文件 CRLF 行尾在副本中保持

    # 来源 manifest：冻结英文源哈希 + 语言 + 绑定表（评审 §3.3）。
    adapter = EndlessSkyAdapter()
    en_doc = adapter.parse(en_file, {"project_root": str(mod), "source_root": str(mod)})
    manifest_text = _manifest_text(
        mod / "zh_cn", en_doc, "endless_sky",
        {TREE_RELATIVE: zh_dirty}, {"code": "zh-CN"},
    )
    (mod / "zh_cn" / MANIFEST).write_text(manifest_text, encoding="utf-8", newline="")
    manifest = json.loads(manifest_text)
    record = manifest["files"][TREE_RELATIVE]
    assert record["source_hash"] == hashlib.sha256(source_bytes).hexdigest()
    assert record["language"] == "zh-CN"

    plan = client.post("/api/agent/projects/plan", json={
        "name": "endless-sky-zh M4",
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

    config = client.post(
        f"/api/project/{project_id}/config",
        json={"translation_dirs": [str(mod / "zh_cn")]},
    )
    assert config.status_code == 200, config.text
    upload = client.post(f"/api/project/{project_id}/upload-translations")
    assert upload.status_code == 200, upload.text
    assert upload.json()["status"] == "success", upload.json()
    assert upload.json()["match_count"] == len(en_doc.entries) == 4, upload.json()

    files = client.get(f"/api/project/{project_id}/files").json()
    by_type = {item["file_type"]: item for item in files}
    assert by_type["source"]["file_type"] == "source"
    assert Path(by_type["source"]["file_path"]).resolve() == en_file.resolve()
    assert Path(by_type["translation"]["file_path"]).resolve() == zh_file.resolve()

    return SimpleNamespace(
        mod=mod, en_file=en_file, zh_file=zh_file,
        project_id=project_id, file_id=by_type["translation"]["file_id"],
        source_bytes=source_bytes, zh_bytes=zh_bytes,
        adapter=adapter, workspace=workspace,
    )


# ---------------------------------------------------------------------------
# HTTP 助手（告警规则依赖 —— glossary —— 在整个演练中保持一致，保证
# issue_id / observation_fingerprint 跨重启稳定可协调）。
# ---------------------------------------------------------------------------
def _scan(client, es, **overrides):
    body = {"project_id": es.project_id, "glossary": GLOSSARY}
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


def _issue(payload, error_code):
    matches = [item for item in payload["issues"] if item["error_code"] == error_code]
    assert len(matches) == 1, (error_code, len(matches))
    return matches[0]


def _context(client, es, key):
    response = client.post("/api/agent/endless-sky/context", json={
        "project_id": es.project_id, "file_id": es.file_id,
        "key": key, "glossary": GLOSSARY,
        "reference_root": str(REFERENCE_ROOT),
    })
    assert response.status_code == 200, response.text
    return response.json()


def _save(client, es, entries, *, base_revision):
    context = _context(client, es, next(iter(_keys_by_line(es).values())))
    return client.post("/api/agent/endless-sky/save", json={
        "project_id": es.project_id,
        "file_id": es.file_id,
        "approved": True,               # schemas/proofreading.py:34 约束
        "base_revision": base_revision,
        "source_revision": hashlib.sha256(es.en_file.read_bytes()).hexdigest(),
        "config_revision": context["config_revision"],
        "entries": entries,
        "glossary": GLOSSARY,
    })


def _decision(client, es, record, *, decision, reason, fingerprint=None):
    body = {
        "project_id": es.project_id,
        "issue_id": record["issue_id"],
        "decision": decision,
        "reason": reason,
    }
    if fingerprint is None:
        fingerprint = record.get("observation_fingerprint")
    if fingerprint is not None:
        body["observation_fingerprint"] = fingerprint
    return client.post("/api/agent/endless-sky/issues/decision", json=body)


def _revision(client, es):
    response = client.get(f"/api/proofread/{es.project_id}/{es.file_id}/revision")
    assert response.status_code == 200, response.text
    return response.json()["document_revision"]


def _archive_rows(es, archive):
    rows = archive.get_entries(
        project_id=es.project_id, file_path=TREE_RELATIVE, language="zh-CN")
    return {row["key"]: row["translation"] for row in rows}


def _keys_by_line(es):
    doc = es.adapter.parse_text(es.zh_file.read_text(encoding="utf-8"), es.zh_file,
                                {"relative_path": TREE_RELATIVE})
    return {entry.line_number: entry.key for entry in doc.entries}


def _sidecar(es) -> Path:
    return es.mod / ".remis_errors.json"


def _sidecar_bytes(es) -> bytes:
    return _sidecar(es).read_bytes()


def _line_split(data: bytes) -> list[bytes]:
    return data.split(b"\r\n")


# ---------------------------------------------------------------------------
# 重启语义（TestClient 等价方案）：拆进程内存储会话 → 只从持久化路径重建。
# ---------------------------------------------------------------------------
def _rebuild_application_context(workspace):
    """重建应用上下文/存储会话：等价于进程重启后的冷启动装配。

    - db_manager：关闭并丢弃全部引擎，引擎随下一次使用按同一持久化路径重建；
    - archive：关闭旧 sqlite 连接，新 ArchiveManager 在同一文件上重开
      （CREATE TABLE IF NOT EXISTS，数据在盘）；
    - 项目库 / 校对 / Agent ES 服务 / registry：全部新实例，从磁盘重新加载；
    - 路由层单例重新指向重建后的实例（老实例随会话拆除一并弃用）。
    不重建的只有进程级 Python 模块缓存 —— 这是 TestClient 等价方案相对真实
    服务器重启的局限，StageReport notes 如实说明。
    """
    from scripts.core.archive_manager import ArchiveManager
    from scripts.core.db_manager import db_manager
    from scripts.core.project_manager import ProjectManager
    from scripts.core.repositories.project_repository import ProjectRepository
    from scripts.core.services.file_service import FileService
    from scripts.core.services.proofreading_service import ProofreadingService
    from scripts.core.services.translation_archive_service import TranslationArchiveService
    from scripts.routers import agent as agent_router
    from scripts.routers import agent_endless_sky as es_agent_router
    from scripts.routers import proofreading as proofreading_router
    from scripts.routers import projects as projects_router

    asyncio.run(db_manager.close_async_engine())
    sync_engine = getattr(db_manager, "_sync_engine", None)
    if sync_engine is not None:
        sync_engine.dispose()
        del db_manager._sync_engine
    workspace.archive.close()

    rebuilt_archive = ArchiveManager()
    assert rebuilt_archive.initialize_database()
    repository = ProjectRepository(str(workspace.db_path))
    manager = ProjectManager(
        file_service=FileService(),
        project_repository=repository,
        archive_service=TranslationArchiveService(am=rebuilt_archive),
        db_path=str(workspace.db_path),
    )
    service = ProofreadingService(project_manager=manager, archive_manager=rebuilt_archive)
    registry = AgentRegistry(str(workspace.registry_path))
    # 路由层直接 setattr：workspace 夹具的 monkeypatch 拆除时统一还原原始单例。
    agent_router.project_manager = manager
    agent_router.agent_registry = registry
    agent_router.validation_projection.project_manager = manager
    proofreading_router.proofreading_service = service
    projects_router.project_manager = manager
    es_agent_router.proofreading_service = service
    return SimpleNamespace(archive=rebuilt_archive, manager=manager, registry=registry)


# ---------------------------------------------------------------------------
# ① 主演练：告警 → 上下文 → 修改 → 决定 → 重启 → 恢复 → 陈旧修订 → 收尾保存。
# ---------------------------------------------------------------------------
def test_m4_review_rehearsal_full_cycle_and_restart_recovery(client, es_project):
    es = es_project
    en_hash = hashlib.sha256(es.en_file.read_bytes()).hexdigest()

    # -- 0. 测试桩武装证明 + preflight 如实报告（无 provider，不设假 provider）--
    import scripts.core.api_handler as api_handler_module
    with pytest.raises(AssertionError, match="model transport invoked"):
        api_handler_module.get_handler("openai")   # 调用即失败 → 桩已武装
    preflight = client.get("/api/agent/preflight")
    assert preflight.status_code == 200, preflight.text
    setup = preflight.json()["provider_setup"]
    assert setup["api_key_configured"] is False
    assert setup["setup_required"] is True
    assert setup["configured_cloud_providers"] == []

    # -- ① 扫描：真实子集上的确定性告警集合 --
    report = _scan(client, es)
    assert report["ruleset_version"] == "es-v2"
    assert [item["file_name"] for item in report["scanned_files"]] == [TREE_RELATIVE]
    assert report["failed_files"] == []
    assert report["sidecar_updated"] is True
    assert report["total_active_issues"] == 3
    assert report["counts"] == {
        "es.placeholder_missing": 1,
        "es.term_deviation": 1,
        "es.suspected_missing_translation": 1,
    }

    # 重复扫描幂等（§4.3）：不新增记录，sidecar 字节不变。
    sidecar_hash = hashlib.sha256(_sidecar_bytes(es)).hexdigest()
    second = _scan(client, es)
    assert second["sidecar_updated"] is False
    assert second["scanned_files"][0]["new_issues"] == 0
    assert second["scanned_files"][0]["preserved_decisions"] == 3
    assert hashlib.sha256(_sidecar_bytes(es)).hexdigest() == sidecar_hash

    # -- ② 列告警（分页）：全文 ID 不截断，结构错误保持真实等级（§4.2）--
    payload = _issues(client, es)
    assert payload["total"] == 3
    assert payload["ruleset_version"] == "es-v2"
    page1 = _issues(client, es, limit=2, offset=0)
    assert [item["error_code"] for item in page1["issues"]]
    assert len(page1["issues"]) == 2
    page2 = _issues(client, es, limit=2, offset=2)
    assert len(page2["issues"]) == 1 and page2["total"] == 3
    assert _issues(client, es, limit=2, offset=3)["issues"] == []
    for item in payload["issues"]:
        assert len(item["issue_id"]) == 64
        assert len(item["observation_fingerprint"]) == 64

    keys = _keys_by_line(es)
    structural = _issue(payload, "es.placeholder_missing")
    assert structural["key"] == keys[LINE16]
    assert structural["blocking"] is True
    assert structural["severity"] == "error"
    assert structural["classification"] == "validation_failure"
    assert structural["review_queue"] is False
    deviation = _issue(payload, "es.term_deviation")
    assert deviation["key"] == keys[LINE16]
    assert deviation["classification"] == "human_review"
    assert deviation["review_queue"] is True
    assert deviation["blocking"] is False
    suspected = _issue(payload, "es.suspected_missing_translation")
    assert suspected["key"] == keys[LINE22]

    # -- ③ 取上下文（有界条目视图）：当前条目/源/目标/块上下文/术语/资料入口 --
    context = _context(client, es, structural["key"])
    assert context["key"] == keys[LINE16]
    assert context["line_number"] == LINE16
    assert context["source"] == PH_TOKEN
    assert context["target"] == "初始星球"
    assert context["raw_line"] == '\t"<home planet>" "初始星球"'
    assert context["block_context"], "同物理块兄弟 token 应非空"
    assert [term["term"] for term in context["related_terms"]] == ["start planet"]
    references = {item["name"]: item for item in context["reference_material"]}
    assert set(references) == {"substitutions_翻译依据.md", "general_翻译依据.md", "universal_翻译依据.md"}
    assert all(item["path"] for item in references.values())
    # 资料入口是路径引用（评审 §3.1：不做知识编译）；general 存在于参考树，
    # substitutions 命名空间没有专门文件 → available=False 如实返回。
    assert references["general_翻译依据.md"]["available"] is True
    assert references["substitutions_翻译依据.md"]["available"] is False
    stale_revision = context["document_revision"]      # 稍后用于陈旧修订注入
    assert stale_revision == hashlib.sha256(es.zh_bytes).hexdigest()
    assert context["source_revision"] == en_hash
    assert context["source_matches_manifest"] is True

    empty_context = _context(client, es, suspected["key"])
    assert empty_context["target"] == ""        # 空译文是当前值，不是缺失

    # -- 落盘前拒绝（§4.4）：合并文档仍有结构错误 / 候选自带结构错误 --
    zh_before = es.zh_file.read_bytes()
    revision_before = _revision(client, es)

    blocked = _save(client, es,
                    [{"key": suspected["key"], "translation": "索尔"}],
                    base_revision=revision_before)
    assert blocked.status_code == 422, blocked.text
    detail = blocked.json()["detail"]
    assert detail["code"] == "es_structural_rejected"
    assert (keys[LINE16], "es.placeholder_missing") in {
        (item["key"], item["error_code"]) for item in detail["findings"]}
    assert es.zh_file.read_bytes() == zh_before          # 字节未动
    assert _revision(client, es) == revision_before      # 版本未动
    assert hashlib.sha256(_sidecar_bytes(es)).hexdigest() == sidecar_hash  # 告警未动

    injected = _save(client, es,
                     [{"key": _other_key(keys), "translation": "地球<bogus>"}],
                     base_revision=revision_before)
    assert injected.status_code == 422, injected.text
    assert any(item["error_code"] == "es.placeholder_added"
               for item in injected.json()["detail"]["findings"])
    assert es.zh_file.read_bytes() == zh_before

    # -- 决定接口不能豁免结构错误（§4.1/§5）--
    exempt = _decision(client, es, structural, decision="ignored",
                       reason="试图豁免结构错误")
    assert exempt.status_code == 422, exempt.text
    assert exempt.json()["detail"]["code"] == "es_decision_not_allowed"
    assert hashlib.sha256(_sidecar_bytes(es)).hexdigest() == sidecar_hash

    # -- ④ 提交真实修改：恢复占位符 token（告警指向的条目）--
    saved = _save(client, es,
                  [{"key": structural["key"], "translation": PH_TOKEN}],
                  base_revision=stale_revision)
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["status"] == "success"
    assert body["saved_keys"] == [structural["key"]]
    zh_after_fix = es.zh_file.read_bytes()
    assert body["document_revision"] == hashlib.sha256(zh_after_fix).hexdigest()
    assert _revision(client, es) == body["document_revision"]
    # 字节级：仅第 16 行被改写，CRLF 与其余行保持。
    before_lines, after_lines = _line_split(zh_before), _line_split(zh_after_fix)
    assert len(after_lines) == len(before_lines)
    changed = [i for i, (a, b) in enumerate(zip(before_lines, after_lines)) if a != b]
    assert changed == [LINE16 - 1]
    assert after_lines[LINE16 - 1] == _LINE16_FIX.encode("utf-8")
    assert after_lines[LINE22 - 1] == _LINE22_DIRTY[1].encode("utf-8")
    # 英文源只读：哈希不变。
    assert hashlib.sha256(es.en_file.read_bytes()).hexdigest() == en_hash
    # 预检随保存返回的质量告警：术语误报仍在（质量级放行，不阻塞保存）。
    assert any(item["error_code"] == "es.term_deviation" for item in body["warnings"])
    # 局部复扫：结构错误消除，质量告警保留。
    rescan = body["rescan"]
    assert rescan["file_name"] == TREE_RELATIVE
    assert "es.placeholder_missing" not in rescan["error_code_counts"]
    assert rescan["error_code_counts"] == {
        "es.suspected_missing_translation": 1, "es.term_deviation": 1}

    # 保存后的告警集合：issue 身份稳定（§4.3：project+lang+file+key+rule+term），
    # target 变化体现在 observation_fingerprint 上（reconcile 以此重开观察）；
    # placeholder_missing 不再触发 → 记录随复扫解决。
    after = _issues(client, es)
    assert after["total"] == 2
    assert {item["error_code"] for item in after["issues"]} == {
        "es.term_deviation", "es.suspected_missing_translation"}
    deviation_now = _issue(after, "es.term_deviation")
    assert deviation_now["issue_id"] == deviation["issue_id"]
    assert deviation_now["observation_fingerprint"] != deviation["observation_fingerprint"]

    # -- ⑤ 记录决定：一条质量误报忽略 + 一条暂缓（理由 + 观察指纹）--
    ignored = _decision(client, es, deviation_now, decision="ignored",
                        reason="术语只出现在占位符 token 内，译文按上游保留 token，属误报")
    assert ignored.status_code == 200, ignored.text
    ignored_body = ignored.json()
    assert ignored_body["status"] == "ignored"
    assert ignored_body["assessment"]["decision"] == "ignored"
    assert ignored_body["observation_fingerprint"] == deviation_now["observation_fingerprint"]

    deferred = _decision(client, es, _issue(_issues(client, es),
                                            "es.suspected_missing_translation"),
                         decision="deferred", reason="暂缓：等待 Sol 定名讨论")
    assert deferred.status_code == 200, deferred.text
    assert deferred.json()["status"] == "detected"   # 暂缓不改状态（§4.3）
    assert deferred.json()["assessment"]["decision"] == "deferred"

    # 过期观察指纹被拒。
    stale_fp = _decision(client, es, deviation_now, decision="ignored",
                         reason="迟到决定", fingerprint="0" * 64)
    assert stale_fp.status_code == 409
    assert stale_fp.json()["detail"]["code"] == "es_decision_stale"

    # 默认活动视图隐藏 ignored；显式过滤可见；sidecar 持久化了决定。
    active = _issues(client, es)
    assert active["total"] == 1
    assert active["issues"][0]["assessment"]["decision"] == "deferred"
    ignored_view = _issues(client, es, status="ignored")
    assert ignored_view["total"] == 1
    assert ignored_view["issues"][0]["issue_id"] == deviation_now["issue_id"]
    assert ignored_view["issues"][0]["assessment"]["reason"].startswith("术语只出现")
    sidecar_records = {r["issue_id"]: r for r in
                       json.loads(_sidecar_bytes(es).decode("utf-8"))}
    assert sidecar_records[deviation_now["issue_id"]]["status"] == "ignored"
    assert sidecar_records[active["issues"][0]["issue_id"]]["assessment"][
        "decision"] == "deferred"

    # 重启前快照（重启后逐一对照）。
    snapshot = {
        "zh_bytes": es.zh_file.read_bytes(),
        "sidecar": _sidecar_bytes(es),
        "revision": _revision(client, es),
        "archive": _archive_rows(es, es.workspace.archive),
        "manifest": (es.mod / "zh_cn" / MANIFEST).read_bytes(),
    }
    assert snapshot["revision"] == body["document_revision"]

    # -- ⑥ 重启：拆除进程内会话，从持久化路径重建应用上下文 --
    rebuilt = _rebuild_application_context(es.workspace)
    client = TestClient(client.app)   # 新的应用上下文句柄（同一 app 对象）

    # -- ⑦ 恢复验证：修改 / archive / 告警状态 / 版本一致 --
    assert es.zh_file.read_bytes() == snapshot["zh_bytes"]
    assert _revision(client, es) == snapshot["revision"]
    assert _sidecar_bytes(es) == snapshot["sidecar"]
    assert (es.mod / "zh_cn" / MANIFEST).read_bytes() == snapshot["manifest"]
    assert _archive_rows(es, rebuilt.archive) == snapshot["archive"]
    assert snapshot["archive"][structural["key"]] == PH_TOKEN
    assert snapshot["archive"][suspected["key"]] == ""
    assert snapshot["archive"][keys[LINE17]] == "地球"          # 导入基线保持
    assert snapshot["archive"][keys[LINE21]] == "<start system>"

    payload_after = client.get(
        f"/api/agent/proofread/{es.project_id}/{es.file_id}").json()
    by_line = {item["line_number"]: item for item in payload_after["entries"]}
    assert by_line[LINE16]["translation"] == PH_TOKEN
    assert by_line[LINE22]["translation"] == ""
    assert by_line[LINE17]["translation"] == "地球"

    issues_after = _issues(client, es)
    assert issues_after["total"] == 1      # ignored 隐藏，deferred 仍可见
    assert issues_after["issues"][0]["issue_id"] == deferred.json()["issue_id"]
    assert issues_after["issues"][0]["status"] == "detected"
    assert issues_after["issues"][0]["assessment"]["decision"] == "deferred"
    ignored_after = _issues(client, es, status="ignored")
    assert ignored_after["total"] == 1
    assert ignored_after["issues"][0]["assessment"]["decision"] == "ignored"
    assert ignored_after["issues"][0]["issue_id"] == deviation_now["issue_id"]

    # 重启后重扫：指纹稳定 → 决定原样保留；reconcile 会按 status 重算派生字段
    # （disposition），sidecar 因此被合法重写一次，随后收敛为字节幂等。
    rescanned = _scan(client, es)
    assert rescanned["scanned_files"][0]["new_issues"] == 0
    assert rescanned["scanned_files"][0]["preserved_decisions"] == 2
    records_rescan = {r["issue_id"]: r
                      for r in json.loads(_sidecar_bytes(es).decode("utf-8"))}
    assert records_rescan[deviation_now["issue_id"]]["status"] == "ignored"
    assert records_rescan[deviation_now["issue_id"]]["assessment"]["decision"] == "ignored"
    deferred_id = deferred.json()["issue_id"]
    assert records_rescan[deferred_id]["status"] == "detected"
    assert records_rescan[deferred_id]["assessment"]["decision"] == "deferred"
    sidecar_after_rescan = _sidecar_bytes(es)
    third = _scan(client, es)
    assert third["sidecar_updated"] is False        # 派生字段已收敛 → 幂等
    assert third["scanned_files"][0]["new_issues"] == 0
    assert third["scanned_files"][0]["preserved_decisions"] == 2
    assert _sidecar_bytes(es) == sidecar_after_rescan

    # 版本一致：ruleset / 冻结源 manifest / 文档修订。
    assert issues_after["ruleset_version"] == "es-v2"
    context_after = _context(client, es, structural["key"])
    assert context_after["source_matches_manifest"] is True
    assert context_after["document_revision"] == snapshot["revision"]
    assert context_after["source_revision"] == en_hash

    # -- ⑧ 陈旧修订被拒绝：重启前抓的 base_revision 现在必须 409 --
    stale_save = _save(client, es,
                       [{"key": suspected["key"], "translation": "索尔"}],
                       base_revision=stale_revision)
    assert stale_save.status_code == 409, stale_save.text
    assert stale_save.json()["detail"]["code"] == "proofreading_revision_conflict"
    assert es.zh_file.read_bytes() == snapshot["zh_bytes"]
    assert _sidecar_bytes(es) == sidecar_after_rescan

    # -- ⑨ 重启后的栈上收尾：第二条真实修改（暂缓条目落定）--
    fresh_revision = _revision(client, es)
    final_save = _save(client, es,
                       [{"key": suspected["key"], "translation": "索尔"}],
                       base_revision=fresh_revision)
    assert final_save.status_code == 200, final_save.text
    zh_final = es.zh_file.read_bytes()
    assert final_save.json()["document_revision"] == hashlib.sha256(zh_final).hexdigest()
    mid_lines, final_lines = _line_split(snapshot["zh_bytes"]), _line_split(zh_final)
    changed = [i for i, (a, b) in enumerate(zip(mid_lines, final_lines)) if a != b]
    assert changed == [LINE22 - 1]
    assert final_lines[LINE22 - 1] == _LINE22_FINAL.encode("utf-8")
    assert final_save.json()["rescan"]["error_code_counts"] == {"es.term_deviation": 1}
    assert _archive_rows(es, rebuilt.archive)[suspected["key"]] == "索尔"

    # 活动告警清零（ignored 隐藏、suspected 解决），ignored 决定仍可回查。
    assert _issues(client, es)["total"] == 0
    assert _issues(client, es, status="ignored")["total"] == 1
    assert hashlib.sha256(es.en_file.read_bytes()).hexdigest() == en_hash


def _other_key(keys: dict) -> str:
    """第 17 行条目 key（真实修改对象之外，用来注入候选自身的结构错误）。"""
    return keys[17]


# ---------------------------------------------------------------------------
# ② 注入保存失败（IO 层）：状态可恢复、不产生半写。
# ---------------------------------------------------------------------------
def test_m4_injected_save_failure_recovers_without_half_writes(
        client, es_project, monkeypatch):
    es = es_project
    _scan(client, es)
    keys = _keys_by_line(es)
    structural_key = keys[LINE16]
    suspected_key = keys[LINE22]

    # 先修好结构错误（否则保存会在预检被拒，到不了 IO 层）。
    ok = _save(client, es, [{"key": structural_key, "translation": PH_TOKEN}],
               base_revision=_revision(client, es))
    assert ok.status_code == 200, ok.text
    base_bytes = es.zh_file.read_bytes()
    base_revision = _revision(client, es)
    base_sidecar = _sidecar_bytes(es)
    base_archive = _archive_rows(es, es.workspace.archive)
    zh_dir_names = {p.name for p in es.zh_file.parent.iterdir()}

    import scripts.core.services.endless_sky_durable_save as es_save_module

    # -- 注入 A：目标文件写入阶段 IO 失败（game_adapters/proofreading.py:123）--
    def _explode_file_write(path, text):
        raise OSError("injected I/O failure at the translation file write")

    with monkeypatch.context() as scope:
        scope.setattr(es_save_module, "atomic_write", _explode_file_write)
        failed = _save(client, es,
                       [{"key": suspected_key, "translation": "索尔"}],
                       base_revision=base_revision)
    assert failed.status_code == 409, failed.text
    assert failed.json()["detail"]["code"] == "es_save_recovery_required"
    assert failed.json()["detail"]["stage"] == "prepared"
    # 无半写：目标文件、版本、sidecar、archive 全部保持注入前状态。
    assert es.zh_file.read_bytes() == base_bytes
    assert _revision(client, es) == base_revision
    assert _sidecar_bytes(es) == base_sidecar
    assert _archive_rows(es, es.workspace.archive) == base_archive
    assert {p.name for p in es.zh_file.parent.iterdir()} == zh_dir_names  # 无残留临时文件

    # 状态可恢复：同一请求在 IO 恢复后成功。
    recovered = _save(client, es,
                      [{"key": suspected_key, "translation": "索尔"}],
                      base_revision=base_revision)
    assert recovered.status_code == 200, recovered.text
    recovered_bytes = es.zh_file.read_bytes()
    assert recovered_bytes != base_bytes
    assert recovered.json()["document_revision"] == hashlib.sha256(recovered_bytes).hexdigest()
    base_bytes, base_revision = recovered_bytes, recovered.json()["document_revision"]
    base_sidecar = _sidecar_bytes(es)
    base_archive = _archive_rows(es, es.workspace.archive)

    # -- 注入 B：archive 更新阶段失败（文件已写 → 必须回滚，
    #    game_adapters/proofreading.py:125-135 的 except 路径）--
    def _explode_archive(*args, **kwargs):
        raise RuntimeError("injected failure at the archive baseline update")

    # 合法候选：保留占位符 token（丢 token 会在预检被拒，到不了 IO 层）。
    valid_candidate = "初始星球 <start planet>"
    with monkeypatch.context() as scope:
        scope.setattr(es.workspace.archive, "update_translations", _explode_archive)
        failed_b = _save(client, es,
                         [{"key": structural_key, "translation": valid_candidate}],
                         base_revision=base_revision)
    assert failed_b.status_code == 409, failed_b.text
    assert failed_b.json()["detail"]["code"] == "es_save_recovery_required"
    assert failed_b.json()["detail"]["stage"] == "file_committed"
    assert es.zh_file.read_bytes() != base_bytes
    assert _revision(client, es) != base_revision
    assert _sidecar_bytes(es) == base_sidecar
    assert _archive_rows(es, es.workspace.archive) == base_archive

    # 状态可恢复：IO 恢复后同一修订成功，archive 与文件一起推进。
    recovered_b = _save(client, es,
                        [{"key": structural_key, "translation": valid_candidate}],
                        base_revision=base_revision)
    assert recovered_b.status_code == 200, recovered_b.text
    assert es.zh_file.read_bytes() != base_bytes
    assert _archive_rows(es, es.workspace.archive)[structural_key] == valid_candidate
    assert _revision(client, es) == recovered_b.json()["document_revision"]
    # 成功保存触发的局部复扫刷新告警 sidecar：term_deviation 的观察跟随新值；
    # 失败注入阶段（782 行）已证明 sidecar 未被失败本身触碰。
    records = json.loads(_sidecar_bytes(es).decode("utf-8"))
    term_records = [r for r in records if r["error_code"] == "es.term_deviation"]
    assert len(term_records) == 1
    assert term_records[0]["target_str"] == valid_candidate


def test_m4_empty_candidate_for_variable_source_saves_not_500(client, es_project):
    """F2 回归（Agent 保存路径）：源值本身是变量 token 的条目（第 16 行英文源
    ``<start planet>``）提交空候选——合法空词槽（评审 §6-M3），预检只给质量
    告警。修复前 game_adapters/proofreading.py 保存循环里的 adapter.validate
    把「变量多重集不一致 + 空候选」判成结构 error，被服务层折叠成无原因的
    500 es_save_failed；修复后空候选与预检语义一致，保存成功。"""
    es = es_project
    _scan(client, es)
    key16 = _keys_by_line(es)[LINE16]
    base_revision = _revision(client, es)

    saved = _save(client, es, [{"key": key16, "translation": ""}],
                  base_revision=base_revision)
    assert saved.status_code == 200, saved.text
    assert saved.json()["status"] == "success"
    assert saved.json()["saved_keys"] == [key16]

    # 空词槽落盘：第 16 行译文被清成空 token，既有第 22 行空词槽不动。
    zh_final = es.zh_file.read_bytes()
    lines = zh_final.decode("utf-8").split("\r\n")
    assert lines[LINE16 - 1] == '\t"<home planet>" ""'
    assert lines[LINE22 - 1] == '\t"<home system>" ""'
    assert saved.json()["document_revision"] == hashlib.sha256(zh_final).hexdigest()
    assert _archive_rows(es, es.workspace.archive)[key16] == ""

    # 复扫只剩质量级告警（两个空词槽的「疑似漏译」+ 术语误报跟随空值），
    # 没有任何结构错误——空候选的预检与保存语义一致（§4.4 step 3）。
    rescan = saved.json()["rescan"]
    counts = rescan["error_code_counts"]
    from scripts.core.game_adapters.endless_sky_rules import STRUCTURAL_CODES
    assert not (set(counts) & STRUCTURAL_CODES), counts
    assert counts["es.suspected_missing_translation"] == 2
    assert counts["es.term_deviation"] == 1  # 质量误报：术语只出现在占位符 token 内

    # 修订可继续推进：同一空词槽之后仍可补真实译文（既有闭环不受影响）。
    recovered = _save(client, es, [{"key": key16, "translation": PH_TOKEN}],
                      base_revision=saved.json()["document_revision"])
    assert recovered.status_code == 200, recovered.text
    assert PH_TOKEN.encode("utf-8") in es.zh_file.read_bytes()


# ---------------------------------------------------------------------------
# 模块尾注（重启语义局限，StageReport 同步说明）：
# TestClient 等价方案重建了 db_manager 引擎、archive sqlite 连接与全部路由层
# 服务单例并从磁盘重载持久化状态；未重建的只有 Python 模块缓存与 FastAPI app
# 对象本身。真实「进程重启 + 端口监听」验证需要服务器进程编排，超出
# TestClient 能力，不在本套件内虚报。
# ---------------------------------------------------------------------------
