"""Endless Sky terminology & reference-entry conversion (M3 step ③, review §3.1/§6-M3).

Converts the currently-valid Endless Sky glossary assets into the existing
Remis terminology model **through the existing import/review service**
(``GlossaryTerminologyService.import_glossary``, review §3.1: "转换为 Remis
术语模型，保留原始来源、语义范围、既有 policy 与审核信息").  Nothing here
writes to ``es_translation/`` and no knowledge compilation happens.

Sources and their treatment (review §3.1, slice/README.md 效力声明):

- ``slice/`` live term files (``<faction>/*.json`` + top-level ``*.json``,
  excluding the historical ``slice_NNNN.json`` proofread records and the
  detached ``proper_nouns.json``): converted to terms.  Validity follows the
  current authority ``es_translation/translation_memory/glossary.py:97``
  (``load_entries``): ASCII keys with len>=2, ``zh``/``target`` non-blank,
  raw string values allowed, selector derived from ``selector``/``context``/
  ``policy.selector``/entity-type tags exactly like the loader.
- ``commodities_zh.json``: commodity-name mapping entries with a non-blank
  ``zh`` become terms; ``zh`` left blank means "keep English" (file header
  rule), those are skipped and recorded.
- ``翻译依据/*.md``: registered as **path references only** (name, path,
  sha256) — the review forbids auto-compilation / knowledge graphs as a
  precondition (§3.1: "不以自动压缩、知识图谱或 Context Release 编译作为
  启动前提").  Per-term ``context_keys`` carry the term's slice origin plus
  the namespace reference doc name (namespace-named path link, not a content
  index).
- ``.translate_cache_v2.json`` and the old TM database
  (``translation_memory.sqlite3``) are **not imported**; they are recorded as
  historical reference source markers with hashes (review §3.1: "作为可选
  历史双语参考保存来源标记；不覆盖当前中文文件").
- The historical ``slice_NNNN.json`` proofread records stay untouched in the
  read-only source tree and are only counted (slice/README.md: "历史 JSON
  记录本身不改动：它们是证据").

Missing/empty sources are quietly skipped and recorded (report
``skipped_sources`` + logger), never raised as failures.

Field mapping (slice term → ``ReviewedGlossaryTerm``):

======================================  ====================================
slice 源                                Remis 术语模型
======================================  ====================================
键（英文词形）                          ``source``
``zh`` / ``target``                     ``translation``
``policy.guidance``                     ``sense``（语义范围原文）
selector / tags（语义范围）             ``sense`` 摘要；原值进扩展元数据
``policy``（case_sensitive、            扩展元数据（``evidence_refs`` role
forbidden_forms、exclude_patterns、     dict 原样保留整个源记录）
required_preceding_prepositions、
aliases）
来源文件                                ``source_id`` + ``concept_id`` +
                                        ``context_keys``
人工裁决状态（slice/README.md 定值）    ``review_state="reviewed"``、
                                        ``reviewer="es_slice_adjudication"``；
                                        逐条审核人未在源数据落盘 →
                                        ``unverified_dimensions`` 声明
======================================  ====================================

ES-specific values ride in ``evidence_refs`` as role-tagged dicts — the
extension slot the existing model already uses for provenance
(``glossary_terminology_review.py:126`` adds the historical reference the
same way), because ``ReviewedGlossaryTerm`` is a strict schema.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from scripts.core.game_adapters.workflow_bridge import atomic_write
from scripts.schemas.glossary_terminology import TerminologyGlossaryImport

GAME_ID = "endless_sky"
LOCALE = "zh-CN"
SLICE_IMPORT_KEY = "es-slice-terms-v1"
COMMODITY_IMPORT_KEY = "es-commodity-terms-v1"
SLICE_GLOSSARY_NAME = "Endless Sky 术语（slice 切片词条）"
COMMODITY_GLOSSARY_NAME = "Endless Sky 术语（商品名）"
TERMINOLOGY_REPORT_FILENAME = ".remis_terminology_import_report.json"

# 历史人工校对记录文件（slice_NNNN.json）与已脱钩文件不作为词条来源。
HISTORICAL_RECORD_PATTERN = re.compile(r"^slice_\d{4}\.json$")
DETACHED_SLICE_FILES = {"proper_nouns.json"}

TRANSLATE_CACHE_ROLE = "historical_bilingual_cache"
TM_DATABASE_ROLE = "historical_tm_database"
TM_SYSTEM_ROLE = "historical_tm_system"

logger = logging.getLogger(__name__)

# Mirror of es_translation/translation_memory/glossary.py:68 (_TAG_ENTITY_TYPES):
# the loader derives the effective selector from these tags when the term has
# none of its own.
_TAG_ENTITY_TYPES = {
    "Government": "government",
    "Faction": "government",
    "Planet": "planet",
    "Ship": "ship",
    "Outfit": "outfit",
    "Mission": "mission",
    "News": "news",
    "System": "system",
    "Person": "person",
    "Commodity": "trade",
}

# slice 阵营目录 → 资料入口文档名（文件名逐一核实存在于 es_translation/翻译依据/）。
_NAMESPACE_REFERENCE_DOCS = {
    "Bunrodea": "bunrodea",
    "Coalition": "coalition",
    "Free Worlds": "free worlds",
    "Gegno": "gegno",
    "Hai": "hai",
    "Heliarch": "heliarch",
    "Human": "human",
    "Ka'het": "kahet",
    "Korath": "korath",
    "Pirate": "pirate",
    "Pug": "pug",
    "Quarg": "quarg",
    "Remnant": "remnant",
    "Republic": "republic",
    "Successor": "successors",
    "Syndicate": "syndicate",
    "Wanderer": "wanderer",
    "General": "general",
}

# 阵营目录之外、资料文档命名空间可核实的顶层词条文件。
_TOP_LEVEL_REFERENCE_DOCS = {
    "commodities_zh.json": "commodities",
}


class EndlessSkyTerminologyError(RuntimeError):
    """Raised when the conversion cannot honour the import contract."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def canonical_json(value: Any) -> str:
    """Stable JSON text used for concept hashing (same shape as the TM loader)."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class SourceConversion:
    """Conversion result of one source (slice / commodities)."""

    source: str
    terms: List[Dict[str, Any]] = field(default_factory=list)
    skipped_terms: List[Dict[str, Any]] = field(default_factory=list)
    skipped_files: List[Dict[str, Any]] = field(default_factory=list)
    stats: Dict[str, Any] = field(default_factory=dict)
    missing_reason: Optional[str] = None


class EndlessSkyTerminologyService:
    """Converts current ES glossary assets into Remis via the existing services."""

    def __init__(self, terminology_service, es_translation_root: str | Path, *,
                 slice_dir: str | Path | None = None,
                 commodities_path: str | Path | None = None,
                 reference_dir: str | Path | None = None,
                 translate_cache_path: str | Path | None = None,
                 tm_database_path: str | Path | None = None,
                 tm_system_dir: str | Path | None = None):
        self.terminology = terminology_service
        root = Path(es_translation_root)
        self.slice_dir = Path(slice_dir) if slice_dir else root / "slice"
        self.commodities_path = Path(commodities_path) if commodities_path else root / "commodities_zh.json"
        self.reference_dir = Path(reference_dir) if reference_dir else root / "翻译依据"
        self.translate_cache_path = (Path(translate_cache_path) if translate_cache_path
                                     else root / ".translate_cache_v2.json")
        self.tm_database_path = (Path(tm_database_path) if tm_database_path
                                 else root / "translation_memory.sqlite3")
        self.tm_system_dir = Path(tm_system_dir) if tm_system_dir else root / "translation_memory"

    # ------------------------------------------------------------------
    # ① slice 活词条 → ReviewedGlossaryTerm payloads
    # ------------------------------------------------------------------
    def convert_slice_terms(self) -> SourceConversion:
        """Convert the live slice terms with the current loader's validity rules.

        Loader authority: ``es_translation/translation_memory/glossary.py:97``
        (``load_entries``) — the historical ``slice_NNNN.json`` records and the
        detached ``proper_nouns.json`` are not term sources (slice/README.md).
        """
        conversion = SourceConversion(source="slice")
        if not self.slice_dir.is_dir():
            conversion.missing_reason = "slice_directory_missing"
            return conversion
        historical_record_files = 0
        for path in sorted(self.slice_dir.rglob("*.json")):
            if not path.is_file():
                continue
            origin = path.relative_to(self.slice_dir).as_posix()
            name = path.name
            if HISTORICAL_RECORD_PATTERN.match(name):
                historical_record_files += 1
                continue
            if name in DETACHED_SLICE_FILES:
                conversion.skipped_files.append({"file": origin, "reason": "detached_source",
                                                 "note": "slice/README.md: proper_nouns.json 已脱钩，不再是术语依据"})
                continue
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                conversion.skipped_files.append({"file": origin, "reason": "unparsable_json", "note": str(exc)})
                continue
            if not isinstance(document, dict):
                conversion.skipped_files.append({"file": origin, "reason": "not_a_term_document"})
                continue
            for key, value in document.items():
                self._convert_slice_term(origin, key, value, conversion)
        conversion.stats = {
            "source_root": str(self.slice_dir),
            "converted": len(conversion.terms),
            "skipped_terms": len(conversion.skipped_terms),
            "skipped_files": len(conversion.skipped_files),
            "origin_files_with_converted_terms": len({term["source_id"] for term in conversion.terms}),
            "historical_record_files_untouched": historical_record_files,
            "cross_file_duplicate_groups": self._cross_file_duplicate_groups(conversion.terms),
        }
        return conversion

    def _convert_slice_term(self, origin: str, key: Any, value: Any,
                            conversion: SourceConversion) -> None:
        """Mirror of the loader's per-term validity rules (glossary.py:103-165)."""
        skip = lambda reason, note="": conversion.skipped_terms.append(
            {"file": origin, "key": str(key), "reason": reason, **({"note": note} if note else {})})
        if not isinstance(key, str) or not key.isascii() or len(key) < 2:
            return skip("invalid_key", "loader requires an ASCII key with len>=2")
        if isinstance(value, str):
            target, raw_record, tags = value, value, ()
        elif isinstance(value, dict):
            target = value.get("zh", value.get("target", ""))
            raw_record, tags = value, value.get("tags", ())
        else:
            return skip("unsupported_value_shape")
        if not isinstance(target, str) or not target.strip():
            return skip("empty_translation", "loader skips entries without a non-blank zh/target")
        raw_policy = value.get("policy", {}) if isinstance(value, dict) else {}
        if not isinstance(raw_policy, dict):
            raw_policy = {}
        selector = self._effective_selector(value, raw_policy, tags)
        # Loader raises on any malformed reviewed aliases (glossary.py:144-155),
        # including alias selectors that contradict the owning term's selector;
        # conversion skips such a term and records it instead of crashing.
        if "aliases" in raw_policy:
            aliases = raw_policy["aliases"]
            malformed = not isinstance(aliases, list) or any(
                not isinstance(alias, dict)
                or not isinstance(alias.get("source"), str) or not alias["source"].strip()
                or not isinstance(alias.get("target"), str) or not alias["target"].strip()
                or not isinstance(alias.get("selector", {}), dict)
                or any(not isinstance(k, str) or not isinstance(item, str)
                       for k, item in alias.get("selector", {}).items())
                for alias in aliases)
            conflicting = isinstance(aliases, list) and any(
                k in selector and selector[k] != item
                for alias in aliases if isinstance(alias, dict)
                for k, item in (alias.get("selector") or {}).items()
                if isinstance(alias.get("selector", {}), dict))
            if malformed or conflicting:
                return skip("invalid_alias_policy", "loader raises on malformed/conflicting reviewed aliases")
        guidance = raw_policy.get("guidance")
        sense = guidance if isinstance(guidance, str) and guidance.strip() else self._derived_sense(origin, selector, tags)
        concept_id = f"es-slice:{origin}:{hashlib.sha256(canonical_json([key, selector]).encode('utf-8')).hexdigest()[:12]}"
        payload = {
            "concept_id": concept_id,
            "source": key,
            "translation": target,
            "sense": sense,
            # ES policy.aliases 是带 selector 的结构化别名，不是 Remis 的
            # 字符串别名；保留在扩展元数据里，不映射进 Remis aliases。
            "aliases": [],
            "context_keys": [f"es-slice:{origin}"] + ([doc] if (doc := self._reference_doc_key(origin)) else []),
            "evidence_refs": [
                {"role": "es_slice_source_record", "origin": origin,
                 "source_root": "es_translation/slice", "raw_term": raw_record},
                {"role": "es_slice_effective_selector", "selector": selector},
            ],
            # slice/README.md：活词条是人工裁定的现行定值；逐条审核人未在
            # 源数据落盘，如实声明为未核实维度。
            "reviewer": "es_slice_adjudication",
            "review_state": "reviewed",
            "confidence": "unrated",
            "source_id": f"es_translation/slice/{origin}",
            "review_dimensions": ["es_slice_current_ruling"],
            "unverified_dimensions": ["es_slice_per_term_reviewer"],
            "audit_reason": "迁移自 es_translation/slice 现行裁决定值；逐条审核人未在源数据记录（见 slice/README.md）",
        }
        try:
            conversion.terms.append(
                TerminologyGlossaryImport.model_validate(_wrap_import(payload)).terms[0].model_dump())
        except Exception as exc:  # pydantic ValidationError → skip and record, never import broken shape
            conversion.skipped_terms.append({"file": origin, "key": str(key),
                                             "reason": "schema_validation_failed", "note": str(exc)[:500]})

    @staticmethod
    def _effective_selector(value: Any, raw_policy: Dict[str, Any], tags: Any) -> Dict[str, str]:
        """Selector derivation identical to the loader (glossary.py:113-127)."""
        if isinstance(value, dict):
            raw_selector = value.get("selector", value.get("context", {}))
            selector = ({str(k): str(item) for k, item in raw_selector.items()}
                        if isinstance(raw_selector, dict) else {})
        else:
            selector = {}
        if not selector and isinstance(raw_policy.get("selector"), dict):
            selector = {str(k): str(item) for k, item in raw_policy["selector"].items()}
        if not selector and isinstance(tags, (list, tuple)):
            for tag in tags:
                entity_type = _TAG_ENTITY_TYPES.get(str(tag))
                if entity_type is not None:
                    selector = {"entity_type": entity_type}
                    break
        return selector

    @staticmethod
    def _derived_sense(origin: str, selector: Dict[str, str], tags: Any) -> str:
        """Deterministic semantic-scope summary when the term carries no guidance."""
        category = Path(origin).stem if Path(origin).name != "region.json" else "Region"
        parts = [f"Endless Sky 语义范围：{category}"]
        if selector:
            parts.append("selector: " + ", ".join(f"{k}={v}" for k, v in selector.items()))
        if isinstance(tags, (list, tuple)) and tags:
            shown = [str(tag) for tag in tags[:8]]
            parts.append("tags: " + ", ".join(shown) + ("…" if len(tags) > 8 else ""))
        return "；".join(parts)

    def _reference_doc_key(self, origin: str) -> Optional[str]:
        """Namespace 依据 doc name for a source file, if the doc file exists.

        Namespace-level path references only (review §3.1: 路径引用，不做知识
        编译)；a doc name is returned only when the file actually exists.
        """
        parts = Path(origin).parts
        doc_name = _NAMESPACE_REFERENCE_DOCS.get(parts[0]) if len(parts) > 1 \
            else _TOP_LEVEL_REFERENCE_DOCS.get(Path(origin).name)
        if doc_name and (self.reference_dir / f"{doc_name}_翻译依据.md").is_file():
            return f"{doc_name}_翻译依据.md"
        return None

    @staticmethod
    def _cross_file_duplicate_groups(terms: Sequence[Dict[str, Any]]) -> int:
        seen: Dict[Tuple[str, str, str], List[str]] = {}
        for term in terms:
            selector = next((ref["selector"] for ref in term["evidence_refs"]
                             if ref["role"] == "es_slice_effective_selector"), {})
            seen.setdefault((term["source"], canonical_json(selector), term["translation"]), []).append(term["source_id"])
        return sum(1 for origins in seen.values() if len(origins) > 1)

    # ------------------------------------------------------------------
    # ② commodities_zh.json → terms
    # ------------------------------------------------------------------
    def convert_commodity_terms(self) -> SourceConversion:
        conversion = SourceConversion(source="commodities_zh.json")
        if not self.commodities_path.is_file():
            conversion.missing_reason = "commodities_file_missing"
            return conversion
        try:
            document = json.loads(self.commodities_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            conversion.skipped_files.append({"file": self.commodities_path.name,
                                             "reason": "unparsable_json", "note": str(exc)})
            return conversion
        entries = document.get("entries") if isinstance(document, dict) else None
        if not isinstance(entries, list):
            conversion.skipped_files.append({"file": self.commodities_path.name,
                                             "reason": "invalid_commodities_shape"})
            return conversion
        for entry in entries:
            if not isinstance(entry, dict):
                conversion.skipped_terms.append({"file": "commodities_zh.json", "key": "",
                                                 "reason": "unsupported_value_shape"})
                continue
            index = entry.get("index")
            english = entry.get("en")
            chinese = entry.get("zh")
            key_label = f"#{index}:{english}"
            if not isinstance(english, str) or not english.strip():
                conversion.skipped_terms.append({"file": "commodities_zh.json", "key": key_label,
                                                 "reason": "empty_english"})
                continue
            if not isinstance(chinese, str) or not chinese.strip():
                # 文件头规则：zh 留空 = 该项保持英文，不是术语。
                conversion.skipped_terms.append({"file": "commodities_zh.json", "key": key_label,
                                                 "reason": "empty_translation"})
                continue
            entry_type = str(entry.get("type") or "")
            context = str(entry.get("context") or "")
            sense = f"Endless Sky 商品名（{entry_type}）" + (f"；分类/上下文：{context}" if context else "")
            payload = {
                "concept_id": f"es-commodity:#{index}",
                "source": english,
                "translation": chinese,
                "sense": sense,
                "aliases": [],
                "context_keys": [f"es-commodity:#{index}"]
                                 + ([doc] if (doc := self._reference_doc_key("commodities_zh.json")) else []),
                "evidence_refs": [{"role": "es_commodity_source_record", "index": index,
                                   "type": entry_type, "context": context, "raw_entry": entry}],
                "review_state": "candidate",
                "confidence": "unrated",
                "source_id": f"es_translation/commodities_zh.json#entries/{index}",
                "review_dimensions": ["es_commodity_mapping"],
                "unverified_dimensions": ["es_commodity_per_entry_review"],
                "audit_reason": "迁移自 es_translation/commodities_zh.json（脚本维护的商品名映射；zh 留空者按源规则保持英文并跳过）",
            }
            try:
                conversion.terms.append(
                    TerminologyGlossaryImport.model_validate(_wrap_import(payload)).terms[0].model_dump())
            except Exception as exc:
                conversion.skipped_terms.append({"file": "commodities_zh.json", "key": key_label,
                                                 "reason": "schema_validation_failed", "note": str(exc)[:500]})
        conversion.stats = {
            "source": str(self.commodities_path),
            "entries": len(entries),
            "converted": len(conversion.terms),
            "skipped_terms": len(conversion.skipped_terms),
        }
        return conversion

    # ------------------------------------------------------------------
    # ③ 走既有导入服务
    # ------------------------------------------------------------------
    async def _import_conversion(self, conversion: SourceConversion, *, import_key: str, name: str,
                                 description: str, skipped_sources: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not conversion.terms:
            reason = conversion.missing_reason or "terms_empty"
            skipped_sources.append({"source": conversion.source, "reason": reason,
                                    "note": "no convertible term payloads; existing import requires >=1 term"})
            logger.warning("Endless Sky terminology source %r yielded no terms (%s); skipped",
                           conversion.source, reason)
            return None
        request = TerminologyGlossaryImport.model_validate({
            "game_id": GAME_ID, "locale": LOCALE, "name": name, "description": description,
            "import_key": import_key, "terms": conversion.terms, "approved": True})
        preview = await self.terminology.import_glossary(request)
        logger.info("Imported %s terms for %s into glossary %s (eligible=%s)",
                    preview.get("entry_count"), conversion.source, preview.get("glossary_id"),
                    preview.get("eligible_count"))
        return preview

    # ------------------------------------------------------------------
    # ④ 资料入口登记（路径引用）
    # ------------------------------------------------------------------
    def register_reference_material(self, skipped_sources: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Register 翻译依据/*.md as path references — names, paths, hashes only.

        No content is imported or compiled (review §3.1); the originals stay
        untouched in the read-only ``es_translation`` tree.
        """
        if not self.reference_dir.is_dir():
            skipped_sources.append({"source": "reference_material", "reason": "directory_missing",
                                    "path": str(self.reference_dir)})
            logger.warning("Reference material directory missing; skipped: %s", self.reference_dir)
            return {"root": str(self.reference_dir), "registered": [], "count": 0}
        registered = []
        for path in sorted(self.reference_dir.glob("*.md")):
            if not path.is_file():
                continue
            registered.append({
                "name": path.name,
                "path": str(path),
                "sha256": sha256_file(path),
                "bytes": path.stat().st_size,
                "registered_as": "path_reference",
                "content_imported": False,
            })
        logger.info("Registered %d 翻译依据 documents as path references", len(registered))
        return {"root": str(self.reference_dir), "registered": registered, "count": len(registered)}

    # ------------------------------------------------------------------
    # ⑤ 历史参考来源标记（不导入）
    # ------------------------------------------------------------------
    def historical_reference_markers(self, skipped_sources: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        markers = []
        file_markers = (
            (self.translate_cache_path, TRANSLATE_CACHE_ROLE,
             "历史双语翻译缓存（28k proofread 对）；按 review §3.1 仅保存来源标记，"
             "不导入、不覆盖当前中文文件"),
            (self.tm_database_path, TM_DATABASE_ROLE,
             "旧 TM 数据库（translation_memory v14 状态机）；保留为只读历史档案，"
             "按 review §3.1 不随初版导入"),
        )
        for path, role, note in file_markers:
            if not path.is_file():
                skipped_sources.append({"source": f"historical:{role}", "reason": "file_missing",
                                        "path": str(path)})
                logger.warning("Historical reference source missing; skipped: %s", path)
                continue
            markers.append({"path": str(path), "role": role, "sha256": sha256_file(path),
                            "bytes": path.stat().st_size, "imported": False, "note": note})
        if self.tm_system_dir.is_dir():
            markers.append({"path": str(self.tm_system_dir), "role": TM_SYSTEM_ROLE, "imported": False,
                            "note": "旧 TM 代码/系统目录；只读历史档案，不在初版迁移范围内（review §3.1）"})
        else:
            skipped_sources.append({"source": f"historical:{TM_SYSTEM_ROLE}", "reason": "directory_missing",
                                    "path": str(self.tm_system_dir)})
        return markers

    # ------------------------------------------------------------------
    # ⑥ 一次完整转换 + 导入 + 报告
    # ------------------------------------------------------------------
    async def import_terminology(self, *, report_path: str | Path | None = None,
                                 approved: bool = False) -> Dict[str, Any]:
        if not approved:
            raise EndlessSkyTerminologyError(
                "approval_required",
                "Converting ES terminology into Remis creates glossaries; call with approved=True.")
        skipped_sources: List[Dict[str, Any]] = []

        slice_conversion = self.convert_slice_terms()
        for record in slice_conversion.skipped_files:
            logger.warning("Slice file skipped: %s (%s)", record.get("file"), record.get("reason"))
        if slice_conversion.skipped_terms:
            logger.warning("Slice terms skipped: %d (reasons: %s)",
                           len(slice_conversion.skipped_terms),
                           sorted({record["reason"] for record in slice_conversion.skipped_terms}))

        commodity_conversion = self.convert_commodity_terms()
        for record in commodity_conversion.skipped_terms:
            logger.warning("Commodity term skipped: %s (%s)", record.get("key"), record.get("reason"))

        glossaries = []
        slice_description = (
            "迁移自 es_translation/slice 活词条（loader 口径 translation_memory/glossary.py:97；"
            "slice_NNNN.json 历史校对记录与 proper_nouns.json 不作为词条）。policy/selector/tags 原样保留于 "
            "evidence_refs 扩展元数据；人工裁决状态映射 review_state=reviewed（逐条审核人未在源数据落盘）。")
        commodity_description = (
            "迁移自 es_translation/commodities_zh.json 商品名映射（zh 留空=保持英文，跳过并记录）；"
            "资料入口 commodities_翻译依据.md。")
        for conversion, import_key, name, description in (
                (slice_conversion, SLICE_IMPORT_KEY, SLICE_GLOSSARY_NAME, slice_description),
                (commodity_conversion, COMMODITY_IMPORT_KEY, COMMODITY_GLOSSARY_NAME, commodity_description)):
            preview = await self._import_conversion(conversion, import_key=import_key, name=name,
                                                    description=description, skipped_sources=skipped_sources)
            if preview is not None:
                glossaries.append({"import_key": import_key, "name": name, "locale": LOCALE,
                                   **{key: preview.get(key) for key in
                                      ("glossary_id", "entry_count", "eligible_count", "review_states", "fingerprint")}})

        reference_material = self.register_reference_material(skipped_sources)
        historical = self.historical_reference_markers(skipped_sources)

        report: Dict[str, Any] = {
            "status": "success",
            "pipeline": "endless_sky_terminology_service.M3-step3",
            "game_id": GAME_ID,
            "locale": LOCALE,
            "glossaries": glossaries,
            "conversion": {
                "slice": {"source_root": str(self.slice_dir), **slice_conversion.stats,
                          "skipped_term_records": slice_conversion.skipped_terms,
                          "skipped_file_records": slice_conversion.skipped_files},
                "commodities": {**commodity_conversion.stats,
                                "skipped_term_records": commodity_conversion.skipped_terms,
                                "skipped_file_records": commodity_conversion.skipped_files},
            },
            "reference_material": reference_material,
            "historical_reference_sources": historical,
            "skipped_sources": skipped_sources,
        }
        if report_path is not None:
            report_path = Path(report_path)
            report["report_path"] = str(report_path)
            report_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(report_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        return report


def _wrap_import(term_payload: Dict[str, Any]) -> Dict[str, Any]:
    """Wrap one term payload in a minimal import document for schema validation."""
    return {"game_id": GAME_ID, "locale": LOCALE, "name": "validation", "import_key": "validation",
            "terms": [term_payload], "approved": True}


__all__ = [
    "EndlessSkyTerminologyService", "EndlessSkyTerminologyError", "SourceConversion",
    "GAME_ID", "LOCALE", "SLICE_IMPORT_KEY", "COMMODITY_IMPORT_KEY",
    "TERMINOLOGY_REPORT_FILENAME", "canonical_json", "sha256_file",
]
