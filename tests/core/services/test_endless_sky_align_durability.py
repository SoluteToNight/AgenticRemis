"""Endless Sky alignment durability regression tests (review round 2 fixes).

Pins the three durability defects found in review round 2, each as the exact
probe scenario that used to fail:

- **崩溃窗口不丢失配译文**（发现 1/6）：逐文件写入失败（zh 已落盘、快照
  copyfile 抛 OSError）只让该文件失败，该文件已算出的 mismatch/changed/moved
  记录保留在结果对象里——报告 JSON（报告路径由调用方提供，Agent 对齐入口
  总是提供默认路径）保留失配值的完整持久副本。修复前 except 用全新
  FileAlignResult 替换，失配记录连内存报告对象都没有。
- **写序崩溃窗口不丢 es.source_changed**（发现 7）：source state（旧原文
  provenance）在第一个破坏性写入之前落盘；state 写失败时树零写入、重跑完整
  重做，复扫照常挂出 es.source_changed。修复前 manifest 先写、快照已覆盖，
  重跑 diff==unchanged 零补写，告警永久丢失。
- **report_path 预检**（发现 5）：报告只在任何写入之前预检——已存在的
  非“既有对齐报告”文件（zh/源 .txt、manifest 等）一律拒绝，树零写入；
  报告 JSON 绝不原地覆写受管文件销毁译文（未变更文件没有重建路径）。

零模型、零网络、零数据库：全部走真实 adapter + 合成隔离树。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.workflow_bridge import MANIFEST, _manifest_text
from scripts.core.services.endless_sky_align_service import (
    SOURCE_STATE_FILENAME,
    EndlessSkyAlignError,
    EndlessSkyAlignService,
    load_source_state,
)
from scripts.core.services.endless_sky_import_service import GAME_ID
from scripts.core.services.endless_sky_scan_service import EndlessSkyScanService

ADAPTER = EndlessSkyAdapter()
SERVICE = EndlessSkyAlignService()

JOBS_RELATIVE = "human/jobs.txt"
CHANGED_SOURCE = "Job Board v2"

OLD_TEXT = "\r\n".join([
    'mission "Jobs"',
    '\tname "Job Board"',
    '\tdescription `Bring <fare> home.`',
    '\tblocked `You cannot take this job yet.`',
]) + "\r\n"
NEW_TEXT = "\r\n".join([
    'mission "Jobs"',
    '\tname "Job Board v2"',  # 原文变 → es.source_changed（expected 记旧原文）
    '\tdescription `Bring <fare> home.`',
    # blocked 行被上游删除且同文件内无（角色, 原文）二次匹配目标 → mismatch
]) + "\r\n"

ZH_VALUES = {
    "Job Board": "甲名",
    CHANGED_SOURCE: "甲名",
    "Bring <fare> home.": "把<fare>带回家。",
    "You cannot take this job yet.": "乙拦",
}
MISMATCH_ZH = "乙拦"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    return path


def _make_trees(tmp_path: Path) -> dict:
    """登记快照（含忠实 zh 镜像 + manifest）+ 新上游树（单文件变更）。"""
    old_root = tmp_path / "registered"
    new_root = tmp_path / "upstream"
    zh_root = old_root / "zh_cn"
    (old_root / "data" / "human").mkdir(parents=True)
    (zh_root / "human").mkdir(parents=True)
    (new_root / "data" / "human").mkdir(parents=True)
    _write(old_root / "data" / JOBS_RELATIVE, OLD_TEXT)
    _write(new_root / "data" / JOBS_RELATIVE, NEW_TEXT)
    old_doc = ADAPTER.parse(old_root / "data" / JOBS_RELATIVE,
                            {"relative_path": JOBS_RELATIVE})
    # render 的 translations 按 entry key 索引（M3 导入管线的同一形态）。
    zh_values = {entry.key: ZH_VALUES[entry.value] for entry in old_doc.entries}
    rendered = ADAPTER.render(old_doc, zh_values, {"code": "zh-CN"})
    _write(zh_root / JOBS_RELATIVE, rendered[JOBS_RELATIVE])

    source_doc = ADAPTER.parse(
        old_root / "data" / JOBS_RELATIVE,
        {"relative_path": JOBS_RELATIVE, "project_root": str(old_root)})
    with (zh_root / JOBS_RELATIVE).open("r", encoding="utf-8", newline="") as handle:
        zh_text = handle.read()
    single = json.loads(_manifest_text(
        zh_root, source_doc, GAME_ID, {JOBS_RELATIVE: zh_text}, {"code": "zh-CN"}))
    manifest = {"schema_version": 1, "game_id": GAME_ID, "source_mod_id": None,
                "files": single["files"]}
    _write(zh_root / MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

    project = {
        "project_id": "proj-es-durability",
        "source_path": str(old_root),
        "translation_dirs": [str(zh_root)],
        "game_id": GAME_ID,
        "source_language": "en",
    }
    return {"old_root": old_root, "new_root": new_root, "zh_root": zh_root,
            "project": project}


def _jobs(report):
    return next(item for item in report.files if item.file_name == JOBS_RELATIVE)


def _sidecar_records(project) -> list[dict]:
    path = Path(project["source_path"]) / ".remis_errors.json"
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 发现 1/6：逐文件写入失败不丢弃该文件的失配记录（报告是持久副本）
# ---------------------------------------------------------------------------
def test_crash_after_zh_write_keeps_mismatch_record_in_the_report(tmp_path, monkeypatch):
    import scripts.core.services.endless_sky_align_service as align_module

    state = _make_trees(tmp_path)
    zh_path = state["zh_root"] / JOBS_RELATIVE
    report_path = tmp_path / "align-report.json"

    def boom(src, dst):
        raise OSError("simulated crash between zh write and snapshot copy")

    monkeypatch.setattr(align_module.shutil, "copyfile", boom)
    crashed = SERVICE.align_tree(state["project"], state["new_root"],
                                 report_path=report_path)
    monkeypatch.undo()

    # 该文件如失败，但已算出的失配记录保留（修复前被全新空结果替换）。
    jobs = _jobs(crashed)
    assert jobs.status == "failed"
    assert "OSError" in jobs.error
    assert jobs.counts["mismatch"] == 1
    assert [item["translation"] for item in jobs.mismatch_entries] == [MISMATCH_ZH]
    assert [(item["file_name"], item["translation"]) for item in crashed.mismatch_records] \
        == [(JOBS_RELATIVE, MISMATCH_ZH)]

    # 报告 JSON 落盘且含完整旧译文——失配值的持久副本（修复前报告里也没有）。
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert any(item["translation"] == MISMATCH_ZH
               for item in payload["mismatch_records"])
    # zh 已重写（漂移态），失配值不在 zh 树里——报告是唯一持久副本。
    assert MISMATCH_ZH not in zh_path.read_text(encoding="utf-8")
    # state 已先行落盘（写入次序：state 先于破坏性写入），provenance 记旧原文。
    state_payload = load_source_state(state["old_root"])
    assert "Job Board" in set(state_payload["files"][JOBS_RELATIVE].values())
    # 写失败的文件不留下 manifest 半写记录。
    manifest = json.loads((state["zh_root"] / MANIFEST).read_text(encoding="utf-8"))
    assert manifest["files"][JOBS_RELATIVE]["source_hash"] != ""


def test_write_failed_file_redo_restores_durable_copy(tmp_path, monkeypatch):
    """崩溃轮后重跑：失配记录经 mismatch_history 继续保留（报告同路径）。"""
    import scripts.core.services.endless_sky_align_service as align_module

    state = _make_trees(tmp_path)
    report_path = tmp_path / "align-report.json"

    def boom(src, dst):
        raise OSError("simulated crash")

    monkeypatch.setattr(align_module.shutil, "copyfile", boom)
    SERVICE.align_tree(state["project"], state["new_root"], report_path=report_path)
    monkeypatch.undo()

    rerun = SERVICE.align_tree(state["project"], state["new_root"],
                               report_path=report_path)
    assert _jobs(rerun).status == "aligned"
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    # 崩溃轮报告里的完整旧译文经 mismatch_history 前移——持久副本不被擦除。
    assert MISMATCH_ZH in [item["translation"] for item in payload["mismatch_history"]]
    # 崩溃轮已把失配值从 zh 树移除：本轮同名失配键的 translation 为 None，
    # 历史记录是乙拦仅存的持久副本。
    blocked_key = _jobs(rerun).mismatch_entries[0]["key"]
    current = next(item for item in payload["mismatch_records"]
                   if item["key"] == blocked_key)
    assert current["translation"] is None


# ---------------------------------------------------------------------------
# 发现 7：state 先写——state 写失败 = 树零写入，重跑完整重做，告警不丢
# ---------------------------------------------------------------------------
def test_state_write_failure_aborts_clean_and_rerun_restores_source_changed(
        tmp_path, monkeypatch):
    import scripts.core.services.endless_sky_align_service as align_module

    state = _make_trees(tmp_path)
    zh_path = state["zh_root"] / JOBS_RELATIVE
    snapshot_path = state["old_root"] / "data" / JOBS_RELATIVE
    manifest_path = state["zh_root"] / MANIFEST
    zh_before = zh_path.read_bytes()
    snapshot_before = snapshot_path.read_bytes()
    manifest_before = manifest_path.read_bytes()

    def boom(source_root, files):
        raise OSError("simulated crash at the source-state write")

    monkeypatch.setattr(align_module, "write_source_state", boom)
    with pytest.raises(OSError):
        SERVICE.align_tree(state["project"], state["new_root"])
    monkeypatch.undo()

    # 预检式失败：树零写入（manifest 未写、快照未覆盖、zh 未重写、state 不存在）。
    assert zh_path.read_bytes() == zh_before
    assert snapshot_path.read_bytes() == snapshot_before
    assert manifest_path.read_bytes() == manifest_before
    assert not (state["old_root"] / SOURCE_STATE_FILENAME).exists()

    # 重跑完整重做，复扫照常挂出 es.source_changed（修复前：manifest 已写、
    # 快照已覆盖 → 重跑零补写 → state 永不落盘 → 告警静默丢失）。
    report = SERVICE.align_tree(state["project"], state["new_root"])
    assert _jobs(report).status == "aligned"
    assert (state["old_root"] / SOURCE_STATE_FILENAME).exists()

    scan = EndlessSkyScanService().scan(state["project"])
    assert len(scan.scanned_files) == 1
    changed = [item for item in _sidecar_records(state["project"])
               if item["error_code"] == "es.source_changed"]
    assert len(changed) == 1
    assert changed[0]["details_params"]["previousSource"] == "Job Board"
    assert changed[0]["details_params"]["currentSource"] == CHANGED_SOURCE


# ---------------------------------------------------------------------------
# 发现 5：report_path 预检——拒绝覆写任何既有非报告文件（预检 = 保存）
# ---------------------------------------------------------------------------
def test_report_path_pointed_at_unchanged_zh_file_is_refused(tmp_path):
    state = _make_trees(tmp_path)
    zh_path = state["zh_root"] / JOBS_RELATIVE
    snapshot_path = state["old_root"] / "data" / JOBS_RELATIVE
    manifest_path = state["zh_root"] / MANIFEST
    zh_before = zh_path.read_bytes()
    snapshot_before = snapshot_path.read_bytes()
    manifest_before = manifest_path.read_bytes()

    with pytest.raises(EndlessSkyAlignError) as excinfo:
        SERVICE.align_tree(state["project"], state["new_root"], report_path=zh_path)
    assert excinfo.value.code == "report_path_not_a_report"

    # 树零写入：译文完好（修复前该文件被报告 JSON 原地覆写且无重建路径）。
    assert zh_path.read_bytes() == zh_before
    assert snapshot_path.read_bytes() == snapshot_before
    assert manifest_path.read_bytes() == manifest_before


def test_report_path_pointed_at_manifest_is_refused(tmp_path):
    state = _make_trees(tmp_path)
    manifest_path = state["zh_root"] / MANIFEST
    manifest_before = manifest_path.read_bytes()

    with pytest.raises(EndlessSkyAlignError) as excinfo:
        SERVICE.align_tree(state["project"], state["new_root"],
                           report_path=manifest_path)
    assert excinfo.value.code == "report_path_not_a_report"
    assert manifest_path.read_bytes() == manifest_before


def test_report_path_pointed_at_source_file_is_refused(tmp_path):
    state = _make_trees(tmp_path)
    source_path = state["old_root"] / "data" / JOBS_RELATIVE
    source_before = source_path.read_bytes()

    with pytest.raises(EndlessSkyAlignError) as excinfo:
        SERVICE.align_tree(state["project"], state["new_root"],
                           report_path=source_path)
    assert excinfo.value.code == "report_path_not_a_report"
    assert source_path.read_bytes() == source_before


def test_report_path_allows_new_file_and_prior_report_overwrite(tmp_path):
    state = _make_trees(tmp_path)
    report_path = tmp_path / "align-report.json"

    first = SERVICE.align_tree(state["project"], state["new_root"],
                               report_path=report_path)
    assert _jobs(first).status == "aligned"
    assert any(item["translation"] == MISMATCH_ZH
               for item in first.mismatch_records)
    first_payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert first_payload["mismatch_records"]

    # 既有对齐报告可被重跑覆写，且 mismatch_history 前移（durable record 不擦除）。
    second = SERVICE.align_tree(state["project"], state["new_root"],
                                report_path=report_path)
    assert second.writes == {"zh_files_written": [], "snapshot_files_updated": [],
                             "snapshot_files_removed": [], "manifest_updated": False,
                             "source_state_updated": False}
    second_payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert MISMATCH_ZH in [item["translation"]
                           for item in second_payload["mismatch_history"]]
