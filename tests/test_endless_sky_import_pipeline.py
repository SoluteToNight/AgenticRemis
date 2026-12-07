"""M3 第①步：全项目导入管线（remis_migration_review.md §3.1/§3.3/§6-M3）。

在小样本真实文件上验证导入管线（真实全量导入在第②步执行）：

- 成对登记：英文源树 + 已有中文树登记进真实 Remis 项目（endless-sky-zh），
  源文件以 file_type="source" 登记并保持只读（保存服务拒绝改源文件）；
- 导入已有中文：按相对路径 + 绑定表导入，空串译文是合法值不被丢弃；
- 来源 manifest：复用 workflow_bridge 的既有 manifest 机制，供
  proofreading.output_record 与扫描/保存服务读取；
- 输入哈希：两棵树每文件 sha256 全部记录；
- 无法绑定的条目产出诊断清单，不静默跳过。

测试文件复制自 es_translation/data 与 es_translation/zh_cn 的真实小样本
（substitutions.txt、wanderer/wanderers.txt），es_translation/ 只读不修改。
"""
from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.workflow_bridge import MANIFEST
from scripts.core.services.endless_sky_import_service import (
    DEFAULT_PROJECT_NAME,
    EndlessSkyImportError,
    EndlessSkyImportService,
    IMPORT_REPORT_FILENAME,
    hash_translation_tree,
    sha256_file,
)

ES_TRANSLATION_ROOT = Path(__file__).resolve().parents[2] / "es_translation"
REAL_PAIRS = ["substitutions.txt", "wanderer/wanderers.txt"]

# 真实样本要点：substitutions.txt 有 4 条译文（含 "地球"）；wanderers.txt 有
# 413 条条目，其中 3 个合法空词槽（2 个 phrase word + planet "The Eye" 的
# spaceport）。合计绑定 417 条，其中 3 条空串译文。
EXPECTED_BOUND = 417
EXPECTED_EMPTY = 3
ADAPTER = EndlessSkyAdapter()


@pytest.fixture
def archive(tmp_path, monkeypatch):
    """Isolated translation archive database (pattern of the M1/M2 loop tests)."""
    import scripts.core.archive_manager as module

    monkeypatch.setattr(module, "MODS_CACHE_DB_PATH", str(tmp_path / "archive.sqlite"))
    manager = module.ArchiveManager()
    manager.initialize_database()
    yield manager
    manager.close()


@pytest.fixture
def isolated_db(tmp_path):
    """Point the project database at tmp_path (pattern of the M1/M2 loop tests)."""
    from sqlmodel import SQLModel

    from scripts.core import db_models  # noqa: F401 — register tables before create_all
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
def es_input(tmp_path):
    """小样本真实文件对：从 es_translation 复制 data/ 与 zh_cn/ 到 tmp 输入树。"""
    assert ES_TRANSLATION_ROOT.is_dir(), "es_translation/ must exist beside Remis/"
    data_root = tmp_path / "es_input" / "data"
    zh_root = tmp_path / "es_input" / "zh_cn"
    for relative in REAL_PAIRS:
        for source_root, target_root in ((ES_TRANSLATION_ROOT / "data", data_root),
                                         (ES_TRANSLATION_ROOT / "zh_cn", zh_root)):
            source = source_root / PurePosixPath(relative)
            assert source.is_file(), f"missing real fixture file: {source}"
            target = target_root / PurePosixPath(relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    return SimpleNamespace(
        data=data_root, zh=zh_root,
        en_hashes=hash_translation_tree(data_root),
        zh_hashes=hash_translation_tree(zh_root),
    )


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
def service(manager, archive):
    from scripts.core.services.translation_archive_service import TranslationArchiveService

    return EndlessSkyImportService(
        manager, archive_service=TranslationArchiveService(am=archive))


async def _import(service, es_input, workspace):
    return await service.import_existing(
        english_data_dir=es_input.data,
        chinese_tree_dir=es_input.zh,
        workspace_root=workspace,
    )


def _zh_document(zh_root: Path, relative: str):
    return ADAPTER.parse(zh_root / PurePosixPath(relative), {"relative_path": relative})


def _spaceport_empty_key(zh_root: Path) -> str:
    """planet "The Eye" 的合法空词槽 key（按真实文件内容动态求取）。"""
    matches = [entry for entry in _zh_document(zh_root, "wanderer/wanderers.txt").entries
               if entry.value == "" and entry.metadata["field_role"] == "spaceport"]
    assert len(matches) == 1, matches
    return matches[0].key


def _diagnostics(report, code):
    return [item for item in report["import"]["diagnostics"] if item["code"] == code]


def _archived_value(archive, version_id, file_path: str, key: str):
    row = archive.connection.execute(
        "SELECT t.translated_text FROM translated_entries t "
        "JOIN source_entries s ON t.source_entry_id = s.source_entry_id "
        "WHERE s.version_id = ? AND s.file_path = ? AND s.entry_key = ? "
        "AND t.language_code = 'zh-CN'",
        (version_id, file_path, key)).fetchone()
    return None if row is None else row[0]


# ---------------------------------------------------------------------------
# ① 成对登记
# ---------------------------------------------------------------------------
async def test_paired_registration_creates_real_read_only_project(
        service, archive, es_input, tmp_path):
    report = await _import(service, es_input, tmp_path / "workspace")

    assert report["status"] == "success"
    assert report["project_name"] == DEFAULT_PROJECT_NAME == "endless-sky-zh"
    assert report["game_id"] == "endless_sky"

    # 真实项目落库，两棵树登记进同一个项目。
    project = await service.project_manager.get_project(report["project_id"])
    assert project["name"] == "endless-sky-zh"
    assert project["game_id"] == "endless_sky"
    assert Path(project["source_path"]).resolve() == \
        (tmp_path / "workspace" / "endless-sky-zh").resolve()

    files = await service.project_manager.get_project_files(report["project_id"])
    sources = [item for item in files if item["file_type"] == "source"]
    translations = [item for item in files if item["file_type"] == "translation"]
    assert sorted(Path(item["file_path"]).name for item in sources) == \
        ["substitutions.txt", "wanderers.txt"]
    assert sorted(Path(item["file_path"]).name for item in translations) == \
        ["substitutions.txt", "wanderers.txt"]
    assert all("data" in PurePosixPath(Path(item["file_path"]).as_posix()).parts
               for item in sources)
    assert all("zh_cn" in PurePosixPath(Path(item["file_path"]).as_posix()).parts
               for item in translations)

    # 英文源树登记为只读源文件；保存业务能力拒绝修改任何源资源
    # （game_adapters/proofreading.py:105-106）。服务层把该拒绝折叠为 False。
    from scripts.core.game_adapters import proofreading as proofreading_adapter
    from scripts.core.services.proofreading_service import ProofreadingService
    proofreading = ProofreadingService(project_manager=service.project_manager,
                                       archive_manager=archive)
    source_record = sources[0]
    with pytest.raises(ValueError, match="Source resources are read-only"):
        await proofreading_adapter.save_proofread_data(
            proofreading, project, source_record["file_path"], source_record["file_id"],
            [{"key": "anything", "translation": "改源文件"}])
    from scripts.core.services.proofreading_service import ProofreadingDataError
    with pytest.raises(ProofreadingDataError) as rejected:
        await proofreading.save_proofread_data(
            report["project_id"], source_record["file_id"],
            [{"key": "anything", "translation": "改源文件"}])
    assert rejected.value.code == "source_is_readonly"


# ---------------------------------------------------------------------------
# ② 导入 + 绑定 + 空译文
# ---------------------------------------------------------------------------
async def test_import_binds_by_relative_path_and_preserves_empty_translations(
        service, archive, es_input, tmp_path):
    report = await _import(service, es_input, tmp_path / "workspace")
    zh_root = es_input.zh

    assert report["import"]["bound_entry_count"] == EXPECTED_BOUND == 417
    assert report["archive"]["match_count"] == EXPECTED_BOUND
    assert report["archive"]["archived_row_count"] == EXPECTED_BOUND

    # 空串译文是合法值：3 条空词槽全部绑定并保留，不在诊断里。
    assert report["import"]["empty_translation_count"] == EXPECTED_EMPTY == 3
    empty_key = _spaceport_empty_key(zh_root)
    empty_keys = {item["key"] for item in report["import"]["empty_translations"]}
    assert empty_key in empty_keys
    diagnostic_keys = {item["key"] for item in report["import"]["diagnostics"]}
    assert all(item["key"] not in diagnostic_keys
               for item in report["import"]["empty_translations"])

    # 归档里逐条核对：空译文保留为空串，真实译文保留原值。
    version_id = report["archive"]["version_id"]
    assert _archived_value(archive, version_id,
                           "wanderer/wanderers.txt", empty_key) == ""
    earth_key = next(entry.key for entry in _zh_document(zh_root, "substitutions.txt").entries
                     if entry.value == "地球")
    assert _archived_value(archive, version_id,
                           "substitutions.txt", earth_key) == "地球"

    # 导入前后中文文件逐文件哈希一致（§6-M3 验收）。
    assert hash_translation_tree(zh_root) == es_input.zh_hashes
    assert report["chinese_tree"]["unchanged_after_import"] is True


# ---------------------------------------------------------------------------
# ③ 输入哈希
# ---------------------------------------------------------------------------
async def test_input_hashes_recorded_for_both_trees(service, es_input, tmp_path):
    report = await _import(service, es_input, tmp_path / "workspace")

    assert report["english_tree"]["input_sha256"] == es_input.en_hashes
    assert report["chinese_tree"]["input_sha256"] == es_input.zh_hashes
    # 独立复核：报告里的哈希就是磁盘上真实文件的 sha256。
    for relative, digest in es_input.en_hashes.items():
        assert sha256_file(es_input.data / PurePosixPath(relative)) == digest
    manifest = json.loads(Path(report["manifest"]["path"]).read_text(encoding="utf-8"))
    assert report["manifest"]["source_hash_matches_input"] is True
    assert report["manifest"]["file_count"] == len(REAL_PAIRS)
    for relative, record in manifest["files"].items():
        assert record["source_hash"] == es_input.en_hashes[relative]


# ---------------------------------------------------------------------------
# ④ 无法绑定 → 诊断清单（不静默跳过）
# ---------------------------------------------------------------------------
async def test_unbindable_entries_produce_diagnostics_not_silent_skip(
        service, archive, es_input, tmp_path):
    # 真实漂移样本：向 wanderers.txt 的副本追加英文源里没有的条目；
    # 再放一个没有英文对应文件的中文文件（orphan.txt）。
    with (es_input.zh / "wanderer/wanderers.txt").open("r", encoding="utf-8", newline="") as handle:
        drift = handle.read()
    with (es_input.zh / "wanderer/wanderers.txt").open("w", encoding="utf-8", newline="") as handle:
        handle.write(drift + '\r\n\r\nplanet "Orphan Domain"\r\n\tdescription "孤儿条目描述"\r\n')
    orphan = es_input.zh / "legacy" / "orphan.txt"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(es_input.zh / "substitutions.txt", orphan)

    en_keys = {entry.key for entry in
               _zh_document(es_input.data, "wanderer/wanderers.txt").entries}
    zh_keys = {entry.key for entry in
               _zh_document(es_input.zh, "wanderer/wanderers.txt").entries}
    drift_keys = zh_keys - en_keys
    assert len(drift_keys) == 1
    drift_key = next(iter(drift_keys))

    report = await _import(service, es_input, tmp_path / "workspace")

    unbound = _diagnostics(report, "es_import_unbound_entry")
    by_reason = {}
    for item in unbound:
        by_reason.setdefault(item["reason"], []).append(item)

    # 漂移条目：文件存在但源快照里没有这个条目（planet 新增 description）。
    drift_items = [item for item in by_reason.get("source_entry_missing", [])
                   if item["file"] == "wanderer/wanderers.txt"]
    assert [item["key"] for item in drift_items] == [drift_key]
    assert drift_key.endswith("::description:1")
    # 整个文件无法绑定：orphan.txt 的每一条都进了诊断。
    orphan_items = [item for item in by_reason.get("source_file_missing", [])
                    if item["file"] == "legacy/orphan.txt"]
    assert len(orphan_items) == 4
    assert _diagnostics(report, "es_import_unrecognized_file") == []
    assert _diagnostics(report, "es_import_source_missing") == []

    # 其余 417 条照常绑定导入；诊断不吞掉成功路径。
    assert report["import"]["bound_entry_count"] == EXPECTED_BOUND
    assert report["archive"]["match_count"] == EXPECTED_BOUND
    assert report["archive"]["empty_translations_persisted"] is True
    assert report["import"]["diagnostic_count"] == len(unbound)
    assert report["import"]["translation_files_without_source"] == ["legacy/orphan.txt"]
    # 无法绑定的条目确实没有进入归档。
    assert _archived_value(archive, report["archive"]["version_id"],
                           "legacy/orphan.txt", orphan_items[0]["key"]) is None


# ---------------------------------------------------------------------------
# ⑤ 来源 manifest 服务于既有消费方
# ---------------------------------------------------------------------------
async def test_source_manifest_serves_existing_provenance_consumers(
        service, es_input, tmp_path):
    from scripts.core.game_adapters.output_records import output_record

    report = await _import(service, es_input, tmp_path / "workspace")
    zh_root = Path(report["chinese_tree"]["root"])

    manifest_path = zh_root / MANIFEST
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    assert manifest["game_id"] == "endless_sky"

    # proofreading.output_record（proofreading.py:10）直接读到明确来源，
    # 不再依赖 key 集合推断。
    root, record = output_record(zh_root / "wanderer/wanderers.txt")
    assert Path(root).resolve() == zh_root.resolve()
    assert record["source_path"] == "data/wanderer/wanderers.txt"
    assert record["language"] == "zh-CN"
    assert record["source_hash"] == es_input.en_hashes["wanderer/wanderers.txt"]
    # 绑定表在 manifest 里：空词槽的源值也是合法的空串。
    empty_key = _spaceport_empty_key(zh_root)
    entries = {item["key"]: item["source"] for item in record["entries"]}
    assert entries[empty_key] == ""
    assert len(entries) == 413

    # 保存路径（save_revision）用 source_hash 冻结英文源修订：与磁盘一致。
    source_file = Path(report["tree_root"]) / "data/wanderer/wanderers.txt"
    assert sha256_file(source_file) == record["source_hash"]


# ---------------------------------------------------------------------------
# ⑥ 隔离工作区保护 + 报告落盘
# ---------------------------------------------------------------------------
async def test_import_refuses_existing_workspace_and_persists_report(
        service, es_input, tmp_path):
    report = await _import(service, es_input, tmp_path / "workspace")

    persisted = Path(report["tree_root"]) / IMPORT_REPORT_FILENAME
    assert persisted.is_file()
    on_disk = json.loads(persisted.read_text(encoding="utf-8"))
    assert on_disk["project_id"] == report["project_id"]

    with pytest.raises(EndlessSkyImportError) as excinfo:
        await _import(service, es_input, tmp_path / "workspace")
    assert excinfo.value.code == "workspace_exists"



# ---------------------------------------------------------------------------
# ⑦ F2 回归：共享保存路径与 ES 预检语义一致（源含变量 + 空候选）
# ---------------------------------------------------------------------------
# 空词槽是合法值（评审 §6-M3「空译文不丢失」）：源值含变量时，把译文清空在
# 预检层只是质量告警（es.suspected_missing_translation），共享保存路径
# （game_adapters/proofreading.save_proofread_data 的 adapter.validate error
# 门槛）必须同样放行；真正丢弃变量的非空候选则按条目带 key 与具体原因拒绝，
# 且不再被服务层折叠成无原因的 False / es_save_failed。
#
# 固定做法：es_translation/ 只读，把真实样本对复制进 tmp（es_input fixture）
# 之后，在两棵 tmp 副本的 substitutions.txt 末尾按相同位置追加一个「源值含
# 变量、译文为空」的替换词槽（位置键绑定要求两棵树节点序列保持一致）。
_GREETING_DATA = '\t"<test greeting>" "Welcome to <destination>."\r\n'
_GREETING_ZH = '\t"<test greeting>" ""\r\n'
_GREETING_FILLED = "欢迎来到<destination>。"


def _append_variable_slot(es_input) -> None:
    for root, line in ((es_input.data, _GREETING_DATA), (es_input.zh, _GREETING_ZH)):
        with (root / "substitutions.txt").open("a", encoding="utf-8", newline="") as handle:
            handle.write(line)


def _greeting_key(zh_root: Path) -> str:
    document = _zh_document(zh_root, "substitutions.txt")
    return next(entry.key for entry in document.entries
                if entry.value == "" and entry.metadata.get("field_role") == "replacement")


async def _imported_stack(service, archive, es_input, tmp_path):
    """导入（含追加词槽）后返回 (report, project, zh_record, proofreading)。"""
    from scripts.core.services.proofreading_service import ProofreadingService

    _append_variable_slot(es_input)
    report = await _import(service, es_input, tmp_path / "workspace")
    project = await service.project_manager.get_project(report["project_id"])
    files = await service.project_manager.get_project_files(report["project_id"])
    zh_record = next(item for item in files if item["file_type"] == "translation"
                     and Path(item["file_path"]).name == "substitutions.txt")
    proofreading = ProofreadingService(project_manager=service.project_manager,
                                       archive_manager=archive)
    return report, project, zh_record, proofreading


async def _adapter_save(proofreading, project, zh_record, items):
    from scripts.core.game_adapters import proofreading as proofreading_adapter
    return await proofreading_adapter.save_proofread_data(
        proofreading, project, zh_record["file_path"], zh_record["file_id"], items,
        source_revision=sha256_file(Path(project["source_path"]) / "data" / "substitutions.txt"))


async def test_save_allows_empty_candidate_for_variable_source(
        service, archive, es_input, tmp_path):
    report, project, zh_record, proofreading = await _imported_stack(
        service, archive, es_input, tmp_path)
    zh_root = Path(report["chinese_tree"]["root"])
    key = _greeting_key(zh_root)

    # Sanity: a filled candidate that keeps the variable saves fine.
    ok = await _adapter_save(proofreading, project, zh_record,
                             [{"key": key, "translation": _GREETING_FILLED}])
    assert ok["status"] == "success"

    # F2: clearing the translation is a legal empty word slot; the shared
    # save path must not reject it (the precheck only warns for empty targets).
    cleared = await _adapter_save(proofreading, project, zh_record,
                                  [{"key": key, "translation": ""}])
    assert cleared["status"] == "success"
    with Path(zh_record["file_path"]).open("r", encoding="utf-8", newline="") as handle:
        zh_text = handle.read()
    assert '\t"<test greeting>" ""\r\n' in zh_text
    assert _GREETING_FILLED not in zh_text
    # The archive baseline moved with the file, empty value included.
    assert _archived_value(archive, report["archive"]["version_id"],
                           "substitutions.txt", key) == ""


async def test_save_rejects_variable_dropping_candidate_with_key_and_reason(
        service, archive, es_input, tmp_path):
    from scripts.core.services.proofreading_service import ProofreadingDataError
    from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError

    report, project, zh_record, proofreading = await _imported_stack(
        service, archive, es_input, tmp_path)
    key = _greeting_key(Path(report["chinese_tree"]["root"]))
    target_path = Path(zh_record["file_path"])
    before = target_path.read_bytes()

    # The candidate drops <destination>: rejected with the entry key and the
    # concrete rule reason, not a bare message.
    with pytest.raises(ProofreadingDataError) as excinfo:
        await _adapter_save(proofreading, project, zh_record,
                            [{"key": key, "translation": "欢迎光临。"}])
    assert excinfo.value.code == "invalid_translation_tokens"
    assert excinfo.value.status_code == 422
    assert key in excinfo.value.message
    assert "es.variable_mismatch" in excinfo.value.message

    # No half-write: the rejection happens before any file or archive change.
    assert target_path.read_bytes() == before

    # The service layer re-raises the typed error instead of folding it into
    # a reason-less False (which upstream turns into 500 es_save_failed).
    with pytest.raises(EndlessSkyAgentError) as service_exc:
        await proofreading.save_proofread_data(
            report["project_id"], zh_record["file_id"],
            [{"key": key, "translation": "欢迎光临。"}], [], sha256_file(target_path),
            config_revision=(await proofreading.get_document_revision(report["project_id"], zh_record["file_id"]))["config_revision"],
            source_revision=sha256_file(Path(project["source_path"]) / "data" / "substitutions.txt"))
    assert service_exc.value.code == "es_structural_rejected"
    assert any(item["key"] == key for item in service_exc.value.extra["findings"])
    assert target_path.read_bytes() == before
