"""Endless Sky translation re-binding alignment tests (M5 step ②, §3.3).

Covers the alignment contract of ``endless_sky_align_service`` on the M5-A
mutated fixture (real ES material + the four upstream mutations), no HTTP, no
model/provider, no database (the service takes plain project records):

- fixture material is verbatim from the read-only ``es_translation`` trees
  (asserted line-exactly); the zh tree starts as a faithful render of the
  registered snapshot, exactly like the M3 import pipeline leaves it;
- same key + same source text → the zh value carries over byte-identically;
- same key + changed source text → the zh value still carries over, the
  report records ``changed`` with old/new source, and the persisted source
  state makes the next scan emit ``es.source_changed`` (review queue);
- reorder-shifted keys (removed+added pairs of identical text) are recovered
  by the (field_role, source text) second-chance match and reported ``moved``
  with the translation re-bound to the new key;
- a mismatched entry's full old translation value lands in the report JSON
  (and survives a re-run as ``mismatch_history``) while no stale copy remains
  in the zh tree; whole-file removals preserve every real zh value the same
  way and leave the zh file untouched;
- a zh value the re-bind cannot place (orphan key, or a key the registered
  snapshot never bound — e.g. crash drift) lands in the same mismatch channel
  under a ``reason`` marker instead of being silently dropped;
- new entries / whole-file additions become legal empty word slots;
- unchanged files are never written (snapshot, zh, manifest, state all keep
  their bytes) and the registered snapshot ends up byte-identical to the new
  upstream tree;
- re-running the alignment over the aligned tree writes nothing (manifest and
  source state bytes included) and its report is stable;
- an unparseable new version fails that file honestly with zero writes.

The final test wires the full provenance lifecycle through the real M3
import pipeline + agent save service (isolated tmp databases): align → scan
flags ``es.source_changed`` → ``save_revision`` fixes the translation → the
state is refreshed and the rescan inside the save clears the flag.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from pathlib import Path, PurePosixPath

import pytest

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.workflow_bridge import MANIFEST, _manifest_text
from scripts.core.services.endless_sky_align_service import (
    SOURCE_STATE_FILENAME,
    EndlessSkyAlignService,
    load_source_state,
)
from scripts.core.services.endless_sky_import_service import (
    GAME_ID,
    hash_translation_tree,
    sha256_file,
)
from scripts.core.services.endless_sky_scan_service import EndlessSkyScanService

ES_TRANSLATION_ROOT = Path(__file__).resolve().parents[4] / "es_translation"
REAL_DATA = ES_TRANSLATION_ROOT / "data"
REAL_ZH = ES_TRANSLATION_ROOT / "zh_cn"
ADAPTER = EndlessSkyAdapter()
SERVICE = EndlessSkyAlignService()

JOBS_RELATIVE = "human/near earth jobs.txt"
UNCHANGED_RELATIVE = "substitutions.txt"
REMOVED_RELATIVE = "wanderer/wanderers.txt"
ADDED_RELATIVE = "human/hails.txt"
HAILS_PREFIX_LINES = 22  # real file lines 1-22: GPL header + first phrase block

# ---------------------------------------------------------------------------
# Real material, verbatim (M5-A fixture constants; provenance asserted below).
# Sources (read-only es_translation/data, GNU GPL data as in upstream ES):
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

VERBATIM_SOURCES = [
    ("human/near earth jobs.txt", 35, EARTH_DAY_ROOT),
    ("human/near earth jobs.txt", 36, EARTH_DAY_NAME),
    ("human/near earth jobs.txt", 39, EARTH_DAY_DESC),
    ("human/near earth jobs.txt", 141, FROM_EARTH_DAY_ROOT),
    ("human/near earth jobs.txt", 142, RETURN_NAME),
    ("human/near earth jobs.txt", 145, RETURN_DESC),
    ("human/near earth jobs.txt", 287, TYCHO_ROOT),
    ("human/near earth jobs.txt", 288, TYCHO_NAME),
    ("human/free worlds 0 prologue.txt", 1433, BLOCKED_ORIGIN),
    ("human/free worlds 0 prologue.txt", 1783, BLOCKED_BUNKS),
    ("human/human missions.txt", 5646, CLEARANCE_BLOODSEA),
]

# The only synthetic source line: the text-change mutation under test.
TYCHO_NAME_CHANGED = '\tname "Shipment to Tycho Crater Shipyards"'

# ---------------------------------------------------------------------------
# Synthetic zh values (clearly translator-invented; variables mirror source).
# ---------------------------------------------------------------------------
ZH_EARTH_DAY_NAME = "地球日庆典"
ZH_EARTH_DAY_DESC = "在4月22日前把<fare>带到<destination>参加地球日庆典。报酬为<payment>。"
ZH_EARTH_DAY_BLOCKED = "你需要为Katya和Eyes准备足够的铺位才能继续这个任务。"
ZH_TYCHO_NAME = "发往<planet>的货物"
ZH_TYCHO_BLOCKED = "你已抵达<origin>，但你需要<capacity>的自由空间才能接下Katya在自由世界的任务。"
ZH_RETURN_NAME = "从地球日返程"
ZH_RETURN_DESC = "地球日庆典结束后把<fare>带回<destination>。报酬为<payment>。"


def _old_jobs_text() -> str:
    """Registered snapshot version (line map identical to the M5-A fixture)."""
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
    """Mutated upstream version: reorder + text change + add + remove."""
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
    """zh values keyed by the English source value they translate."""
    return {
        "Earth Day celebration": ZH_EARTH_DAY_NAME,
        EARTH_DAY_DESC[len("\tdescription `"):-len("`")]: ZH_EARTH_DAY_DESC,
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
    """Registered snapshot (with a faithful zh mirror + manifest) + new tree."""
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

    project = {
        "project_id": "proj-es-align",
        "source_path": str(old_root),
        "translation_dirs": [str(zh_root)],
        "game_id": GAME_ID,
        "source_language": "en",
    }
    return {"old_root": old_root, "new_root": new_root, "zh_root": zh_root,
            "project": project}


def _tree_state(paths) -> dict[str, str]:
    return {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(paths)}


def _job_file(report):
    return next(item for item in report.files if item.file_name == JOBS_RELATIVE)


def _records(report, file_name):
    return next(item for item in report.files if item.file_name == file_name)


def _sidecar_records(project) -> list[dict]:
    path = Path(project["source_path"]) / ".remis_errors.json"
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Fixture provenance
# ---------------------------------------------------------------------------
def test_fixture_material_is_verbatim_from_real_files():
    for relative, line_number, expected in VERBATIM_SOURCES:
        with (REAL_DATA / relative).open("r", encoding="utf-8", newline="") as handle:
            lines = handle.readlines()
        assert lines[line_number - 1].rstrip("\r\n") == expected, (
            f"{relative}:{line_number} drifted from the fixture constant")


def test_es_translation_stays_read_only(tmp_path):
    before = hash_translation_tree(ES_TRANSLATION_ROOT)
    state = _make_trees(tmp_path)
    SERVICE.align_tree(state["project"], state["new_root"])
    assert hash_translation_tree(ES_TRANSLATION_ROOT) == before


# ---------------------------------------------------------------------------
# ① 沿用 / ② changed / ③ moved / ④ 失配 / ⑤ 新增——主对齐断言
# ---------------------------------------------------------------------------
def test_alignment_rebinds_all_strategies_on_mutated_fixture(tmp_path):
    state = _make_trees(tmp_path)
    old_source_doc = ADAPTER.parse(state["old_root"] / "data" / JOBS_RELATIVE,
                                   {"relative_path": JOBS_RELATIVE})
    old_zh_doc = ADAPTER.parse(state["zh_root"] / JOBS_RELATIVE,
                               {"relative_path": JOBS_RELATIVE})
    old_zh_by_key = {entry.key: entry for entry in old_zh_doc.entries}
    key_earth_name = _key_of_value(old_source_doc, "Earth Day celebration")
    key_return_name = _key_of_value(old_source_doc, "Return from Earth Day")
    key_tycho_name = _key_of_value(old_source_doc, "Shipment to <planet>")
    key_tycho_blocked = _key_of_value(
        old_source_doc, BLOCKED_ORIGIN[len("\tblocked `"):-len("`")])

    report = SERVICE.align_tree(state["project"], state["new_root"],
                                report_path=tmp_path / "align-report.json")

    # 文件级：1 changed / 1 added / 1 removed / 1 unchanged。
    assert report.file_counts["changed"] == 1
    assert report.file_counts["added"] == 1
    assert report.file_counts["removed"] == 1
    assert report.file_counts["unchanged"] == 1
    assert report.diff_summary["unchanged"] == 2  # Return 块两条（M5-A 分类）

    jobs = _job_file(report)
    assert jobs.status == "aligned"
    # ① 沿用 2 条（Return 块）；② changed 1 条（Tycho name）；
    # ③ moved 3 条（Earth Day 三字段重排找回）；④ 失配 1 条（Tycho blocked）；
    # ⑤ 新增 1 条（clearance）。
    assert jobs.counts == {"carried": 2, "changed": 1, "moved": 3,
                           "mismatch": 1, "empty_new": 1, "zh_missing": 0}

    # ② changed：报告记录旧/新原文，译文沿用。
    changed = jobs.changed_entries
    assert len(changed) == 1
    assert changed[0]["key"] == key_tycho_name
    assert changed[0]["old_source"] == "Shipment to <planet>"
    assert changed[0]["new_source"] == "Shipment to Tycho Crater Shipyards"
    assert changed[0]["translation"] == ZH_TYCHO_NAME

    # ③ moved：重排条目按（角色, 原文）找回并迁移到新 key。
    moved = {item["field_role"]: item for item in jobs.moved_entries}
    assert set(moved) == {"name", "description", "blocked_message"}
    assert moved["name"]["from_key"] == key_earth_name
    assert moved["name"]["to_key"] != key_earth_name
    assert moved["name"]["translation"] == ZH_EARTH_DAY_NAME
    assert moved["blocked_message"]["translation"] == ZH_EARTH_DAY_BLOCKED

    # ④ 失配：旧译文完整进报告。
    assert len(jobs.mismatch_entries) == 1
    assert jobs.mismatch_entries[0]["key"] == key_tycho_blocked
    assert jobs.mismatch_entries[0]["translation"] == ZH_TYCHO_BLOCKED
    assert jobs.mismatch_entries[0]["source_text"].startswith(
        "You have reached <origin>")
    assert report.mismatch_records and all(
        record["translation"] == ZH_TYCHO_BLOCKED and record["file_name"] == JOBS_RELATIVE
        for record in report.mismatch_records
        if record["key"] == key_tycho_blocked)

    # 报告 JSON 落盘：失配旧译文全文可从文件读回。
    payload = json.loads((tmp_path / "align-report.json").read_text(encoding="utf-8"))
    flat = [item for item in payload["mismatch_records"]
            if item["key"] == key_tycho_blocked]
    assert flat and flat[0]["translation"] == ZH_TYCHO_BLOCKED

    # 整文件新增：全部空词槽，zh 文件由 render 创建。
    added = _records(report, ADDED_RELATIVE)
    assert added.status == "aligned"
    assert added.counts["empty_new"] == 5
    assert added.zh_created and added.snapshot_updated
    added_doc = ADAPTER.parse(state["zh_root"] / ADDED_RELATIVE,
                              {"relative_path": ADDED_RELATIVE})
    assert len(added_doc.entries) == 5
    assert all(entry.value == "" for entry in added_doc.entries)

    # 整文件删除：真实 zh 全部旧译文完整进报告，zh 文件字节不动。
    removed = _records(report, REMOVED_RELATIVE)
    removed_zh_before = (state["zh_root"] / REMOVED_RELATIVE).read_bytes()
    removed_doc = ADAPTER.parse(state["zh_root"] / REMOVED_RELATIVE,
                                {"relative_path": REMOVED_RELATIVE})
    assert removed.snapshot_removed and not removed.zh_written
    assert removed.counts["mismatch"] == len(removed_doc.entries)
    zh_values_in_report = {item["translation"] for item in removed.mismatch_entries}
    assert all(entry.value in zh_values_in_report for entry in removed_doc.entries)
    assert (state["zh_root"] / REMOVED_RELATIVE).read_bytes() == removed_zh_before

    # zh 树（changed 文件）：结构镜像新源，重排/沿用/空槽全部到位。
    new_doc = ADAPTER.parse(state["new_root"] / "data" / JOBS_RELATIVE,
                            {"relative_path": JOBS_RELATIVE})
    zh_doc = ADAPTER.parse(state["zh_root"] / JOBS_RELATIVE,
                           {"relative_path": JOBS_RELATIVE})
    assert {entry.key for entry in zh_doc.entries} == {entry.key for entry in new_doc.entries}
    zh_by_key = {entry.key: entry for entry in zh_doc.entries}
    # ① 沿用：未变条目 zh 逐字节同值（Return 块整行字节不变）。
    assert zh_by_key[key_return_name].value == old_zh_by_key[key_return_name].value
    with (state["zh_root"] / JOBS_RELATIVE).open("r", encoding="utf-8", newline="") as handle:
        zh_lines = handle.read().splitlines()
    assert "\tname `从地球日返程`" in zh_lines
    # ③ moved：新 key 上是旧条目的译文。
    moved_name_key = moved["name"]["to_key"]
    assert zh_by_key[moved_name_key].value == ZH_EARTH_DAY_NAME
    # ② changed：译文沿用在新 key（key 未变）。
    assert zh_by_key[key_tycho_name].value == ZH_TYCHO_NAME
    # ④ 失配：zh 树不再保留旧译文的任何副本（唯一副本在报告 JSON）。
    zh_text = (state["zh_root"] / JOBS_RELATIVE).read_text(encoding="utf-8")
    assert ZH_TYCHO_BLOCKED not in zh_text
    # ⑤ 新增：空词槽。
    clearance = _key_of_value(
        ADAPTER.parse(state["new_root"] / "data" / JOBS_RELATIVE,
                      {"relative_path": JOBS_RELATIVE}),
        CLEARANCE_BLOODSEA[len("\tclearance `"):-len("`")])
    assert zh_by_key[clearance].value == ""

    # 源快照替换为新版本文件（逐字节）。
    assert sha256_file(state["old_root"] / "data" / JOBS_RELATIVE) == \
        sha256_file(state["new_root"] / "data" / JOBS_RELATIVE)
    assert (state["old_root"] / "data" / ADDED_RELATIVE).read_bytes() == \
        (state["new_root"] / "data" / ADDED_RELATIVE).read_bytes()
    assert not (state["old_root"] / "data" / REMOVED_RELATIVE).exists()

    # manifest/哈希：changed/added 记录指向新版本哈希，removed 记录移除。
    manifest = json.loads((state["zh_root"] / MANIFEST).read_text(encoding="utf-8"))
    assert manifest["files"][JOBS_RELATIVE]["source_hash"] == \
        sha256_file(state["new_root"] / "data" / JOBS_RELATIVE)
    assert manifest["files"][ADDED_RELATIVE]["source_hash"] == \
        sha256_file(state["new_root"] / "data" / ADDED_RELATIVE)
    assert REMOVED_RELATIVE not in manifest["files"]
    assert UNCHANGED_RELATIVE in manifest["files"]
    assert manifest["files"][JOBS_RELATIVE]["language"] == "zh-CN"
    # source_path 保持 M3 导入管线的 "data/<relative>" 形态（proofreading
    # _binding 依赖它定位冻结源文件）。
    assert manifest["files"][JOBS_RELATIVE]["source_path"] == f"data/{JOBS_RELATIVE}"
    assert manifest["files"][ADDED_RELATIVE]["source_path"] == f"data/{ADDED_RELATIVE}"

    # source state：changed 条目记旧原文（es.source_changed 触发点），
    # moved 条目记新原文（文本相同），空槽记新原文；未变/删除文件不记录。
    state_payload = load_source_state(state["old_root"])
    files_state = state_payload["files"]
    assert files_state[JOBS_RELATIVE][key_tycho_name] == "Shipment to <planet>"
    assert files_state[JOBS_RELATIVE][moved_name_key] == "Earth Day celebration"
    assert files_state[JOBS_RELATIVE][clearance] == \
        CLEARANCE_BLOODSEA[len("\tclearance `"):-len("`")]
    assert UNCHANGED_RELATIVE not in files_state
    assert REMOVED_RELATIVE not in files_state
    assert files_state[ADDED_RELATIVE]


def test_new_source_hash_recorded_in_report(tmp_path):
    state = _make_trees(tmp_path)
    report = SERVICE.align_tree(state["project"], state["new_root"])
    assert report.snapshot_sha256[JOBS_RELATIVE] == \
        sha256_file(state["new_root"] / "data" / JOBS_RELATIVE)
    assert report.snapshot_sha256[ADDED_RELATIVE] == \
        sha256_file(state["new_root"] / "data" / ADDED_RELATIVE)
    assert report.snapshot_sha256[UNCHANGED_RELATIVE] == \
        sha256_file(state["old_root"] / "data" / UNCHANGED_RELATIVE)
    # 版本元数据：旧快照哈希同样留痕（删除文件可追溯；快照文件已被移除，
    # 哈希对真实源文件断言——fixture 为其逐字节复制）。
    assert report.previous_snapshot_sha256[REMOVED_RELATIVE] == \
        sha256_file(REAL_DATA / REMOVED_RELATIVE)
    assert REMOVED_RELATIVE not in report.snapshot_sha256


# ---------------------------------------------------------------------------
# 未变更文件零写入
# ---------------------------------------------------------------------------
def test_unchanged_files_are_never_written(tmp_path):
    state = _make_trees(tmp_path)
    zh_before = sha256_file(state["zh_root"] / UNCHANGED_RELATIVE)
    source_before = sha256_file(state["old_root"] / "data" / UNCHANGED_RELATIVE)
    manifest_before = (state["zh_root"] / MANIFEST).read_bytes()

    report = SERVICE.align_tree(state["project"], state["new_root"])

    assert sha256_file(state["zh_root"] / UNCHANGED_RELATIVE) == zh_before
    assert sha256_file(state["old_root"] / "data" / UNCHANGED_RELATIVE) == source_before
    unchanged_manifest = json.loads((state["zh_root"] / MANIFEST).read_text(encoding="utf-8"))
    # 未变文件的 manifest 记录保持原样（source_hash 仍是同一哈希）。
    assert unchanged_manifest["files"][UNCHANGED_RELATIVE]["source_hash"] == source_before
    aligned_files = {item.file_name for item in report.files if item.status == "aligned"}
    assert UNCHANGED_RELATIVE in aligned_files


# ---------------------------------------------------------------------------
# 对齐后复扫：es.source_changed / 疑似漏译挂进审阅链路
# ---------------------------------------------------------------------------
def test_rescan_after_align_flags_source_changed_and_missing(tmp_path):
    state = _make_trees(tmp_path)
    SERVICE.align_tree(state["project"], state["new_root"])
    new_doc = ADAPTER.parse(state["new_root"] / "data" / JOBS_RELATIVE,
                            {"relative_path": JOBS_RELATIVE})
    key_tycho_name = _key_of_value(new_doc, "Shipment to Tycho Crater Shipyards")
    key_clearance = _key_of_value(
        new_doc, CLEARANCE_BLOODSEA[len("\tclearance `"):-len("`")])

    report = EndlessSkyScanService().scan(state["project"])

    records = _sidecar_records(state["project"])
    changed = [item for item in records if item["error_code"] == "es.source_changed"]
    assert len(changed) == 1 and changed[0]["key"] == key_tycho_name
    assert changed[0]["details_params"]["previousSource"] == "Shipment to <planet>"
    missing = [item for item in records
               if item["error_code"] == "es.suspected_missing_translation"]
    assert {item["key"] for item in missing} == {key_clearance}
    # 沿用译文与新原文的变量不再匹配：占位符告警照常落盘进审校。
    added = [item for item in records if item["error_code"] == "es.placeholder_added"]
    assert {item["key"] for item in added} == {key_tycho_name}
    # 二次扫描幂等：同一观察不新增记录。
    before = (_sidecar_records(state["project"]),
              (Path(state["project"]["source_path"]) / ".remis_errors.json").read_bytes())
    EndlessSkyScanService().scan(state["project"])
    after = (_sidecar_records(state["project"]),
             (Path(state["project"]["source_path"]) / ".remis_errors.json").read_bytes())
    assert before == after


# ---------------------------------------------------------------------------
# 幂等：二次对齐零写入；失配记录持续留存
# ---------------------------------------------------------------------------
def test_second_align_writes_nothing_and_keeps_mismatch_history(tmp_path):
    state = _make_trees(tmp_path)
    report_path = tmp_path / "align-report.json"
    first = SERVICE.align_tree(state["project"], state["new_root"],
                               report_path=report_path)
    assert first.mismatch_records

    project_before = hash_translation_tree(state["old_root"])
    upstream_before = hash_translation_tree(state["new_root"])
    manifest_before = (state["zh_root"] / MANIFEST).read_bytes()
    state_before = (state["old_root"] / SOURCE_STATE_FILENAME).read_bytes()

    second = SERVICE.align_tree(state["project"], state["new_root"],
                                report_path=report_path)

    # 零写入：项目树（含 zh_cn）、上游树、manifest、source state 全部字节不变。
    assert hash_translation_tree(state["old_root"]) == project_before
    assert hash_translation_tree(state["new_root"]) == upstream_before
    assert (state["zh_root"] / MANIFEST).read_bytes() == manifest_before
    assert (state["old_root"] / SOURCE_STATE_FILENAME).read_bytes() == state_before
    assert second.writes == {"zh_files_written": [], "snapshot_files_updated": [],
                             "snapshot_files_removed": [],
                             "manifest_updated": False, "source_state_updated": False}
    assert set(second.entry_counts.values()) == {0}

    # 失配记录不因重跑丢失：本轮 mismatch 为空，历史完整保留旧译文全文。
    assert second.mismatch_records == []
    history_keys = {(item["file_name"], item["key"]) for item in second.mismatch_history}
    assert all((item["file_name"], item["key"]) in history_keys
               for item in first.mismatch_records)
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert any(item["translation"] == ZH_TYCHO_BLOCKED
               for item in payload["mismatch_history"])

    # 第三次运行报告逐字节稳定（报告本身也不再重写）。
    report_after_second = report_path.read_bytes()
    SERVICE.align_tree(state["project"], state["new_root"], report_path=report_path)
    assert report_path.read_bytes() == report_after_second


# ---------------------------------------------------------------------------
# 静默丢译防线：无法安放的 zh 译文值完整进报告（mismatch 通道）
# ---------------------------------------------------------------------------
def test_orphan_zh_value_is_recorded_in_the_report(tmp_path):
    state = _make_trees(tmp_path)
    # zh 树多出一条已译孤儿条目：键既不在登记快照也不在新树。
    with (state["zh_root"] / JOBS_RELATIVE).open("a", encoding="utf-8", newline="") as handle:
        handle.write('\tname "ORPHAN_CN"\r\n')
    report = SERVICE.align_tree(state["project"], state["new_root"],
                                report_path=tmp_path / "align-report.json")

    job = _job_file(report)
    orphans = [item for item in job.mismatch_entries
               if item.get("reason") == "orphan_zh_entry"]
    assert len(orphans) == 1
    assert orphans[0]["key"].endswith("name:1")
    assert orphans[0]["translation"] == "ORPHAN_CN"
    assert orphans[0]["source_text"] is None
    assert job.counts["mismatch"] == 2  # Tycho blocked + 孤儿值
    # 报告 JSON（唯一持久副本）留有全文，不再无副本消失。
    payload = json.loads((tmp_path / "align-report.json").read_text(encoding="utf-8"))
    assert any(item["translation"] == "ORPHAN_CN"
               for item in payload["mismatch_records"])


def test_crash_drift_rerun_keeps_lost_values_in_the_report(tmp_path, monkeypatch):
    import scripts.core.services.endless_sky_align_service as align_module

    state = _make_trees(tmp_path)

    def boom(src, dst):
        raise OSError("simulated crash between zh write and snapshot copy")

    # 崩溃窗口：zh 先落盘、快照 copyfile 失败 → zh=新结构/快照=旧结构漂移。
    monkeypatch.setattr(align_module.shutil, "copyfile", boom)
    crashed = SERVICE.align_tree(state["project"], state["new_root"])
    assert _job_file(crashed).status == "failed"
    monkeypatch.undo()

    # 漂移态重跑：zh 键在新树而快照无，三个重排位点的译文值无法安全重绑
    # → 完整进报告（reason 标记）而非静默清空；沿用位点不受影响。
    new_doc = ADAPTER.parse(state["new_root"] / "data" / JOBS_RELATIVE,
                            {"relative_path": JOBS_RELATIVE})
    new_keys = {entry.key for entry in new_doc.entries}
    rerun = SERVICE.align_tree(state["project"], state["new_root"],
                               report_path=tmp_path / "align-report.json")
    lost = {item["translation"]: item for item in rerun.mismatch_records
            if item.get("reason") == "zh_value_not_carried"}
    assert set(lost) == {ZH_EARTH_DAY_NAME, ZH_EARTH_DAY_DESC, ZH_EARTH_DAY_BLOCKED}
    assert all(item["key"] in new_keys for item in lost.values())
    payload = json.loads((tmp_path / "align-report.json").read_text(encoding="utf-8"))
    assert set(lost).issubset(
        {item["translation"] for item in payload["mismatch_records"]})


# ---------------------------------------------------------------------------
# 诚实失败：新版本不可解析 / 新增文件的 zh 冲突
# ---------------------------------------------------------------------------
def test_unparseable_new_version_fails_file_without_writes(tmp_path):
    state = _make_trees(tmp_path)
    # 新版 jobs 含非法 UTF-8：可哈希、不可解析 → 该文件对齐失败且零写入。
    (state["new_root"] / "data" / JOBS_RELATIVE).write_bytes(
        b'mission "To Earth Day celebration [0]"\r\n\tname "Al\xffpha"\r\n')
    zh_before = (state["zh_root"] / JOBS_RELATIVE).read_bytes()
    snapshot_before = (state["old_root"] / "data" / JOBS_RELATIVE).read_bytes()

    report = SERVICE.align_tree(state["project"], state["new_root"])

    jobs = _job_file(report)
    assert jobs.status == "failed"
    assert "utf-8" in jobs.error.lower()
    assert (state["zh_root"] / JOBS_RELATIVE).read_bytes() == zh_before
    assert (state["old_root"] / "data" / JOBS_RELATIVE).read_bytes() == snapshot_before
    # 该文件的 provenance 不被半写：manifest 仍记旧哈希，state 无该文件条目
    # （其余文件照常对齐，manifest/state 的整体变化不属于本文件）。
    manifest = json.loads((state["zh_root"] / MANIFEST).read_text(encoding="utf-8"))
    assert manifest["files"][JOBS_RELATIVE]["source_hash"] == \
        sha256_file(state["old_root"] / "data" / JOBS_RELATIVE)
    state_payload = load_source_state(state["old_root"])
    assert JOBS_RELATIVE not in state_payload["files"]


def test_added_file_with_existing_translation_is_a_conflict(tmp_path):
    state = _make_trees(tmp_path)
    # zh 树已有同名文件而快照没有：绝不覆盖既有译文。
    zh_path = _write(state["zh_root"] / ADDED_RELATIVE,
                     'phrase "冲突"\r\n\tword "已有译文"\r\n')
    before = zh_path.read_bytes()

    report = SERVICE.align_tree(state["project"], state["new_root"])

    added = _records(report, ADDED_RELATIVE)
    assert added.status == "conflict"
    assert zh_path.read_bytes() == before
    manifest = json.loads((state["zh_root"] / MANIFEST).read_text(encoding="utf-8"))
    assert ADDED_RELATIVE not in manifest["files"]
    assert not (state["old_root"] / "data" / ADDED_RELATIVE).exists()


def test_align_refuses_mismatched_manifest_game(tmp_path):
    state = _make_trees(tmp_path)
    manifest_path = state["zh_root"] / MANIFEST
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["game_id"] = "other_game"
    _write(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    jobs_before = (state["zh_root"] / JOBS_RELATIVE).read_bytes()

    with pytest.raises(Exception) as excinfo:
        SERVICE.align_tree(state["project"], state["new_root"])
    assert "game" in str(excinfo.value)
    assert (state["zh_root"] / JOBS_RELATIVE).read_bytes() == jobs_before


# ---------------------------------------------------------------------------
# 审阅队列闭环：真实导入管线 + 对齐 + 保存后 es.source_changed 消除
# ---------------------------------------------------------------------------
REAL_PAIR = ["substitutions.txt"]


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
        old_async_engine.dispose()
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


async def test_save_revision_clears_source_changed_review_item(
        manager, archive, tmp_path):
    """对齐 → 复扫报 es.source_changed → 保存修订 → 状态刷新 → 告警消除。"""
    from scripts.core.services.endless_sky_agent_service import EndlessSkyAgentService
    from scripts.core.services.endless_sky_import_service import EndlessSkyImportService
    from scripts.core.services.proofreading_service import ProofreadingService

    assert ES_TRANSLATION_ROOT.is_dir(), "es_translation/ must exist beside Remis/"
    data_root = tmp_path / "es_input" / "data"
    zh_root_input = tmp_path / "es_input" / "zh_cn"
    for source_root, target_root in ((REAL_DATA, data_root), (REAL_ZH, zh_root_input)):
        source = source_root / PurePosixPath(REAL_PAIR[0])
        target = target_root / PurePosixPath(REAL_PAIR[0])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)

    from scripts.core.services.translation_archive_service import TranslationArchiveService

    imported = await EndlessSkyImportService(
        manager, archive_service=TranslationArchiveService(am=archive)).import_existing(
        english_data_dir=data_root, chinese_tree_dir=zh_root_input,
        workspace_root=tmp_path / "workspace")
    tree_root = Path(imported["tree_root"])
    zh_root = tree_root / "zh_cn"
    project = {
        "project_id": imported["project_id"],
        "source_path": str(tree_root),
        "translation_dirs": [str(zh_root)],
        "game_id": GAME_ID,
        "source_language": "en",
    }

    # 上游新版本：唯一译文条目的原文变更（"Earth" → "Terra"）。
    new_root = tmp_path / "upstream"
    (new_root / "data").mkdir(parents=True)
    new_text = (REAL_DATA / REAL_PAIR[0]).read_text(encoding="utf-8").replace(
        '"<home planet>" "Earth"', '"<home planet>" "Terra"')
    assert new_text != (REAL_DATA / REAL_PAIR[0]).read_text(encoding="utf-8")
    _write(new_root / "data" / REAL_PAIR[0], new_text)

    report = SERVICE.align_tree(project, new_root)
    jobs = _records(report, REAL_PAIR[0])
    assert jobs.counts["changed"] == 1 and jobs.counts["carried"] == 3

    scan = EndlessSkyScanService()
    scan.scan(project)
    records = _sidecar_records(project)
    changed = [item for item in records if item["error_code"] == "es.source_changed"]
    assert len(changed) == 1
    issue_key = changed[0]["key"]

    # 保存修订：走真实 proofreading 保存链路（archive + 版本 + 局部复扫）。
    files = await manager.get_project_files(imported["project_id"])
    translation = next(item for item in files if item.get("file_type") == "translation")
    zh_path = Path(translation["file_path"])
    base_revision = hashlib.sha256(zh_path.read_bytes()).hexdigest()
    agent = EndlessSkyAgentService(ProofreadingService(
        project_manager=manager, archive_manager=archive))
    result = await agent.save_revision(
        imported["project_id"], translation["file_id"],
        [{"key": issue_key, "translation": "特拉"}], base_revision,
        config_revision=(await agent.entry_context(imported["project_id"], translation["file_id"], issue_key))["config_revision"],
        source_revision=hashlib.sha256((tree_root / "data" / REAL_PAIR[0]).read_bytes()).hexdigest())
    assert result["status"] == "success", result

    # 保存后：provenance 刷新为新原文，局部复扫已把 es.source_changed 清出队列。
    state_payload = load_source_state(tree_root)
    assert state_payload["files"][REAL_PAIR[0]][issue_key] == "Terra"
    rescan_records = _sidecar_records(project)
    assert not [item for item in rescan_records
                if item["error_code"] == "es.source_changed"
                and item["key"] == issue_key]
    assert "特拉" in zh_path.read_text(encoding="utf-8")
