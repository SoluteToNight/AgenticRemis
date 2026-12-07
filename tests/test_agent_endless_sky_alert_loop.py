"""M2 第③步：外部 Agent 最小操作契约（remis_migration_review.md §5）。

TestClient 全链路：扫描 → 列告警 → 取上下文 → 提交修订 → 记录决定。
覆盖任务要求的四个断言点：

- 非法候选在落盘前被拒（§4.4 预检=保存：同一组规则跑在内存合并文档上）；
- 决定接口不能豁免结构错误（§4.1/§5）；
- 重复扫描幂等（§4.3：同一观察不新增记录，sidecar 字节不变）；
- provider 未配置也能完成全链路（§5 末段：preflight 如实返回但不设假 provider，
  本地操作不依赖 provider）。

测试用合成的隔离 fixture（英文源树 + 半成品中文树 + 来源 manifest + archive
导入），不触碰 es_translation/（只读取 翻译依据/ 目录文件是否存在，作为资料入口）。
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

# 与 tests/core/services/test_endless_sky_scan_service.py 相同的合成文件对：
# name 双空格（whitespace anomaly）、blocked 空译文（suspected missing）、
# dialog 丢失 <commodity>（placeholder_missing，结构错误）、Second 任务孤立条目
# （insufficient_context）。
FILE_NAME = "human/hails.txt"
SOURCE_RELATIVE = f"data/{FILE_NAME}"
TREE_RELATIVE = FILE_NAME

SOURCE_TEXT = (
    'mission "Intro"\r\n'
    '\tname "Intro"\r\n'
    '\tblocked "You cannot take this job yet."\r\n'
    '\tdialog `You\'ve reached <destination> with <commodity> aboard.`\r\n'
    '\r\n'
    'mission "Second"\r\n'
    '\tname "Second"\r\n'
)
TARGET_TEXT_DIRTY = (
    'mission "Intro"\r\n'
    '\tname "入  门"\r\n'
    '\tblocked ""\r\n'
    '\tdialog `你带着<destination>抵达了。`\r\n'
    '\r\n'
    'mission "Second"\r\n'
    '\tname "第二段任务"\r\n'
)
DIALOG_FIX = '你带着<destination>，带着<commodity>抵达了。'
NAME_FIX = "入门"
GLOSSARY = {"commodity": "商品", "destination": "目的地"}
REFERENCE_ROOT = (
    Path(__file__).resolve().parents[2] / "es_translation" / "翻译依据"
)


@pytest.fixture
def client():
    from scripts.web_server import app

    return TestClient(app)


@pytest.fixture
def archive(tmp_path, monkeypatch):
    """Isolated translation archive database (pattern of the M1 loop test)."""
    import scripts.core.archive_manager as module

    monkeypatch.setattr(module, "MODS_CACHE_DB_PATH", str(tmp_path / "archive.sqlite"))
    manager = module.ArchiveManager()
    manager.initialize_database()
    yield manager
    manager.close()


@pytest.fixture
def isolated_db(tmp_path):
    """Point the project database at tmp_path (pattern of the M1 loop test)."""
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
    # 模拟「没有配置任何 provider」：所有凭据查询都返回空。
    monkeypatch.setattr(agent_router, "get_api_key", lambda *args, **kwargs: None)
    return SimpleNamespace(manager=manager, archive=archive, tmp_path=tmp_path)


@pytest.fixture
def es_alert_project(client, workspace):
    """隔离项目：英文源树 + 半成品中文树 + 来源 manifest + archive 导入。"""
    mod = workspace.tmp_path / "hails-mod"
    en_file = mod / "data" / "human" / "hails.txt"
    zh_file = mod / "zh_cn" / "human" / "hails.txt"
    en_file.parent.mkdir(parents=True)
    zh_file.parent.mkdir(parents=True)
    en_file.write_text(SOURCE_TEXT, encoding="utf-8", newline="")
    zh_file.write_text(TARGET_TEXT_DIRTY, encoding="utf-8", newline="")
    source_bytes = en_file.read_bytes()
    zh_bytes = zh_file.read_bytes()

    adapter = EndlessSkyAdapter()
    en_doc = adapter.parse(en_file, {"project_root": str(mod), "source_root": str(mod)})
    manifest_text = _manifest_text(
        mod / "zh_cn", en_doc, "endless_sky",
        {TREE_RELATIVE: zh_bytes.decode("utf-8")}, {"code": "zh-CN"},
    )
    (mod / "zh_cn" / MANIFEST).write_text(manifest_text, encoding="utf-8", newline="")

    plan = client.post("/api/agent/projects/plan", json={
        "name": "Hails M2",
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
        source_bytes=source_bytes, zh_bytes=zh_bytes,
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
        f"/api/agent/endless-sky/issues",
        params={"project_id": es.project_id, **params},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _issue(payload, error_code):
    matches = [item for item in payload["issues"] if item["error_code"] == error_code]
    assert len(matches) == 1, (error_code, len(matches))
    return matches[0]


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


def _save(client, es, entries, *, base_revision=None):
    if base_revision is None:
        revision = client.get(f"/api/proofread/{es.project_id}/{es.file_id}/revision")
        assert revision.status_code == 200, revision.text
        base_revision = revision.json()["document_revision"]
    return client.post("/api/agent/endless-sky/save", json={
        "project_id": es.project_id,
        "file_id": es.file_id,
        "approved": True,
        "base_revision": base_revision,
        "source_revision": hashlib.sha256(es.en_file.read_bytes()).hexdigest(),
        "config_revision": client.get(f"/api/proofread/{es.project_id}/{es.file_id}/revision").json()["config_revision"],
        "entries": entries,
    })


def _key_for(client, es, error_code):
    return _issue(_issues(client, es), error_code)["key"]


# ---------------------------------------------------------------------------
# ①②③④⑤ provider-free full chain + idempotent rescan + decisions.
# ---------------------------------------------------------------------------
def test_full_agent_chain_without_provider_and_idempotent_rescan(client, es_alert_project):
    es = es_alert_project

    # provider 未配置：preflight 如实返回（不设假 provider），本地链路照常工作。
    preflight = client.get("/api/agent/preflight")
    assert preflight.status_code == 200, preflight.text
    setup = preflight.json()["provider_setup"]
    assert setup["api_key_configured"] is False
    assert setup["setup_required"] is True
    assert setup["configured_cloud_providers"] == []

    # ① 扫描：完成范围、计数、失败文件。
    report = _scan(client, es)
    assert report["ruleset_version"] == "es-v2"
    assert [item["file_name"] for item in report["scanned_files"]] == [FILE_NAME]
    assert report["failed_files"] == []
    assert report["sidecar_updated"] is True
    assert report["total_active_issues"] == 4
    assert report["counts"]["es.placeholder_missing"] == 1

    # 重复扫描幂等：无新记录、sidecar 字节不变（§4.3）。
    sidecar = Path(report["sidecar_path"])
    sidecar_hash = hashlib.sha256(sidecar.read_bytes()).hexdigest()
    second = _scan(client, es)
    assert second["sidecar_updated"] is False
    assert second["scanned_files"][0]["new_issues"] == 0
    assert second["scanned_files"][0]["preserved_decisions"] == 4
    assert hashlib.sha256(sidecar.read_bytes()).hexdigest() == sidecar_hash

    # ② 列告警：全文 ID 不截断，blocking 与 ruleset_version 随载荷返回。
    payload = _issues(client, es)
    assert payload["total"] == 4
    assert payload["ruleset_version"] == "es-v2"
    for item in payload["issues"]:
        assert len(item["issue_id"]) == 64
        assert len(item["observation_fingerprint"]) == 64
        assert "blocking" in item and "ruleset_version" in item
    structural = _issue(payload, "es.placeholder_missing")
    assert structural["blocking"] is True
    assert structural["severity"] == "error"
    assert structural["classification"] == "validation_failure"
    assert structural["details_params"]["reviewQueue"] is False
    assert structural["details_params"]["repairQueue"] is False
    quality = _issue(payload, "es.suspected_missing_translation")
    assert quality["blocking"] is False
    assert quality["classification"] == "human_review"
    assert quality["review_queue"] is True

    # ③ 取上下文：当前条目、源/目标、同物理块上下文、术语、资料入口。
    context_response = client.post("/api/agent/endless-sky/context", json={
        "project_id": es.project_id,
        "file_id": es.file_id,
        "key": structural["key"],
        "glossary": GLOSSARY,
        "reference_root": str(REFERENCE_ROOT),
    })
    assert context_response.status_code == 200, context_response.text
    context = context_response.json()
    assert context["source"] == "You've reached <destination> with <commodity> aboard."
    assert context["target"] == "你带着<destination>抵达了。"
    assert context["raw_line"] == '\tdialog `你带着<destination>抵达了。`'
    # 同物理块上下文来自当前目标文档的兄弟 token（name、blocked 的现值）。
    assert {item["text"] for item in context["block_context"]} == {"入  门", ""}
    assert [term["term"] for term in context["related_terms"]] == ["commodity", "destination"]
    references = {item["name"]: item for item in context["reference_material"]}
    assert references["human_翻译依据.md"]["available"] is True
    assert references["general_翻译依据.md"]["available"] is True
    assert references["human_翻译依据.md"]["path"] == str(REFERENCE_ROOT / "human_翻译依据.md")
    assert context["document_revision"] == hashlib.sha256(es.zh_file.read_bytes()).hexdigest()
    assert context["source_revision"] == hashlib.sha256(es.source_bytes).hexdigest()
    assert context["source_matches_manifest"] is True

    # ⑤ 记录决定：结构错误不可豁免（§4.1/§5）。
    blocked = _decision(client, es, structural, decision="ignored",
                        reason="误报豁免尝试")
    assert blocked.status_code == 422, blocked.text
    assert blocked.json()["detail"]["code"] == "es_decision_not_allowed"

    # ④ 提交修订：修复结构错误与空白异常（§4.4 保存成功 → 局部复扫）。
    zh_before = es.zh_file.read_bytes()
    name_key = _key_for(client, es, "es.whitespace_anomaly")
    saved = _save(client, es, [
        {"key": structural["key"], "translation": DIALOG_FIX},
        {"key": name_key, "translation": NAME_FIX},
    ], base_revision=context["document_revision"])
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["status"] == "success"
    assert sorted(body["saved_keys"]) == sorted([structural["key"], name_key])
    assert body["document_revision"] == hashlib.sha256(es.zh_file.read_bytes()).hexdigest()
    assert es.zh_file.read_bytes() != zh_before
    rescan = body["rescan"]
    assert rescan["file_name"] == FILE_NAME
    assert rescan["active_issues"] == 2  # suspected_missing + insufficient_context
    assert rescan["resolved_issues"] >= 2  # placeholder_missing + whitespace_anomaly
    assert "es.placeholder_missing" not in rescan["error_code_counts"]

    # 保存后告警集合更新：结构错误退出，质量告警仍在审校队列。
    after = _issues(client, es)
    assert after["total"] == 2
    assert _issue(after, "es.suspected_missing_translation")["status"] == "detected"

    # ⑤ 质量误报：忽略（带理由与观察指纹）→ 状态 ignored，决定保留。
    suspected = _issue(after, "es.suspected_missing_translation")
    ignored = _decision(client, es, suspected, decision="ignored",
                        reason="合法空词槽，人工确认保留")
    assert ignored.status_code == 200, ignored.text
    assert ignored.json()["status"] == "ignored"
    assert ignored.json()["assessment"]["reason"] == "合法空词槽，人工确认保留"
    assert ignored.json()["observation_fingerprint"] == suspected["observation_fingerprint"]

    # 暂缓：状态保持 detected，理由进结构化 assessment（§4.3）。
    info = _issue(_issues(client, es), "es.insufficient_context")
    deferred = _decision(client, es, info, decision="deferred", reason="等待词库补充")
    assert deferred.status_code == 200, deferred.text
    assert deferred.json()["status"] == "detected"
    assert deferred.json()["assessment"]["decision"] == "deferred"

    # 接受当前译文：accepted_reasonable（覆盖此前的忽略，最新决定生效）。
    suspected_after = _issue(_issues(client, es, status="ignored"),
                             "es.suspected_missing_translation")
    accepted = _decision(client, es, suspected_after,
                         decision="accepted", reason="当前译文符合语境")
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "accepted_reasonable"

    # 决定后的默认视图与显式状态过滤：ignored 被隐藏，accepted/deferred 仍可见。
    active = _issues(client, es)
    assert {item["status"] for item in active["issues"]} == {"accepted_reasonable", "detected"}
    accepted_view = _issues(client, es, status="accepted_reasonable")
    assert accepted_view["total"] == 1
    assert accepted_view["issues"][0]["assessment"]["decision"] == "accepted"

    # 过期指纹与未知 issue_id。
    stale = _decision(client, es, info, decision="ignored", reason="迟到决定",
                      fingerprint="0" * 64)
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "es_decision_stale"
    missing = _decision(client, es, {"issue_id": "f" * 64}, decision="ignored", reason="x", fingerprint="0" * 64)
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "es_issue_not_found"


# ---------------------------------------------------------------------------
# 非法候选在落盘前被拒（§4.4）。
# ---------------------------------------------------------------------------
def test_invalid_candidates_rejected_before_disk_write(client, es_alert_project):
    es = es_alert_project
    report = _scan(client, es)
    sidecar_hash = hashlib.sha256(Path(report["sidecar_path"]).read_bytes()).hexdigest()
    zh_before = es.zh_file.read_bytes()
    dialog_key = _key_for(client, es, "es.placeholder_missing")
    name_key = _key_for(client, es, "es.whitespace_anomaly")

    def revision():
        return client.get(f"/api/proofread/{es.project_id}/{es.file_id}/revision").json()[
            "document_revision"]

    # 文件里还有未修复的结构错误：只提交别的条目也被拒（合并文档仍含结构错误）。
    rejected = _save(client, es, [{"key": name_key, "translation": NAME_FIX}])
    assert rejected.status_code == 422, rejected.text
    detail = rejected.json()["detail"]
    assert detail["code"] == "es_structural_rejected"
    codes = {(item["key"], item["error_code"]) for item in detail["findings"]}
    assert (dialog_key, "es.placeholder_missing") in codes
    assert es.zh_file.read_bytes() == zh_before
    assert revision() == hashlib.sha256(zh_before).hexdigest()

    # 候选自身引入结构错误：丢占位符 → es.placeholder_missing。
    dropped = _save(client, es, [
        {"key": dialog_key, "translation": "丢了目的地占位符。"},
        {"key": name_key, "translation": NAME_FIX},
    ])
    assert dropped.status_code == 422, dropped.text
    assert any(item["error_code"] == "es.placeholder_missing"
               and item["key"] == dialog_key
               for item in dropped.json()["detail"]["findings"])
    assert es.zh_file.read_bytes() == zh_before

    # 候选引入多余占位符 → es.placeholder_added。
    added = _save(client, es, [
        {"key": dialog_key, "translation": "多出<extra>占位符"},
        {"key": name_key, "translation": NAME_FIX},
    ])
    assert added.status_code == 422, added.text
    assert any(item["error_code"] == "es.placeholder_added"
               for item in added.json()["detail"]["findings"])
    assert es.zh_file.read_bytes() == zh_before

    # 重复 key：请求形状错误。
    duplicate = _save(client, es, [
        {"key": name_key, "translation": NAME_FIX},
        {"key": name_key, "translation": NAME_FIX},
    ])
    assert duplicate.status_code == 422
    assert duplicate.json()["detail"]["code"] == "es_duplicate_candidate_keys"

    # 未绑定 key：结构错误 es.binding_missing。
    unbound = _save(client, es, [{"key": "human/hails.txt::/9/9::name:1",
                                  "translation": "幽灵条目"}])
    assert unbound.status_code == 422, unbound.text
    findings = unbound.json()["detail"]["findings"]
    assert any(item["error_code"] == "es.binding_missing" for item in findings)
    assert es.zh_file.read_bytes() == zh_before

    # 过期目标修订 → 409（与 /api/agent/proofread/save 同一冲突语义）。
    stale = _save(client, es, [{"key": dialog_key, "translation": DIALOG_FIX}],
                  base_revision="e" * 64)
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "proofreading_revision_conflict"
    assert es.zh_file.read_bytes() == zh_before

    # 冻结英文源变化 → 409，恢复后字节仍未被触碰。
    es.en_file.write_bytes(es.source_bytes + 'planet "Drift"\r\n'.encode("utf-8"))
    frozen = _save(client, es, [{"key": dialog_key, "translation": DIALOG_FIX}])
    assert frozen.status_code == 409
    assert frozen.json()["detail"]["code"] == "proofreading_revision_conflict"
    assert es.zh_file.read_bytes() == zh_before
    es.en_file.write_bytes(es.source_bytes)

    # sidecar 未被这些失败触碰。
    assert hashlib.sha256(Path(report["sidecar_path"]).read_bytes()).hexdigest() == sidecar_hash


# ---------------------------------------------------------------------------
# structure_patches：ES 资源结构受保护，保存入口显式拒绝（修复批次回归）。
# ---------------------------------------------------------------------------
def test_save_rejects_structure_patches_as_request_shape_error(client, es_alert_project):
    """非空 structure_patches 到达服务入口即被拒（422），绝不静默丢弃。"""
    es = es_alert_project
    report = _scan(client, es)
    sidecar = Path(report["sidecar_path"])
    sidecar_hash = hashlib.sha256(sidecar.read_bytes()).hexdigest()
    zh_before = es.zh_file.read_bytes()

    response = client.post("/api/agent/endless-sky/save", json={
        "project_id": es.project_id,
        "file_id": es.file_id,
        "approved": True,
        "base_revision": "0" * 64,  # 入口拒绝先于修订校验，占位即可
        "entries": [],
        "structure_patches": [
            {"entry_id": "entry-1", "line_start": 1, "line_end": 2, "content": "patch"},
        ],
    })
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "structure_patches_rejected"
    # message 说明 ES 资源结构受保护只能改译文值。
    assert "structure" in detail["message"].lower()
    assert "translation values" in detail["message"].lower()

    # 拒绝发生在任何落盘之前：目标文件与 sidecar 均未被触碰。
    assert es.zh_file.read_bytes() == zh_before
    assert hashlib.sha256(sidecar.read_bytes()).hexdigest() == sidecar_hash


# ---------------------------------------------------------------------------
# 扫描失败：完成范围如实报告失败文件，且不清空旧告警（§4.3）。
# ---------------------------------------------------------------------------
def test_scan_reports_failed_files_without_losing_records(client, es_alert_project):
    es = es_alert_project
    first = _scan(client, es)
    assert first["total_active_issues"] == 4
    sidecar = Path(first["sidecar_path"])
    records_before = json.loads(sidecar.read_text(encoding="utf-8"))

    # 解析不了的范围项：失败文件如实返回，sidecar 不变。
    missing = _scan(client, es, file_scope=["human/missing.txt"])
    assert [item["file_name"] for item in missing["failed_files"]] == ["human/missing.txt"]
    assert missing["failed_files"][0]["status"] == "failed"
    assert missing["scanned_files"] == []
    assert missing["sidecar_updated"] is False
    assert json.loads(sidecar.read_text(encoding="utf-8")) == records_before

    # 目标文件不可读：失败、旧记录保留。
    es.zh_file.write_bytes(b'mission "Intro"\r\n\tname "\xff\xfe"\r\n')
    broken = _scan(client, es)
    assert len(broken["failed_files"]) == 1
    assert broken["failed_files"][0]["file_name"] == FILE_NAME
    assert broken["scanned_files"] == []
    assert json.loads(sidecar.read_text(encoding="utf-8")) == records_before
    assert _issues(client, es)["total"] == 4

    # 恢复文件后扫描成功。
    es.zh_file.write_bytes(es.zh_bytes)
    restored = _scan(client, es)
    assert [item["file_name"] for item in restored["scanned_files"]] == [FILE_NAME]
    assert restored["failed_files"] == []


# ---------------------------------------------------------------------------
# ② 列告警投影：过滤与分页。
# ---------------------------------------------------------------------------
def test_issue_projection_filters_and_pagination(client, es_alert_project):
    es = es_alert_project
    _scan(client, es)

    assert _issues(client, es, limit=2, offset=0)["total"] == 4
    page = _issues(client, es, limit=2, offset=1)
    assert len(page["issues"]) == 2
    assert page["offset"] == 1
    tail = _issues(client, es, limit=10, offset=4)
    assert tail["issues"] == []
    assert tail["total"] == 4

    assert _issues(client, es, severity="error")["total"] == 1
    assert _issues(client, es, severity="warning")["total"] == 2
    assert _issues(client, es, severity="info")["total"] == 1
    assert _issues(client, es, classification="validation_failure")["total"] == 1
    assert _issues(client, es, classification="human_review")["total"] == 2
    assert _issues(client, es, classification="informational")["total"] == 1
    assert _issues(client, es, blocking=True)["total"] == 1
    assert _issues(client, es, blocking=False)["total"] == 3
    assert _issues(client, es, review_queue=True)["total"] == 2
    assert _issues(client, es, error_code="es.whitespace_anomaly")["total"] == 1
    assert _issues(client, es, status="detected")["total"] == 4
    assert _issues(client, es, status="ignored")["total"] == 0
    assert _issues(client, es, file_id=es.file_id)["total"] == 4
    assert _issues(client, es, file_name="human/hails.txt")["total"] == 4
    assert _issues(client, es, file_name="human/nope.txt")["total"] == 0

    # 结构错误在分类投影中保持真实等级，不降级为人工复核项（§4.2）。
    structural = _issues(client, es, classification="validation_failure")["issues"][0]
    assert structural["blocking"] is True
    assert structural["review_queue"] is False
    assert structural["details_params"]["classification"] == "validation_failure"

    # 记录一个「忽略」决定：默认活动视图隐藏它，显式 status 过滤可见（§4.3）。
    anomaly = _issue(_issues(client, es), "es.whitespace_anomaly")
    ignored = _decision(client, es, anomaly, decision="ignored", reason="短语需要尾随空格")
    assert ignored.status_code == 200, ignored.text
    assert _issues(client, es)["total"] == 3
    ignored_view = _issues(client, es, status="ignored")
    assert ignored_view["total"] == 1
    assert ignored_view["issues"][0]["issue_id"] == anomaly["issue_id"]
    assert ignored_view["issues"][0]["assessment"]["decision"] == "ignored"
    assert _issues(client, es, status="detected")["total"] == 3
    assert _issues(client, es, blocking=False)["total"] == 2


# ---------------------------------------------------------------------------
# ③ 上下文视图边界：未知 key 与未绑定源。
# ---------------------------------------------------------------------------
def test_context_view_rejects_unknown_key(client, es_alert_project):
    es = es_alert_project
    _scan(client, es)
    response = client.post("/api/agent/endless-sky/context", json={
        "project_id": es.project_id, "file_id": es.file_id,
        "key": "human/hails.txt::/9/9::name:1",
    })
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "es_entry_not_found"

    unregistered = client.post("/api/agent/endless-sky/context", json={
        "project_id": es.project_id, "file_id": "file-does-not-exist",
        "key": "human/hails.txt::/0/0::name:1",
    })
    assert unregistered.status_code == 404
    assert unregistered.json()["detail"]["code"] == "es_file_not_found"
