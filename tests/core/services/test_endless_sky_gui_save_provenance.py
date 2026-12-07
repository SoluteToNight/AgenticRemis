"""GUI 保存链路的 ES provenance 刷新回归测试（review round 2 发现 4 的固化）。

缺陷回顾：GUI 保存（``ProofreadingService.save_proofread_data`` → adapter
``save_proofread_data``）成功后只 ``acknowledge`` manifest 的 needs_review，
与 ``es.source_changed`` 的消警机制（source state 文件绑定刷新）完全无关
——修复该 key 的 GUI 保存永远消不掉这条持久告警（agent 保存路径会刷新）。

修复后契约（本文件固化）：GUI 保存成功后，保存的 key 在 source state 中
绑定到冻结原文（与 agent ``save_revision`` 的
``_record_saved_provenance`` 同一效果），下一次该文件的扫描不再产生
``es.source_changed``——告警经正常扫描自然退出持久告警集。

真实 M3 导入管线 + 真实保存链路（archive + 版本 + 工作流状态），隔离 tmp
数据库，零模型零网络。材料取自只读 es_translation（真实 substitutions.txt）。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from pathlib import Path, PurePosixPath

import pytest

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.services.endless_sky_align_service import (
    EndlessSkyAlignService,
    load_source_state,
)
from scripts.core.services.endless_sky_import_service import GAME_ID
from scripts.core.services.endless_sky_scan_service import EndlessSkyScanService

ES_TRANSLATION_ROOT = Path(__file__).resolve().parents[4] / "es_translation"
REAL_DATA = ES_TRANSLATION_ROOT / "data"
REAL_ZH = ES_TRANSLATION_ROOT / "zh_cn"
REAL_PAIR = ["substitutions.txt"]

ADAPTER = EndlessSkyAdapter()
SERVICE = EndlessSkyAlignService()


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    return path


def _sidecar_records(project) -> list[dict]:
    path = Path(project["source_path"]) / ".remis_errors.json"
    return json.loads(path.read_text(encoding="utf-8"))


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

    from scripts.core import db_models  # noqa: F401 — register tables before create_all
    from scripts.core.db_manager import db_manager

    old_db_path = db_manager.db_path
    old_async_engine = getattr(db_manager, "_async_engine", None)
    if old_async_engine is not None:
        db_manager._async_engine.dispose()
        del db_manager._async_engine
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
def manager(isolated_db, archive):
    from scripts.core.project_manager import ProjectManager
    from scripts.core.repositories.project_repository import ProjectRepository
    from scripts.core.services.file_service import FileService
    from scripts.core.services.translation_archive_service import TranslationArchiveService

    return ProjectManager(
        file_service=FileService(),
        project_repository=ProjectRepository(str(isolated_db)),
        archive_service=TranslationArchiveService(am=archive),
        db_path=str(isolated_db),
    )


@pytest.fixture
async def changed_project(manager, archive, tmp_path):
    """导入真实 substitutions.txt → 对齐到上游突变（Earth → Terra）。"""
    from scripts.core.services.endless_sky_import_service import EndlessSkyImportService
    from scripts.core.services.translation_archive_service import TranslationArchiveService

    assert ES_TRANSLATION_ROOT.is_dir(), "es_translation/ must exist beside Remis/"
    data_root = tmp_path / "es_input" / "data"
    zh_root_input = tmp_path / "es_input" / "zh_cn"
    for source_root, target_root in ((REAL_DATA, data_root), (REAL_ZH, zh_root_input)):
        target_root.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_root / REAL_PAIR[0], target_root / REAL_PAIR[0])

    imported = await EndlessSkyImportService(
        manager, archive_service=TranslationArchiveService(am=archive)).import_existing(
        english_data_dir=data_root, chinese_tree_dir=zh_root_input,
        workspace_root=tmp_path / "workspace")
    tree_root = Path(imported["tree_root"])
    project = {
        "project_id": imported["project_id"],
        "source_path": str(tree_root),
        "translation_dirs": [str(tree_root / "zh_cn")],
        "game_id": GAME_ID,
        "source_language": "en",
    }

    new_root = tmp_path / "upstream"
    (new_root / "data").mkdir(parents=True)
    new_text = (REAL_DATA / REAL_PAIR[0]).read_text(encoding="utf-8").replace(
        '"<home planet>" "Earth"', '"<home planet>" "Terra"')
    assert new_text != (REAL_DATA / REAL_PAIR[0]).read_text(encoding="utf-8")
    _write(new_root / "data" / REAL_PAIR[0], new_text)

    report = SERVICE.align_tree(project, new_root)
    jobs = next(item for item in report.files if item.file_name == REAL_PAIR[0])
    assert jobs.counts["changed"] == 1

    scan = EndlessSkyScanService().scan(project)
    assert len(scan.scanned_files) == 1
    changed = [item for item in _sidecar_records(project)
               if item["error_code"] == "es.source_changed"]
    assert len(changed) == 1
    return {"imported": imported, "project": project, "issue_key": changed[0]["key"],
            "previous_source": "Earth", "current_source": "Terra"}


async def test_gui_save_refreshes_source_binding_and_next_scan_clears_the_alert(
        manager, archive, changed_project):
    """GUI 保存修复 key → state 绑定刷新 → 复扫不再产生 es.source_changed。"""
    from scripts.core.services.proofreading_service import ProofreadingService

    es = changed_project
    service = ProofreadingService(project_manager=manager, archive_manager=archive)
    files = await manager.get_project_files(es["imported"]["project_id"])
    translation = next(item for item in files if item.get("file_type") == "translation")
    zh_path = Path(translation["file_path"])
    base_revision = hashlib.sha256(zh_path.read_bytes()).hexdigest()
    tree_root = Path(es["project"]["source_path"])

    # 保存前：state 把该 key 绑在旧原文上（align 故意保留，供扫描挂告警）。
    before = load_source_state(tree_root)
    assert before["files"][REAL_PAIR[0]][es["issue_key"]] == es["previous_source"]

    # GUI 保存链路（无 agent 参与）：修复该 key 的译文。
    result = await service.save_proofread_data(
        es["imported"]["project_id"], translation["file_id"],
        [{"key": es["issue_key"], "translation": "特拉"}], [], base_revision,
        config_revision=(await service.get_document_revision(es["imported"]["project_id"], translation["file_id"]))["config_revision"],
        source_revision=hashlib.sha256((tree_root / "data" / REAL_PAIR[0]).read_bytes()).hexdigest())
    assert result and result.get("status") == "success", result
    assert "特拉" in zh_path.read_text(encoding="utf-8")

    # 保存后：provenance 刷新为新原文（修复前 GUI 链路不触碰 state）。
    state = load_source_state(tree_root)
    assert state["files"][REAL_PAIR[0]][es["issue_key"]] == es["current_source"]

    # 下一次扫描：绑定一致 → 不再产生 es.source_changed（告警退出持久集）。
    EndlessSkyScanService().scan(es["project"])
    remaining = [item for item in _sidecar_records(es["project"])
                 if item["error_code"] == "es.source_changed"
                 and item["key"] == es["issue_key"]]
    assert remaining == []


async def test_gui_save_of_unaligned_project_leaves_no_stale_binding(
        manager, archive, tmp_path):
    """对照：对未对齐项目的 GUI 保存创建正确的新绑定（不静默失败）。"""
    from scripts.core.services.endless_sky_import_service import EndlessSkyImportService
    from scripts.core.services.proofreading_service import ProofreadingService
    from scripts.core.services.translation_archive_service import TranslationArchiveService

    data_root = tmp_path / "plain" / "data"
    zh_root_input = tmp_path / "plain" / "zh_cn"
    for source_root, target_root in ((REAL_DATA, data_root), (REAL_ZH, zh_root_input)):
        target_root.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_root / REAL_PAIR[0], target_root / REAL_PAIR[0])
    imported = await EndlessSkyImportService(
        manager, archive_service=TranslationArchiveService(am=archive)).import_existing(
        english_data_dir=data_root, chinese_tree_dir=zh_root_input,
        workspace_root=tmp_path / "workspace2")
    tree_root = Path(imported["tree_root"])
    project = {
        "project_id": imported["project_id"],
        "source_path": str(tree_root),
        "translation_dirs": [str(tree_root / "zh_cn")],
        "game_id": GAME_ID,
        "source_language": "en",
    }
    assert not (tree_root / ".remis_es_source_state.json").exists()

    service = ProofreadingService(project_manager=manager, archive_manager=archive)
    files = await manager.get_project_files(imported["project_id"])
    translation = next(item for item in files if item.get("file_type") == "translation")
    zh_path = Path(translation["file_path"])
    base_revision = hashlib.sha256(zh_path.read_bytes()).hexdigest()

    # 找一个真实 key（ substitutions.txt 的第一译文条目）与其冻结原文。
    source_path = tree_root / "data" / REAL_PAIR[0]
    source_doc = ADAPTER.parse(source_path, {"relative_path": REAL_PAIR[0]})
    entry = source_doc.entries[0]
    assert entry.key and entry.value

    result = await service.save_proofread_data(
        imported["project_id"], translation["file_id"],
        [{"key": entry.key, "translation": entry.value}], [], base_revision,
        config_revision=(await service.get_document_revision(imported["project_id"], translation["file_id"]))["config_revision"],
        source_revision=hashlib.sha256(source_path.read_bytes()).hexdigest())
    assert result and result.get("status") == "success", result

    state = load_source_state(tree_root)
    assert state["files"][REAL_PAIR[0]][entry.key] == entry.value
