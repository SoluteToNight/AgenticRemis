"""Pure per-file re-binding classification for the Endless Sky alignment.

``EndlessSkyAlignService.align_tree`` owns the write sequence; this module owns
the decision layer: for one source-tree change it computes the re-bound
translations, the provenance for each key, the entry outcome counts and the
full mismatch/changed/moved records.  Nothing here touches the disk for a
write, so a classification failure can never leave a half-aligned file behind.

Entry outcomes (the alignment's own vocabulary; the underlying M5-A four-way
key classification is reported alongside as ``diff_summary``):

- ``carried`` — key 同原文同 → 译文直接沿用;
- ``changed`` — key 同原文变 → 译文沿用 + ``es.source_changed``;
- ``moved`` — (field_role, 原文) 二次匹配 → 译文迁移到新 key;
- ``mismatch`` — 二次匹配失败 / zh 值无法安放 → 旧译文完整进报告 JSON;
- ``empty_new`` — 仅新源有 → 合法空词槽;
- ``zh_missing`` — key 同但 zh 树缺该条 → 空词槽（本就无译文可保）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.workflow_bridge import _manifest_text
from scripts.core.services.endless_sky_import_service import GAME_ID

DEFAULT_LANGUAGE = "zh-CN"

ENTRY_CARRIED = "carried"          # key 同原文同 → 译文直接沿用
ENTRY_CHANGED = "changed"          # key 同原文变 → 译文沿用 + es.source_changed
ENTRY_MOVED = "moved"              # (role, 原文) 二次匹配 → 译文迁移到新 key
ENTRY_MISMATCH = "mismatch"        # 二次匹配失败 / zh 值无法安放 → 旧译文完整进报告 JSON
ENTRY_EMPTY_NEW = "empty_new"      # 仅新源有 → 合法空词槽
ENTRY_ZH_MISSING = "zh_missing"    # key 同但 zh 树缺该条 → 空词槽（仅计数；本就无译文可保）

_ENTRY_OUTCOMES = (ENTRY_CARRIED, ENTRY_CHANGED, ENTRY_MOVED, ENTRY_MISMATCH,
                   ENTRY_EMPTY_NEW, ENTRY_ZH_MISSING)

_FILE_ALIGNED = "aligned"
_FILE_FAILED = "failed"
_FILE_CONFLICT = "conflict"


@dataclass
class FileAlignResult:
    """Per-file alignment outcome.

    ``counts`` aggregates this file's re-bind outcomes; ``changed_entries`` /
    ``moved_entries`` / ``mismatch_entries`` carry the full records (mismatch
    records include the complete old translation value — the durable copy).
    """

    file_name: str
    diff_status: str
    status: str = _FILE_ALIGNED
    error: str = ""
    counts: Dict[str, int] = field(default_factory=dict)
    changed_entries: List[Dict[str, Any]] = field(default_factory=list)
    moved_entries: List[Dict[str, Any]] = field(default_factory=list)
    mismatch_entries: List[Dict[str, Any]] = field(default_factory=list)
    zh_written: bool = False
    zh_created: bool = False
    snapshot_updated: bool = False
    snapshot_removed: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {
            "file_name": self.file_name,
            "diff_status": self.diff_status,
            "status": self.status,
            "error": self.error,
            "counts": dict(self.counts),
            "changed_entries": list(self.changed_entries),
            "moved_entries": list(self.moved_entries),
            "mismatch_entries": list(self.mismatch_entries),
            "zh_written": self.zh_written,
            "zh_created": self.zh_created,
            "snapshot_updated": self.snapshot_updated,
            "snapshot_removed": self.snapshot_removed,
        }


@dataclass
class _FileWritePlan:
    """Phase-2 write plan for one classified file (``align_tree`` owns writes).

    Classification is pure and the plan carries its result: a phase-2 write
    failure marks only that file failed and keeps the computed
    mismatch/changed/moved records on the result (the report keeps the
    durable mismatch copy), while the source state is persisted before the
    first destructive write (see ``align_tree``).
    """

    result: FileAlignResult
    record: Optional[Dict[str, Any]] = None   # manifest record (None → none)
    zh_path: Optional[Path] = None
    zh_current: Optional[str] = None          # current zh text (None → create)
    zh_text: Optional[str] = None
    zh_create: bool = False                   # True → unconditional atomic_write
    snapshot_source: Optional[Path] = None
    snapshot_target: Optional[Path] = None
    snapshot_remove: bool = False             # True → unlink snapshot_target


@dataclass
class _RebindState:
    """Mutable accumulator for one file's step ①②③④ classification."""

    counts: Dict[str, int] = field(
        default_factory=lambda: {outcome: 0 for outcome in _ENTRY_OUTCOMES})
    changed_entries: List[Dict[str, Any]] = field(default_factory=list)
    moved_entries: List[Dict[str, Any]] = field(default_factory=list)
    mismatch_entries: List[Dict[str, Any]] = field(default_factory=list)
    translations: Dict[str, str] = field(default_factory=dict)
    provenance: Dict[str, str] = field(default_factory=dict)
    consumed: set = field(default_factory=set)


class EndlessSkyFilePlanner:
    """Classify one changed/added/removed source file without writing anything."""

    def __init__(self, adapter: Optional[EndlessSkyAdapter] = None):
        self.adapter = adapter or EndlessSkyAdapter()

    # ------------------------------------------------------------------
    # Changed file
    # ------------------------------------------------------------------
    def plan_changed_file(self, relative: str, old_tree_root: Path,
                          new_tree_root: Path, zh_root: Path, tree_root: Path,
                          manifest: Mapping[str, Any]
                          ) -> Tuple[FileAlignResult, Dict[str, Any], Dict[str, str], _FileWritePlan]:
        """Classify one changed file's re-bind (pure; ``align_tree`` writes)."""
        old_path = old_tree_root / relative
        new_path = new_tree_root / relative
        zh_path = zh_root / relative
        old_text = self._read_text(old_path)
        new_text = self._read_text(new_path)
        zh_exists = zh_path.is_file()
        zh_text = self._read_text(zh_path) if zh_exists else None

        old_doc = self.adapter.parse_text(old_text, old_path, {"relative_path": relative})
        # The new document reuses the snapshot destination as its path: parse
        # never reads the file, and the manifest's ``source_path`` derivation
        # needs a path inside the project tree root (the M3 import pipeline
        # records ``data/<relative>``).
        new_doc = self.adapter.parse_text(
            new_text, old_path,
            {"relative_path": relative, "project_root": str(tree_root)})
        zh_doc = (self.adapter.parse_text(zh_text, zh_path, {"relative_path": relative})
                  if zh_exists else None)

        old_by_key = {entry.key: entry for entry in old_doc.entries}
        new_entries = list(new_doc.entries)
        new_keys = {entry.key for entry in new_entries}
        new_by_key = {entry.key: entry for entry in new_entries}
        zh_by_key = {entry.key: entry for entry in zh_doc.entries} if zh_doc else {}

        state = _RebindState()
        self._carry_same_key_entries(new_entries, old_by_key, zh_by_key, state)
        self._migrate_removed_keys(old_by_key, new_entries, new_keys, zh_by_key, state)
        self._record_lost_zh_values(new_by_key, new_keys, old_by_key, zh_by_key, state)
        self._count_new_slots(old_by_key, new_entries, state)

        language = self.language_for(manifest, relative)
        rendered = self.adapter.render(new_doc, state.translations, {"code": language})
        new_zh_text = rendered[relative]
        self.verify_rendered(new_doc, new_zh_text, state.translations)
        # Manifest record is computed before any write: it is pure over the
        # in-memory text and must not leave a half-aligned file behind.
        record = self.manifest_record(zh_root, new_doc, relative, new_zh_text, language)

        result = FileAlignResult(file_name=relative, diff_status="changed",
                                 counts=dict(state.counts),
                                 changed_entries=state.changed_entries,
                                 moved_entries=state.moved_entries,
                                 mismatch_entries=state.mismatch_entries)
        plan = _FileWritePlan(result=result, record=record,
                              zh_path=zh_path, zh_current=zh_text, zh_text=new_zh_text,
                              snapshot_source=new_path, snapshot_target=old_path)
        return result, record, state.provenance, plan

    def _carry_same_key_entries(self, new_entries: List[Any], old_by_key: Mapping[str, Any],
                                zh_by_key: Mapping[str, Any], state: _RebindState) -> None:
        """① key 同（原文同/原文变）：译文直接沿用；provenance 记旧原文。

        原文变的条目下次扫描自然挂 ``es.source_changed``。
        """
        for entry in new_entries:
            key = entry.key
            old_entry = old_by_key.get(key)
            zh_entry = zh_by_key.get(key)
            if (old_entry is not None and zh_entry is not None
                    and zh_entry.metadata.get("field_role") == entry.metadata.get("field_role")):
                state.translations[key] = zh_entry.value
                state.provenance[key] = old_entry.value
                state.consumed.add(key)
                if old_entry.value == entry.value:
                    state.counts[ENTRY_CARRIED] += 1
                else:
                    state.counts[ENTRY_CHANGED] += 1
                    state.changed_entries.append({
                        "key": key,
                        "old_source": old_entry.value,
                        "new_source": entry.value,
                        "translation": zh_entry.value,
                        "old_line_number": old_entry.line_number,
                        "new_line_number": entry.line_number,
                    })
                continue
            # 暂无绑定：先置空词槽；key 同但 zh 缺失的条目单独计数。
            state.translations[key] = ""
            if key in old_by_key:
                state.counts[ENTRY_ZH_MISSING] += 1

    def _migrate_removed_keys(self, old_by_key: Mapping[str, Any], new_entries: List[Any],
                              new_keys: set, zh_by_key: Mapping[str, Any],
                              state: _RebindState) -> None:
        """② 仅旧源有（移除/结构变）：同文件内按（字段角色, 原文文本）二次匹配。"""
        for old_key, old_entry in old_by_key.items():
            if old_key in new_keys:
                continue
            role = old_entry.metadata.get("field_role")
            target = next((item for item in new_entries
                           if item.key not in state.consumed
                           and item.metadata.get("field_role") == role
                           and item.value == old_entry.value), None)
            translation = zh_by_key[old_key].value if old_key in zh_by_key else None
            if target is not None:
                state.consumed.add(target.key)
                state.translations[target.key] = translation if translation is not None else ""
                state.provenance[target.key] = target.value
                state.counts[ENTRY_MOVED] += 1
                state.moved_entries.append({
                    "from_key": old_key,
                    "to_key": target.key,
                    "field_role": role,
                    "source_text": old_entry.value,
                    "translation": translation,
                    "old_line_number": old_entry.line_number,
                    "new_line_number": target.line_number,
                })
            else:
                state.counts[ENTRY_MISMATCH] += 1
                state.mismatch_entries.append({
                    "key": old_key,
                    "field_role": role,
                    "source_text": old_entry.value,
                    "translation": translation,
                    "old_line_number": old_entry.line_number,
                })

    def _record_lost_zh_values(self, new_by_key: Mapping[str, Any], new_keys: set,
                               old_by_key: Mapping[str, Any], zh_by_key: Mapping[str, Any],
                               state: _RebindState) -> None:
        """④ 静默丢译防线：既有 zh 译文值若没有被 step① 原位沿用，也不属于
        step② 已处理的旧键（随键迁移或已进失配记录），它就不会出现在
        重渲染的 zh 文本里（render 只遍历 new_doc.entries；同键未被沿用
        的值被置回空词槽）。这样的值完整记入 mismatch 报告——报告 JSON
        是唯一持久副本，重跑经 mismatch_history 继续保留——绝不无副本
        消失。空值无内容可丢，不记录。
        """
        for key, zh_entry in zh_by_key.items():
            value = zh_entry.value
            if not value:
                continue
            if key not in new_keys and key in old_by_key:
                continue  # step② 已处理：moved（值随键迁移）或 mismatch（值进报告）
            if state.translations.get(key) == value:
                continue  # step① 原位沿用
            state.counts[ENTRY_MISMATCH] += 1
            state.mismatch_entries.append({
                "key": key,
                "field_role": zh_entry.metadata.get("field_role"),
                "source_text": new_by_key[key].value if key in new_by_key else None,
                "translation": value,
                "old_line_number": zh_entry.line_number,
                # key 在新树中已无词槽（孤儿 zh 条目），或词槽在但该值未被
                # 沿用（如崩溃漂移后 zh 键不在登记快照里）。
                "reason": ("orphan_zh_entry" if key not in new_by_key
                           else "zh_value_not_carried"),
            })

    def _count_new_slots(self, old_by_key: Mapping[str, Any], new_entries: List[Any],
                         state: _RebindState) -> None:
        """③ 仅新源有且未被二次匹配消费 → 空词槽。"""
        state.counts[ENTRY_EMPTY_NEW] = sum(
            1 for entry in new_entries if entry.key not in old_by_key
            and entry.key not in state.consumed)
        # 空词槽的 provenance 是新原文（有译文后按当前原文校验）。
        for entry in new_entries:
            state.provenance.setdefault(entry.key, entry.value)

    # ------------------------------------------------------------------
    # Added / removed file
    # ------------------------------------------------------------------
    def plan_added_file(self, relative: str, old_tree_root: Path,
                        new_tree_root: Path, zh_root: Path, tree_root: Path,
                        manifest: Mapping[str, Any]
                        ) -> Tuple[FileAlignResult, Optional[Dict[str, Any]], Dict[str, str], Optional[_FileWritePlan]]:
        """Classify a whole-file addition (pure; ``align_tree`` writes)."""
        new_path = new_tree_root / relative
        zh_path = zh_root / relative
        new_text = self._read_text(new_path)
        # 快照目的路径（parse 不读盘；project_root 供 manifest 的
        # source_path 推导，与 M3 导入管线的 "data/<relative>" 一致）。
        new_doc = self.adapter.parse_text(
            new_text, old_tree_root / relative,
            {"relative_path": relative, "project_root": str(tree_root)})
        if zh_path.exists():
            # zh 树已存在该文件而登记快照没有：绝不覆盖既有译文，如实报冲突。
            return (FileAlignResult(
                        file_name=relative, diff_status="added",
                        status=_FILE_CONFLICT,
                        error="translation file already exists for a file the registered "
                              "snapshot never had; left untouched for review"),
                    None, {}, None)

        entries = list(new_doc.entries)
        translations = {entry.key: "" for entry in entries}
        provenance = {entry.key: entry.value for entry in entries}
        language = self.language_for(manifest, relative)
        rendered = self.adapter.render(new_doc, translations, {"code": language})
        new_zh_text = rendered[relative]
        self.verify_rendered(new_doc, new_zh_text, translations)
        record = self.manifest_record(zh_root, new_doc, relative, new_zh_text, language)

        result = FileAlignResult(
            file_name=relative, diff_status="added",
            counts={outcome: 0 for outcome in _ENTRY_OUTCOMES}
            | {ENTRY_EMPTY_NEW: len(entries)})
        plan = _FileWritePlan(result=result, record=record,
                              zh_path=zh_path, zh_text=new_zh_text, zh_create=True,
                              snapshot_source=new_path,
                              snapshot_target=old_tree_root / relative)
        return result, record, provenance, plan

    def plan_removed_file(self, relative: str, old_tree_root: Path,
                          zh_root: Path) -> Tuple[FileAlignResult, _FileWritePlan]:
        """Classify a whole-file removal (pure; ``align_tree`` unlinks).

        Old translations are preserved in the report only.  The zh counterpart
        is left untouched (the new tree has no structure to re-render it
        against); the snapshot file and its manifest/state records are dropped
        so a re-run sees a clean diff.
        """
        old_path = old_tree_root / relative
        zh_path = zh_root / relative
        old_doc = self.adapter.parse_text(
            self._read_text(old_path), old_path, {"relative_path": relative})
        old_by_key = {entry.key: entry for entry in old_doc.entries}

        mismatch_entries: List[Dict[str, Any]] = []
        if zh_path.is_file():
            zh_doc = self.adapter.parse_text(
                self._read_text(zh_path), zh_path, {"relative_path": relative})
            for entry in zh_doc.entries:
                old_entry = old_by_key.get(entry.key)
                mismatch_entries.append({
                    "key": entry.key,
                    "field_role": entry.metadata.get("field_role"),
                    "source_text": old_entry.value if old_entry is not None else None,
                    "translation": entry.value,
                    "old_line_number": entry.line_number,
                })
        result = FileAlignResult(
            file_name=relative, diff_status="removed",
            counts={outcome: 0 for outcome in _ENTRY_OUTCOMES}
            | {ENTRY_MISMATCH: len(mismatch_entries)},
            mismatch_entries=mismatch_entries)
        return result, _FileWritePlan(result=result, snapshot_remove=True,
                                      snapshot_target=old_path)

    # ------------------------------------------------------------------
    # Rendering verification / manifest record
    # ------------------------------------------------------------------
    def verify_rendered(self, new_doc: Any, new_zh_text: str,
                        translations: Mapping[str, str]) -> None:
        """The rendered zh tree must mirror the new structure value-for-value.

        Render skips tokens whose translation equals the source text, so the
        expected value of such a slot is the source text itself.
        """
        relative = str(new_doc.metadata.get("relative_path") or "")
        verify_doc = self.adapter.parse_text(
            new_zh_text, Path(relative or "x"), {"relative_path": relative or "x"})
        # Render skips tokens whose translation equals the source text, so the
        # re-parsed value of such a slot is the source text — which is exactly
        # the value we asked for.
        expected = {entry.key: str(translations[entry.key]) for entry in new_doc.entries}
        observed = {entry.key: entry.value for entry in verify_doc.entries}
        if set(observed) != set(expected) or observed != expected:
            raise ValueError(
                "rendered translation tree does not mirror the new source structure; "
                "refusing to write it")

    def manifest_record(self, zh_root: Path, new_doc: Any, relative: str,
                        new_zh_text: str, language: str) -> Dict[str, Any]:
        """One manifest record via the shared workflow-bridge mechanism."""
        single = json.loads(_manifest_text(
            zh_root, new_doc, GAME_ID, {relative: new_zh_text}, {"code": language}))
        return single["files"][relative]

    # ------------------------------------------------------------------
    @staticmethod
    def language_for(manifest: Mapping[str, Any], relative: str) -> str:
        record = (manifest.get("files") or {}).get(relative)
        if isinstance(record, Mapping) and record.get("language"):
            return str(record["language"])
        return DEFAULT_LANGUAGE

    @staticmethod
    def _read_text(path: Path) -> str:
        with path.open("r", encoding="utf-8", newline="") as handle:
            return handle.read()


__all__ = [
    "EndlessSkyFilePlanner",
    "FileAlignResult",
    "ENTRY_CARRIED", "ENTRY_CHANGED", "ENTRY_MOVED", "ENTRY_MISMATCH",
    "ENTRY_EMPTY_NEW", "ENTRY_ZH_MISSING",
    "DEFAULT_LANGUAGE",
]
