"""Endless Sky version change detection tests (M5 step ①, review §3.3).

Covers the diff-only contract of ``endless_sky_version_service`` on tmp
fixtures built from real Endless Sky data material (no HTTP routes, no
model/provider, no database, nothing written anywhere):

- fixture material is verbatim from the read-only ``es_translation/data``
  tree — every real-sourced line constant is asserted, by file and line
  number, to equal the real file's line (``test_fixture_material_is_verbatim_
  from_real_files``); synthetic constants exist only as the mutations under
  test (reorder / text change / entry add / entry remove / whole-file
  add+remove);
- the three file lists (changed / added / removed) plus the unchanged and
  failed sets are correct (per relative path sha256 against the registered
  snapshot);
- the four key-aligned entry classifications (unchanged / text_changed /
  added / removed) are exact for the changed file, including the §3.3
  reorder effect: shifted ordinal keys surface as remove+add pairs of
  identical text, ready for explicit re-binding in alignment step ②;
- wholly added/removed files classify all their parsed entries one-sided;
- version metadata (old/new hashes, snapshot registration data, file
  counts, aggregated entry classification counts) is recorded;
- re-running the diff is idempotent (byte-identical serialized report) and
  touches nothing (project data tree *and* zh tree byte-identical before/
  after both runs);
- a changed file whose new version cannot be decoded reports the real error
  and no invented entries.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.services.endless_sky_import_service import (
    hash_translation_tree,
    sha256_file,
)
from scripts.core.services.endless_sky_version_service import (
    ENTRY_ADDED,
    ENTRY_REMOVED,
    ENTRY_TEXT_CHANGED,
    ENTRY_UNCHANGED,
    EndlessSkyVersionService,
)

ES_TRANSLATION_ROOT = Path(__file__).resolve().parents[4] / "es_translation"
REAL_DATA = ES_TRANSLATION_ROOT / "data"
ADAPTER = EndlessSkyAdapter()

# Fixture relative paths (the changed/added paths reuse the real file names
# the material was taken from).
JOBS_RELATIVE = "human/near earth jobs.txt"
UNCHANGED_RELATIVE = "substitutions.txt"
REMOVED_RELATIVE = "wanderer/wanderers.txt"
ADDED_RELATIVE = "human/hails.txt"
HAILS_PREFIX_LINES = 22  # real file lines 1-22: GPL header + first phrase block

# ---------------------------------------------------------------------------
# Real material, verbatim (provenance asserted line-exactly below).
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

# The only synthetic line: the text-change mutation under test.
TYCHO_NAME_CHANGED = '\tname "Shipment to Tycho Crater Shipyards"'


# ---------------------------------------------------------------------------
# Fixture texts (real ES files use CRLF line endings).
# ---------------------------------------------------------------------------
def _old_jobs_text() -> str:
    """Registered snapshot version: three real-material mission blocks.

    Line map: 1-4 Earth Day block, 6-8 Tycho block, 10-12 Return block.
    """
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
    """Mutated upstream version — exactly four mutations, all in one file:

    - reorder: the Earth Day ``blocked`` line moves before ``name``
      (shifts the ordinal node paths of all three Earth Day fields);
    - text change: the Tycho ``name`` token text is edited;
    - entry added: a ``clearance`` line in the Tycho block;
    - entry removed: the Tycho ``blocked`` line is deleted.
    The Return block is untouched so the changed file also exercises the
    ``unchanged`` entry classification.
    """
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


# ---------------------------------------------------------------------------
# Expected keys (relative::node_path::role:index, per the adapter).
# ---------------------------------------------------------------------------
KEY_EARTH_DAY_NAME = f"{JOBS_RELATIVE}::/0/0::name:1"
KEY_EARTH_DAY_DESC = f"{JOBS_RELATIVE}::/0/1::description:1"
KEY_EARTH_DAY_BLOCKED = f"{JOBS_RELATIVE}::/0/2::blocked_message:1"
KEY_TYCHO_NAME = f"{JOBS_RELATIVE}::/1/0::name:1"
KEY_TYCHO_BLOCKED = f"{JOBS_RELATIVE}::/1/1::blocked_message:1"
KEY_TYCHO_CLEARANCE = f"{JOBS_RELATIVE}::/1/1::clearance_message:1"
KEY_RETURN_NAME = f"{JOBS_RELATIVE}::/2/0::name:1"
KEY_RETURN_DESC = f"{JOBS_RELATIVE}::/2/1::description:1"
# Reorder-shifted Earth Day keys in the new tree.
KEY_BLOCKED_SHIFTED = f"{JOBS_RELATIVE}::/0/0::blocked_message:1"
KEY_NAME_SHIFTED = f"{JOBS_RELATIVE}::/0/1::name:1"
KEY_DESC_SHIFTED = f"{JOBS_RELATIVE}::/0/2::description:1"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    return path


def _real_hails_prefix() -> str:
    """Verbatim byte prefix of the real hails file (GPL header + 1st block)."""
    with (REAL_DATA / ADDED_RELATIVE).open("r", encoding="utf-8", newline="") as handle:
        return "".join(handle.readlines()[:HAILS_PREFIX_LINES])


def _make_trees(tmp_path: Path) -> dict:
    """Registered snapshot tree + new upstream tree from real ES material."""
    old_root = tmp_path / "registered"
    new_root = tmp_path / "upstream"
    # 整文件未变：真实 substitutions.txt 原样字节复制进两棵树。
    (old_root / "data").mkdir(parents=True)
    (new_root / "data" / "human").mkdir(parents=True)
    shutil.copyfile(REAL_DATA / UNCHANGED_RELATIVE, old_root / "data" / UNCHANGED_RELATIVE)
    shutil.copyfile(REAL_DATA / UNCHANGED_RELATIVE, new_root / "data" / UNCHANGED_RELATIVE)
    # 整文件删除：真实 wanderer/wanderers.txt 只存在于登记快照。
    (old_root / "data" / "wanderer").mkdir()
    shutil.copyfile(REAL_DATA / REMOVED_RELATIVE, old_root / "data" / REMOVED_RELATIVE)
    # 整文件新增：真实 hails.txt 的逐字节前缀只存在于新树。
    _write(new_root / "data" / ADDED_RELATIVE, _real_hails_prefix())
    # 变更文件：真实材料拼装的旧版 + 四处变异的新版。
    _write(old_root / "data" / JOBS_RELATIVE, _old_jobs_text())
    _write(new_root / "data" / JOBS_RELATIVE, _new_jobs_text())
    # zh 译文树：登记在 translation_dirs 下；diff 绝不能碰它。
    _write(old_root / "zh_cn" / JOBS_RELATIVE,
           'mission "Placeholder"\r\n\tname "占位"\r\n')
    project = {
        "project_id": "proj-es-version",
        "source_path": str(old_root),
        "translation_dirs": [str(old_root / "zh_cn")],
        "game_id": "endless_sky",
        "source_language": "en",
    }
    return {"old_root": old_root, "new_root": new_root, "project": project}


def _canonical(report) -> str:
    return json.dumps(report.as_dict(), ensure_ascii=False, sort_keys=True)


def _file_diff(report, relative: str):
    return next(item for item in report.files if item.file_name == relative)


def _wanderer_entry_count(old_root: Path) -> int:
    document = ADAPTER.parse(old_root / "data" / REMOVED_RELATIVE,
                             {"relative_path": REMOVED_RELATIVE})
    return len(document.entries)


# ---------------------------------------------------------------------------
# Fixture provenance
# ---------------------------------------------------------------------------
def test_fixture_material_is_verbatim_from_real_files():
    """Every real-sourced fixture line equals the real file's line exactly."""
    for relative, line_number, expected in VERBATIM_SOURCES:
        with (REAL_DATA / relative).open("r", encoding="utf-8", newline="") as handle:
            lines = handle.readlines()
        assert lines[line_number - 1].rstrip("\r\n") == expected, (
            f"{relative}:{line_number} drifted from the fixture constant")


def test_real_trees_unchanged_by_fixture_setup(tmp_path):
    """es_translation stays byte-identical — the fixtures only ever read it."""
    before = hash_translation_tree(ES_TRANSLATION_ROOT)
    state = _make_trees(tmp_path)
    EndlessSkyVersionService().diff_source_tree(state["project"], state["new_root"])
    assert hash_translation_tree(ES_TRANSLATION_ROOT) == before


# ---------------------------------------------------------------------------
# File-level diff
# ---------------------------------------------------------------------------
def test_file_lists_changed_added_removed_unchanged(tmp_path):
    state = _make_trees(tmp_path)
    report = EndlessSkyVersionService().diff_source_tree(
        state["project"], state["new_root"])
    assert report.changed_files == [JOBS_RELATIVE]
    assert report.added_files == [ADDED_RELATIVE]
    assert report.removed_files == [REMOVED_RELATIVE]
    assert report.unchanged_files == [UNCHANGED_RELATIVE]
    assert report.failed_files == []
    assert len(report.files) == 4


def test_service_validates_project_and_new_root(tmp_path):
    state = _make_trees(tmp_path)
    service = EndlessSkyVersionService()
    with pytest.raises(ValueError):
        service.diff_source_tree({"source_path": state["old_root"]},
                                 state["new_root"])
    with pytest.raises(ValueError):
        service.diff_source_tree(state["project"], tmp_path / "missing-tree")
    with pytest.raises(ValueError):
        service.diff_source_tree({"project_id": "p", "source_path": "missing"},
                                 state["new_root"])


# ---------------------------------------------------------------------------
# Entry-level diff (changed file)
# ---------------------------------------------------------------------------
def test_entry_classification_for_changed_file(tmp_path):
    state = _make_trees(tmp_path)
    report = EndlessSkyVersionService().diff_source_tree(
        state["project"], state["new_root"])
    diff = _file_diff(report, JOBS_RELATIVE)
    assert diff.status == "changed"
    assert diff.entry_counts == {
        ENTRY_UNCHANGED: 2,
        ENTRY_TEXT_CHANGED: 1,
        ENTRY_ADDED: 4,
        ENTRY_REMOVED: 4,
    }
    by_key = {item.key: item for item in diff.entries}

    # 未变：key 同且原文同（Return 块整体未动）。
    assert by_key[KEY_RETURN_NAME].classification == ENTRY_UNCHANGED
    assert by_key[KEY_RETURN_NAME].old_value == "Return from Earth Day"
    assert by_key[KEY_RETURN_NAME].new_value == "Return from Earth Day"
    assert by_key[KEY_RETURN_DESC].classification == ENTRY_UNCHANGED

    # 文本变更：key 同、原文变（合成变异行）。
    changed = by_key[KEY_TYCHO_NAME]
    assert changed.classification == ENTRY_TEXT_CHANGED
    assert changed.old_value == "Shipment to <planet>"
    assert changed.new_value == "Shipment to Tycho Crater Shipyards"
    assert changed.old_line_number == 7
    assert changed.new_line_number == 7

    # 新增：仅新源有——真正的 clearance 新条目 + 重排移位后的三个既有条目。
    added = {item.key for item in diff.entries if item.classification == ENTRY_ADDED}
    assert added == {KEY_TYCHO_CLEARANCE, KEY_BLOCKED_SHIFTED,
                     KEY_NAME_SHIFTED, KEY_DESC_SHIFTED}
    assert by_key[KEY_TYCHO_CLEARANCE].new_value == (
        "You talk to the closest thing that Bloodsea has to a spaceport "
        "traffic controller, and they agree to let you land.")
    assert by_key[KEY_TYCHO_CLEARANCE].old_value is None
    assert by_key[KEY_TYCHO_CLEARANCE].new_line_number == 8

    # 移除：仅旧源有——真正被删除的 blocked 条目 + 重排移位后的三个既有条目。
    removed = {item.key for item in diff.entries if item.classification == ENTRY_REMOVED}
    assert removed == {KEY_TYCHO_BLOCKED, KEY_EARTH_DAY_NAME,
                       KEY_EARTH_DAY_DESC, KEY_EARTH_DAY_BLOCKED}
    assert by_key[KEY_TYCHO_BLOCKED].old_value == (
        "You have reached <origin>, but you need <capacity> in order to take "
        "on Katya's mission for the Free Worlds. Return here when you have "
        "the required space free.")
    assert by_key[KEY_TYCHO_BLOCKED].new_value is None
    assert by_key[KEY_TYCHO_BLOCKED].old_line_number == 8

    # §3.3 重排效应：序号式 node_path 移位使三个未改文本的条目成对出现为
    # 移除+新增，旧值/新值完全相同——对齐批次②按此显式重绑。
    assert by_key[KEY_EARTH_DAY_NAME].old_value == "Earth Day celebration"
    assert by_key[KEY_NAME_SHIFTED].new_value == "Earth Day celebration"
    assert by_key[KEY_EARTH_DAY_BLOCKED].old_value == (
        "You need bunks for both Katya and Eyes in order to continue this mission.")
    assert by_key[KEY_BLOCKED_SHIFTED].new_value == (
        "You need bunks for both Katya and Eyes in order to continue this mission.")
    assert by_key[KEY_EARTH_DAY_DESC].old_value == by_key[KEY_DESC_SHIFTED].new_value


# ---------------------------------------------------------------------------
# Entry-level diff (wholly added / removed files)
# ---------------------------------------------------------------------------
def test_added_and_removed_file_entries_classified_one_sided(tmp_path):
    state = _make_trees(tmp_path)
    report = EndlessSkyVersionService().diff_source_tree(
        state["project"], state["new_root"])

    added = _file_diff(report, ADDED_RELATIVE)
    assert added.status == "added"
    assert added.old_sha256 == ""
    assert all(item.classification == ENTRY_ADDED for item in added.entries)
    assert len(added.entries) == 5  # 真实 hails.txt 前缀：2+3 个 phrase word 选项
    first = next(item for item in added.entries
                 if item.key == f"{ADDED_RELATIVE}::/0/0/0::phrase_word:0")
    assert first.new_value == "It is too late: "
    assert first.old_value is None
    assert first.new_line_number == 17  # 物理行号（含 GPL 头与空行）

    removed = _file_diff(report, REMOVED_RELATIVE)
    assert removed.status == "removed"
    assert removed.new_sha256 == ""
    assert all(item.classification == ENTRY_REMOVED for item in removed.entries)
    expected_keys = {entry.key for entry in ADAPTER.parse(
        state["old_root"] / "data" / REMOVED_RELATIVE,
        {"relative_path": REMOVED_RELATIVE}).entries}
    assert {item.key for item in removed.entries} == expected_keys
    assert removed.entries  # 非空：真实文件解析出的全部条目都算移除
    # 空串是合法值（空词槽），用 is not None 判断“旧值存在”。
    assert all(item.new_value is None and item.old_value is not None
               for item in removed.entries)


# ---------------------------------------------------------------------------
# Version metadata
# ---------------------------------------------------------------------------
def test_version_metadata_counts_hashes_and_snapshot(tmp_path):
    state = _make_trees(tmp_path)
    report = EndlessSkyVersionService().diff_source_tree(
        state["project"], state["new_root"])
    wanderer_entries = _wanderer_entry_count(state["old_root"])

    assert report.file_counts == {
        "unchanged": 1, "changed": 1, "added": 1, "removed": 1, "failed": 0,
        "old_total": 3, "new_total": 3,
    }
    assert report.entry_counts == {
        ENTRY_UNCHANGED: 2,
        ENTRY_TEXT_CHANGED: 1,
        ENTRY_ADDED: 4 + 5,
        ENTRY_REMOVED: 4 + wanderer_entries,
    }

    jobs = _file_diff(report, JOBS_RELATIVE)
    assert jobs.old_sha256 == sha256_file(state["old_root"] / "data" / JOBS_RELATIVE)
    assert jobs.new_sha256 == sha256_file(state["new_root"] / "data" / JOBS_RELATIVE)
    assert jobs.old_sha256 != jobs.new_sha256

    assert Path(report.old_snapshot["root"]).name == "data"
    assert Path(report.new_snapshot["root"]).name == "data"
    assert report.old_snapshot["file_count"] == 3
    assert report.new_snapshot["file_count"] == 3
    assert report.old_snapshot["sha256"] == {
        JOBS_RELATIVE: sha256_file(state["old_root"] / "data" / JOBS_RELATIVE),
        REMOVED_RELATIVE: sha256_file(state["old_root"] / "data" / REMOVED_RELATIVE),
        UNCHANGED_RELATIVE: sha256_file(state["old_root"] / "data" / UNCHANGED_RELATIVE),
    }
    assert report.new_snapshot["sha256"] == {
        ADDED_RELATIVE: sha256_file(state["new_root"] / "data" / ADDED_RELATIVE),
        JOBS_RELATIVE: sha256_file(state["new_root"] / "data" / JOBS_RELATIVE),
        UNCHANGED_RELATIVE: sha256_file(state["new_root"] / "data" / UNCHANGED_RELATIVE),
    }
    # 未变文件与删除/新增文件在两侧快照里的哈希保持可追溯。
    assert _file_diff(report, UNCHANGED_RELATIVE).old_sha256 == \
        _file_diff(report, UNCHANGED_RELATIVE).new_sha256
    assert _file_diff(report, REMOVED_RELATIVE).old_sha256 == \
        report.old_snapshot["sha256"][REMOVED_RELATIVE]
    assert _file_diff(report, ADDED_RELATIVE).new_sha256 == \
        report.new_snapshot["sha256"][ADDED_RELATIVE]


# ---------------------------------------------------------------------------
# Idempotence and zero writes
# ---------------------------------------------------------------------------
def test_rerun_is_idempotent_and_touches_nothing(tmp_path):
    state = _make_trees(tmp_path)
    service = EndlessSkyVersionService()
    project_before = hash_translation_tree(state["old_root"])
    upstream_before = hash_translation_tree(state["new_root"])

    first = service.diff_source_tree(state["project"], state["new_root"])
    serialized_first = _canonical(first)
    second = service.diff_source_tree(state["project"], state["new_root"])

    assert _canonical(second) == serialized_first
    # 幂等且零写入：项目树（含 zh_cn）与新上游树逐文件字节不变，无新增文件。
    assert hash_translation_tree(state["old_root"]) == project_before
    assert hash_translation_tree(state["new_root"]) == upstream_before


# ---------------------------------------------------------------------------
# Honest failure surfacing
# ---------------------------------------------------------------------------
def test_unparseable_new_version_records_error_without_inventing_entries(tmp_path):
    old_root = tmp_path / "registered"
    new_root = tmp_path / "upstream"
    (old_root / "data" / "human").mkdir(parents=True)
    (new_root / "data" / "human").mkdir(parents=True)
    _write(old_root / "data" / "human/sample.txt",
           'mission "Sample"\r\n\tname "Sample"\r\n')
    # 新版是 ES 形状但含非法 UTF-8 字节：可哈希（字节级 changed）、不可解析。
    (new_root / "data" / "human/sample.txt").write_bytes(
        b'mission "Sample"\r\n\tname "Al\xffpha"\r\n')
    project = {"project_id": "proj-broken", "source_path": str(old_root)}
    report = EndlessSkyVersionService().diff_source_tree(project, new_root)

    assert report.changed_files == ["human/sample.txt"]
    assert report.failed_files == []  # 字节可读：不是 failed，而是 changed+error
    diff = _file_diff(report, "human/sample.txt")
    assert diff.status == "changed"
    assert diff.old_sha256 and diff.new_sha256 and diff.old_sha256 != diff.new_sha256
    assert "utf-8" in diff.error.lower()
    assert diff.entries == []
    assert diff.entry_counts == {ENTRY_UNCHANGED: 0, ENTRY_TEXT_CHANGED: 0,
                                 ENTRY_ADDED: 0, ENTRY_REMOVED: 0}
