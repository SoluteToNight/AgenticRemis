"""M5 第③步：对齐能力暴露为 Agent API（POST /api/agent/endless-sky/align）。

TestClient 全链路（provider 无关、零模型）：

- 真实文件变异 fixture（与 tests/core/services/test_endless_sky_align_service.py
  同款 M5-A 材料：真实 es_translation 逐字节片段 + 四处上游变异），经
  plan → create → config → upload-translations 注册为真实项目后走 HTTP 对齐；
- 返回契约：文件/条目分类计数 + moved/changed/失配清单摘要 + 新版本源哈希；
- 报告 JSON 完整落盘（默认项目数据目录下；失配条目含旧译文全文）；
- 边界：根必须存在且形似 ES 数据树（复用 discover 的根结构探测，防误指）；
  不存在的根 404、非 ES 目录 422，且零写入；
- 对齐后自动复扫受影响文件（挂回现有 sidecar 链路）：issues 里出现
  es.source_changed / es.suspected_missing_translation；
- 重复对齐幂等：零写入、报告字节稳定、失配记录以 mismatch_history 留存。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.workflow_bridge import MANIFEST, _manifest_text
from scripts.core.services.endless_sky_align_service import ALIGN_REPORT_FILENAME
from scripts.core.services.endless_sky_import_service import (
    GAME_ID,
    sha256_file,
)

ES_TRANSLATION_ROOT = Path(__file__).resolve().parents[2] / "es_translation"
REAL_DATA = ES_TRANSLATION_ROOT / "data"
REAL_ZH = ES_TRANSLATION_ROOT / "zh_cn"
ADAPTER = EndlessSkyAdapter()

JOBS_RELATIVE = "human/near earth jobs.txt"
UNCHANGED_RELATIVE = "substitutions.txt"
REMOVED_RELATIVE = "wanderer/wanderers.txt"
ADDED_RELATIVE = "human/hails.txt"
HAILS_PREFIX_LINES = 22  # real file lines 1-22: GPL header + first phrase block

# ---------------------------------------------------------------------------
# 真实材料逐字常量（与 align service 测试同一批 provenance 断言来源）。
# ---------------------------------------------------------------------------
EARTH_DAY_ROOT = 'mission "To Earth Day celebration [0]"'          # near earth jobs.txt:35
EARTH_DAY_NAME = "\tname `Earth Day celebration`"                  # near earth jobs.txt:36
EARTH_DAY_DESC = (
    "\tdescription `Bring <fare> to <destination> by <date> for the Earth Day "
    "celebration on April 22nd. Payment is <payment>.`"            # near earth jobs.txt:39
)
FROM_EARTH_DAY_ROOT = 'mission "From Earth Day celebration [0]"'   # near earth jobs.txt:141
RETURN_NAME = "\tname `Return from Earth Day`"                     # near earth jobs.txt:142
RETURN_DESC = (
    "\tdescription `Bring <fare> home to <destination> after the Earth Day "
    "celebration. Payment is <payment>.`"                          # near earth jobs.txt:145
)
TYCHO_ROOT = 'mission "Tycho Crater Shipyards Shipment [0]"'       # near earth jobs.txt:287
TYCHO_NAME = '\tname "Shipment to <planet>"'                       # near earth jobs.txt:288
BLOCKED_ORIGIN = (
    "\tblocked `You have reached <origin>, but you need <capacity> in order to "
    "take on Katya's mission for the Free Worlds. Return here when you have the "
    "required space free.`"                                        # free worlds 0 prologue.txt:1433
)
BLOCKED_BUNKS = (
    "\tblocked `You need bunks for both Katya and Eyes in order to continue "
    "this mission.`"                                               # free worlds 0 prologue.txt:1783
)
CLEARANCE_BLOODSEA = (
    "\tclearance `You talk to the closest thing that Bloodsea has to a "
    "spaceport traffic controller, and they agree to let you land.`"
)                                                                  # human missions.txt:5646

TYCHO_NAME_CHANGED = '\tname "Shipment to Tycho Crater Shipyards"'  # 唯一合成行：文本变更变异

# 合成 zh 值（译者自拟；变量与源文镜像）。
ZH_EARTH_DAY_NAME = "地球日庆典"
ZH_EARTH_DAY_BLOCKED = "你需要为Katya和Eyes准备足够的铺位才能继续这个任务。"
ZH_TYCHO_NAME = "发往<planet>的货物"
ZH_TYCHO_BLOCKED = "你已抵达<origin>，但你需要<capacity>的自由空间才能接下Katya在自由世界的任务。"
ZH_RETURN_NAME = "从地球日返程"
ZH_RETURN_DESC = "地球日庆典结束后把<fare>带回<destination>。报酬为<payment>。"


def _old_jobs_text() -> str:
    """登记快照版本（行映射与 M5-A fixture 一致）。"""
    return "\r\n".join([
        EARTH_DAY_ROOT,
        EARTH_DAY_NAME,
        EARTH_DAY_DESC,
        BLOCKED_BUNKS,
        "",
        TYCHO_ROOT,
        TYCHO_NAME,
        BLOCKED_ORIGIN,
        "",
        FROM_EARTH_DAY_ROOT,
        RETURN_NAME,
        RETURN_DESC,
    ]) + "\r\n"


def _new_jobs_text() -> str:
    """变异后的上游版本：重排 + 文本变更 + 新增 + （整文件删除另测）。"""
    return "\r\n".join([
        EARTH_DAY_ROOT,
        BLOCKED_BUNKS,
        EARTH_DAY_NAME,
        EARTH_DAY_DESC,
        "",
        TYCHO_ROOT,
        TYCHO_NAME_CHANGED,
        CLEARANCE_BLOODSEA,
        "",
        FROM_EARTH_DAY_ROOT,
        RETURN_NAME,
        RETURN_DESC,
    ]) + "\r\n"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    return path


def _real_hails_prefix() -> str:
    with (REAL_DATA / ADDED_RELATIVE).open("r", encoding="utf-8", newline="") as handle:
        return "".join(handle.readlines()[:HAILS_PREFIX_LINES])


def _jobs_translations_by_value() -> dict[str, str]:
    return {
        "Earth Day celebration": ZH_EARTH_DAY_NAME,
        EARTH_DAY_DESC[len("\tdescription `"):-len("`")]: "在4月22日前把<fare>带到<destination>参加地球日庆典。报酬为<payment>。",
        BLOCKED_BUNKS[len("\tblocked `"):-len("`")]: ZH_EARTH_DAY_BLOCKED,
        "Shipment to <planet>": ZH_TYCHO_NAME,
        BLOCKED_ORIGIN[len("\tblocked `"):-len("`")]: ZH_TYCHO_BLOCKED,
        "Return from Earth Day": ZH_RETURN_NAME,
        RETURN_DESC[len("\tdescription `"):-len("`")]: ZH_RETURN_DESC,
    }


def _key_of_value(document, value: str) -> str:
    matches = [entry.key for entry in document.entries if entry.value == value]
    assert len(matches) == 1, (value, matches)
    return matches[0]


def _make_trees(tmp_path: Path) -> dict:
    """登记快照（含忠实 zh 镜像 + 来源 manifest）+ 变异上游树（M5-A 同款）。"""
    old_root = tmp_path / "registered"
    new_root = tmp_path / "upstream"
    zh_root = old_root / "zh_cn"
    # 整文件未变：真实 substitutions.txt 源/译字节复制（两棵树）。
    (old_root / "data").mkdir(parents=True)
    zh_root.mkdir(parents=True)
    (new_root / "data").mkdir(parents=True)
    shutil.copyfile(REAL_DATA / UNCHANGED_RELATIVE, old_root / "data" / UNCHANGED_RELATIVE)
    shutil.copyfile(REAL_DATA / UNCHANGED_RELATIVE, new_root / "data" / UNCHANGED_RELATIVE)
    shutil.copyfile(REAL_ZH / UNCHANGED_RELATIVE, zh_root / UNCHANGED_RELATIVE)
    # 整文件删除：真实 wanderer/wanderers.txt 只存在于登记快照（含真实 zh）。
    (old_root / "data" / "wanderer").mkdir()
    (zh_root / "wanderer").mkdir()
    shutil.copyfile(REAL_DATA / REMOVED_RELATIVE, old_root / "data" / REMOVED_RELATIVE)
    shutil.copyfile(REAL_ZH / REMOVED_RELATIVE, zh_root / REMOVED_RELATIVE)
    # 整文件新增：真实 hails.txt 的逐字节前缀只存在于新树（zh 侧还没有它）。
    _write(new_root / "data" / ADDED_RELATIVE, _real_hails_prefix())
    # 变更文件：M5-A 同款四处变异；zh 树由 render 从旧快照生成（M3 导入形态）。
    _write(old_root / "data" / JOBS_RELATIVE, _old_jobs_text())
    _write(new_root / "data" / JOBS_RELATIVE, _new_jobs_text())
    old_doc = ADAPTER.parse(old_root / "data" / JOBS_RELATIVE,
                            {"relative_path": JOBS_RELATIVE})
    zh_values = {_key_of_value(old_doc, value): translation
                 for value, translation in _jobs_translations_by_value().items()}
    rendered = ADAPTER.render(old_doc, zh_values, {"code": "zh-CN"})
    _write(zh_root / JOBS_RELATIVE, rendered[JOBS_RELATIVE])

    # 来源 manifest：与 M3 导入管线同一机制逐文件生成。
    manifest_files: dict[str, dict] = {}
    for relative in (UNCHANGED_RELATIVE, JOBS_RELATIVE, REMOVED_RELATIVE):
        zh_path = zh_root / relative
        source_doc = ADAPTER.parse(old_root / "data" / relative,
                                   {"relative_path": relative, "project_root": str(old_root)})
        with zh_path.open("r", encoding="utf-8", newline="") as handle:
            zh_text = handle.read()
        single = json.loads(_manifest_text(
            zh_root, source_doc, GAME_ID, {relative: zh_text}, {"code": "zh-CN"}))
        manifest_files.update(single["files"])
    manifest = {"schema_version": 1, "game_id": GAME_ID, "source_mod_id": None,
                "files": manifest_files}
    _write(zh_root / MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

    return {"old_root": old_root, "new_root": new_root, "zh_root": zh_root}


# ---------------------------------------------------------------------------
# HTTP 栈隔离（模式与 tests/test_agent_endless_sky_alert_loop.py 相同）。
# ---------------------------------------------------------------------------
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
    """把 HTTP 路由接到 tmp 数据库上的真实 project/proofreading 栈。"""
    from scripts.core.agent_service import AgentRegistry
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
    # 模拟「没有配置任何 provider」：所有凭据查询都返回空（对齐零模型）。
    monkeypatch.setattr(agent_router, "get_api_key", lambda *args, **kwargs: None)
    return SimpleNamespace(manager=manager, archive=archive, tmp_path=tmp_path)


@pytest.fixture
def es_align_project(client, workspace):
    """真实文件变异 fixture：注册快照 + zh 镜像 + manifest，经 HTTP 注册项目。"""
    trees = _make_trees(workspace.tmp_path)
    old_root, new_root, zh_root = trees["old_root"], trees["new_root"], trees["zh_root"]

    plan = client.post("/api/agent/projects/plan", json={
        "name": "Near Earth M5 Align",
        "folder_path": str(old_root),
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
        json={"translation_dirs": [str(zh_root)]},
    )
    assert config.status_code == 200, config.text
    upload = client.post(f"/api/project/{project_id}/upload-translations")
    assert upload.status_code == 200, upload.text
    assert upload.json()["status"] == "success", upload.json()

    files = client.get(f"/api/project/{project_id}/files").json()
    translation_files = [item for item in files if item["file_type"] == "translation"]
    assert {Path(item["file_path"]).resolve() for item in translation_files} == {
        (zh_root / UNCHANGED_RELATIVE).resolve(),
        (zh_root / JOBS_RELATIVE).resolve(),
        (zh_root / REMOVED_RELATIVE).resolve(),
    }

    return SimpleNamespace(
        project_id=project_id,
        old_root=old_root, new_root=new_root, zh_root=zh_root,
        wanderers_values=[entry.value for entry in ADAPTER.parse(
            zh_root / REMOVED_RELATIVE, {"relative_path": REMOVED_RELATIVE}).entries],
        workspace=workspace,
    )


def _align(client, es, **overrides):
    body = {"project_id": es.project_id, "source_root": str(es.new_root)}
    body.update(overrides)
    return client.post("/api/agent/endless-sky/align", json=body)


def _issues(client, es, **params):
    response = client.get(
        "/api/agent/endless-sky/issues",
        params={"project_id": es.project_id, **params},
    )
    assert response.status_code == 200, response.text
    return response.json()


# ---------------------------------------------------------------------------
# 主流程：align → 报告断言 → issues 里出现 source_changed / 疑似漏译。
# ---------------------------------------------------------------------------
def test_align_api_full_flow_on_real_mutation_fixture(client, es_align_project):
    es = es_align_project
    zh_jobs_before = (es.zh_root / JOBS_RELATIVE).read_bytes()

    response = _align(client, es)
    assert response.status_code == 200, response.text
    body = response.json()

    # 默认报告路径：项目数据目录（登记源树根）下，与 sidecar/source state 同址。
    report_path = Path(body["report_path"])
    assert report_path == es.old_root / ALIGN_REPORT_FILENAME
    assert report_path.is_file()

    # 文件级分类计数：1 changed / 1 added / 1 removed / 1 unchanged，零失败。
    file_counts = body["file_counts"]
    assert file_counts["changed"] == 1
    assert file_counts["added"] == 1
    assert file_counts["removed"] == 1
    assert file_counts["unchanged"] == 1
    assert file_counts["failed"] == 0
    assert file_counts["conflict"] == 0

    # 条目级分类计数（全局）：carried 2 / changed 1 / moved 3 /
    # mismatch 1+jobs + wanderers 整文件删除的真实条目 / empty_new 1+5。
    entry_counts = body["entry_counts"]
    assert entry_counts["carried"] == 2
    assert entry_counts["changed"] == 1
    assert entry_counts["moved"] == 3
    assert entry_counts["mismatch"] == 1 + len(es.wanderers_values)
    assert entry_counts["empty_new"] == 6
    assert entry_counts["zh_missing"] == 0

    # 变更文件（jobs）的清单摘要。
    jobs = next(item for item in body["files"] if item["file_name"] == JOBS_RELATIVE)
    assert jobs["status"] == "aligned"
    assert jobs["counts"] == {"carried": 2, "changed": 1, "moved": 3,
                              "mismatch": 1, "empty_new": 1, "zh_missing": 0}
    # ② changed：旧/新原文 + 沿用译文。
    assert len(jobs["changed_entries"]) == 1
    changed = jobs["changed_entries"][0]
    assert changed["old_source"] == "Shipment to <planet>"
    assert changed["new_source"] == "Shipment to Tycho Crater Shipyards"
    assert changed["translation"] == ZH_TYCHO_NAME
    # ③ moved：重排条目按（角色, 原文）找回并迁移到新 key。
    moved = {item["field_role"]: item for item in jobs["moved_entries"]}
    assert set(moved) == {"name", "description", "blocked_message"}
    assert moved["name"]["translation"] == ZH_EARTH_DAY_NAME
    assert moved["blocked_message"]["translation"] == ZH_EARTH_DAY_BLOCKED
    assert moved["name"]["from_key"] != moved["name"]["to_key"]
    # ④ 失配：旧译文全文进响应清单。
    assert len(jobs["mismatch_entries"]) == 1
    assert jobs["mismatch_entries"][0]["translation"] == ZH_TYCHO_BLOCKED
    assert jobs["mismatch_entries"][0]["source_text"].startswith(
        "You have reached <origin>")

    # 新版本源哈希：changed/added 指向新文件哈希，removed 不在新快照里。
    assert body["snapshot_sha256"][JOBS_RELATIVE] == \
        sha256_file(es.new_root / "data" / JOBS_RELATIVE)
    assert body["snapshot_sha256"][ADDED_RELATIVE] == \
        sha256_file(es.new_root / "data" / ADDED_RELATIVE)
    assert REMOVED_RELATIVE not in body["snapshot_sha256"]

    # 写入摘要：zh 重写 jobs + 新建 hails；快照更新 jobs+hails；删除 wanderers。
    assert body["writes"]["zh_files_written"] == sorted([JOBS_RELATIVE, ADDED_RELATIVE])
    assert body["writes"]["snapshot_files_updated"] == sorted(
        [JOBS_RELATIVE, ADDED_RELATIVE])
    assert body["writes"]["snapshot_files_removed"] == [REMOVED_RELATIVE]

    # zh 树：结构镜像新源；失配旧译文不再留任何副本（唯一副本在报告 JSON）。
    new_doc = ADAPTER.parse(es.new_root / "data" / JOBS_RELATIVE,
                            {"relative_path": JOBS_RELATIVE})
    zh_doc = ADAPTER.parse(es.zh_root / JOBS_RELATIVE,
                           {"relative_path": JOBS_RELATIVE})
    assert {entry.key for entry in zh_doc.entries} == {entry.key for entry in new_doc.entries}
    zh_text = (es.zh_root / JOBS_RELATIVE).read_text(encoding="utf-8")
    assert ZH_TYCHO_BLOCKED not in zh_text
    assert ZH_RETURN_NAME in zh_text  # ① 沿用条目逐字节保留
    key_tycho_name = _key_of_value(new_doc, "Shipment to Tycho Crater Shipyards")
    key_clearance = _key_of_value(
        new_doc, CLEARANCE_BLOODSEA[len("\tclearance `"):-len("`")])

    # 报告 JSON 完整落盘：失配条目（jobs + wanderers 整文件删除）含旧译文全文，
    # 与真实 zh 条目逐值一致（空词槽如实保留空值）。
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    flat = {item["key"]: item for item in payload["mismatch_records"]}
    assert flat[jobs["mismatch_entries"][0]["key"]]["translation"] == ZH_TYCHO_BLOCKED
    removed_records = [item for item in payload["mismatch_records"]
                       if item["file_name"] == REMOVED_RELATIVE]
    assert len(removed_records) == len(es.wanderers_values)
    assert sorted(item["translation"] for item in removed_records) == \
        sorted(es.wanderers_values)

    # 对齐后自动复扫（挂回现有 sidecar 链路）：jobs/hails 重扫成功，
    # wanderers 的 zh 对应文件如实失败（快照与 manifest 记录已被对齐移除）。
    rescan = body["rescan"]
    assert {item["file_name"] for item in rescan["scanned_files"]} == \
        {JOBS_RELATIVE, ADDED_RELATIVE}
    failed = {item["file_name"]: item for item in rescan["failed_files"]}
    assert set(failed) == {REMOVED_RELATIVE}
    assert "no source file bound" in failed[REMOVED_RELATIVE]["reason"]
    # jobs 重扫：moved 的 description 丢 <date>（结构）、tycho name 占位符漂移
    # （结构）、source_changed（信息）、clearance 疑似漏译（审阅队列）；
    # hails 的 5 个空词槽源文本身为空（phrase word 槽），不触发漏译规则。
    assert rescan["counts"] == {"es.placeholder_missing": 1, "es.placeholder_added": 1,
                                "es.source_changed": 1,
                                "es.suspected_missing_translation": 1}
    assert rescan["sidecar_updated"] is True

    # issues 里出现 source_changed / 疑似漏译（审阅队列挂回现有链路）。
    issues = _issues(client, es)
    assert issues["total"] == 4
    source_changed = [item for item in issues["issues"]
                      if item["error_code"] == "es.source_changed"]
    assert len(source_changed) == 1
    assert source_changed[0]["key"] == key_tycho_name
    assert source_changed[0]["details_params"]["previousSource"] == "Shipment to <planet>"
    missing = [item for item in issues["issues"]
               if item["error_code"] == "es.suspected_missing_translation"]
    assert {item["key"] for item in missing} == {key_clearance}
    assert missing[0]["review_queue"] is True
    placeholders = [item for item in issues["issues"]
                    if item["error_code"] == "es.placeholder_added"]
    assert {item["key"] for item in placeholders} == {key_tycho_name}
    # moved 条目的结构失配照常进阻断集（重排不掩盖译文与新原文的真实偏差）。
    earth_desc_value = EARTH_DAY_DESC[len("\tdescription `"):-len("`")]
    key_earth_desc = _key_of_value(new_doc, earth_desc_value)
    structural = [item for item in issues["issues"]
                  if item["error_code"] == "es.placeholder_missing"]
    assert len(structural) == 1
    assert structural[0]["key"] == key_earth_desc
    assert structural[0]["blocking"] is True


# ---------------------------------------------------------------------------
# 幂等：重复对齐零写入，报告字节稳定，失配记录以历史留存。
# ---------------------------------------------------------------------------
def test_second_align_is_a_reported_noop_and_keeps_mismatch_history(client, es_align_project):
    es = es_align_project
    first = _align(client, es)
    assert first.status_code == 200, first.text
    first_body = first.json()
    report_path = Path(first_body["report_path"])
    assert first_body["mismatch_records"]

    project_before = {
        "zh_jobs": (es.zh_root / JOBS_RELATIVE).read_bytes(),
        "zh_unchanged": (es.zh_root / UNCHANGED_RELATIVE).read_bytes(),
        "manifest": (es.zh_root / MANIFEST).read_bytes(),
        "snapshot_jobs": (es.old_root / "data" / JOBS_RELATIVE).read_bytes(),
        "state": (es.old_root / ".remis_es_source_state.json").read_bytes(),
    }

    second = _align(client, es)
    assert second.status_code == 200, second.text
    body = second.json()

    # 零写入：zh、manifest、快照、source state 字节全部不变。
    assert (es.zh_root / JOBS_RELATIVE).read_bytes() == project_before["zh_jobs"]
    assert (es.zh_root / UNCHANGED_RELATIVE).read_bytes() == project_before["zh_unchanged"]
    assert (es.zh_root / MANIFEST).read_bytes() == project_before["manifest"]
    assert (es.old_root / "data" / JOBS_RELATIVE).read_bytes() == project_before["snapshot_jobs"]
    assert (es.old_root / ".remis_es_source_state.json").read_bytes() == project_before["state"]
    assert body["writes"] == {"zh_files_written": [], "snapshot_files_updated": [],
                              "snapshot_files_removed": [],
                              "manifest_updated": False, "source_state_updated": False}
    assert set(body["entry_counts"].values()) == {0}
    assert body["mismatch_records"] == []
    # 失配记录不因重跑丢失：历史完整保留旧译文全文（含整文件删除的真实 zh）。
    history = {(item["file_name"], item["key"]): item for item in body["mismatch_history"]}
    assert len(history) == len(first_body["mismatch_records"])
    jobs_first = next(item for item in first_body["files"]
                      if item["file_name"] == JOBS_RELATIVE)
    blocked_key = jobs_first["mismatch_entries"][0]["key"]
    assert history[(JOBS_RELATIVE, blocked_key)]["translation"] == ZH_TYCHO_BLOCKED
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert any(item["translation"] == ZH_TYCHO_BLOCKED
               for item in payload["mismatch_history"])

    # 第三次运行：报告逐字节稳定（不再重写）。
    report_after_second = report_path.read_bytes()
    third = _align(client, es)
    assert third.status_code == 200, third.text
    assert report_path.read_bytes() == report_after_second


# ---------------------------------------------------------------------------
# 边界：路径必须存在且形似 ES 数据树（复用 discover 的根结构探测，防误指）。
# ---------------------------------------------------------------------------
def test_align_api_rejects_invalid_source_roots_without_writes(client, es_align_project):
    es = es_align_project
    zh_jobs_before = (es.zh_root / JOBS_RELATIVE).read_bytes()
    manifest_before = (es.zh_root / MANIFEST).read_bytes()

    # 未知项目 → 404。
    missing_project = client.post("/api/agent/endless-sky/align", json={
        "project_id": "no-such-project",
        "source_root": str(es.new_root),
    })
    assert missing_project.status_code == 404, missing_project.text
    assert missing_project.json()["detail"]["code"] == "es_project_not_found"

    # 不存在的根 → 404 es_align_source_root_missing。
    missing = _align(client, es, source_root=str(es.workspace.tmp_path / "not-there"))
    assert missing.status_code == 404, missing.text
    assert missing.json()["detail"]["code"] == "es_align_source_root_missing"

    # 存在但不是 ES 数据树（任意 .txt）→ 422 es_align_source_not_es_tree。
    stranger = es.workspace.tmp_path / "stranger"
    stranger.mkdir()
    _write(stranger / "notes.txt", "just some release notes\r\n")
    not_es = _align(client, es, source_root=str(stranger))
    assert not_es.status_code == 422, not_es.text
    assert not_es.json()["detail"]["code"] == "es_align_source_not_es_tree"
    assert "data tree" in not_es.json()["detail"]["message"]

    # 零写入：zh 树、manifest、报告文件都未被触碰。
    assert (es.zh_root / JOBS_RELATIVE).read_bytes() == zh_jobs_before
    assert (es.zh_root / MANIFEST).read_bytes() == manifest_before
    assert not (es.old_root / ALIGN_REPORT_FILENAME).exists()
    assert not (es.old_root / ".remis_es_source_state.json").exists()


# ---------------------------------------------------------------------------
# 显式 report_path：报告写到调用方指定的位置（含完整失配旧译文）。
# ---------------------------------------------------------------------------
def test_align_api_writes_report_to_explicit_report_path(client, es_align_project):
    es = es_align_project
    custom = es.workspace.tmp_path / "reports" / "nested" / "align.json"

    response = _align(client, es, report_path=str(custom))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["report_path"] == str(custom)
    assert custom.is_file()  # atomic_write 建出缺失的父目录

    payload = json.loads(custom.read_text(encoding="utf-8"))
    jobs = next(item for item in payload["files"] if item["file_name"] == JOBS_RELATIVE)
    assert jobs["mismatch_entries"][0]["translation"] == ZH_TYCHO_BLOCKED
    assert any(item["translation"] == ZH_TYCHO_BLOCKED
               for item in payload["mismatch_records"])
    # 项目数据目录默认位置不落报告。
    assert not (es.old_root / ALIGN_REPORT_FILENAME).exists()
