"""M3 第③步：术语与资料入口转换（remis_migration_review.md §3.1/§6-M3）。

验证当前有效 ES 词条经既有导入/审定服务（GlossaryTerminologyService.import_glossary）
进入 Remis 术语模型：

- 词条转换正确性：英文词形→source、zh→translation、policy.guidance→sense（语义
  范围原文）、来源文件→source_id/concept_id/context_keys、slice 人工裁决定值→
  review_state=reviewed（逐条审核人未落盘如实声明）；
- policy/selector/tags 等 Remis 无对应字段的 ES 特有数据原样保留在扩展元数据
  （evidence_refs role dict，与 glossary_terminology_review.py:126 的既有用法一致）；
- 同形不同义（region Deep→星渊 vs 行星 Deep→幽海星）保持不同 concept；
- commodities_zh.json：zh 留空（=保持英文）安静跳过并记录；
- 翻译依据/*.md 仅登记路径引用（名称/路径/sha256），不做知识编译；
- .translate_cache_v2.json 与旧 TM 库仅记录历史参考来源标记，绝不导入；
- 术语数据为空/文件缺失时安静跳过并记录，不抛错、不建词条；
- 真实 es_translation 数据（只读）与现行 TM loader（translation_memory/glossary.py:97
  load_entries）逐词对齐：词形/selector/译名集合完全一致。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest
import pytest_asyncio
from sqlmodel import SQLModel

from scripts.core.batch_artifacts import BatchArtifacts
from scripts.core.batch_repository import BatchRepository
from scripts.core.db_manager import db_manager
from scripts.core.glossary_manager import GlossaryManager
from scripts.core.glossary_terminology_service import GlossaryTerminologyService, review_basis
from scripts.core.services.endless_sky_terminology_service import (
    LOCALE,
    SLICE_IMPORT_KEY,
    EndlessSkyTerminologyError,
    EndlessSkyTerminologyService,
    canonical_json,
    sha256_file,
)
from scripts.core.term_release_service import TermReleaseService

ES_TRANSLATION_ROOT = Path(__file__).resolve().parents[2] / "es_translation"

COALITION_SPECIES = {
    "Arach": {"zh": "阿拉奇", "tags": ["Species", "Coalition"],
              "policy": {"case_sensitive": True, "forbidden_forms": ["阿拉克"],
                         "exclude_patterns": ["\\bArach\\s+nid\\b"],
                         "guidance": "种族与个体统称“阿拉奇”；舰名复合词保留“阿拉克”。"}},
    "Kimek": {"zh": "基梅克", "tags": ["Species", "Coalition"]},
}
REGION = {
    "Deep": {"zh": "星渊", "policy": {"case_sensitive": True,
                                      "forbidden_forms": ["星渊星", "幽海星"],
                                      "exclude_patterns": ["\\bDeep\\s+Sky\\b"]}},
    "X": {"zh": ""},          # 键长 1：loader 口径无效键
    "地球": {"zh": "地球"},    # 非 ASCII 键：loader 口径无效键
    "Ok": {"zh": "   "},      # 空白译名：loader 跳过
}
PLANET = {
    "Deep": {"zh": "幽海星", "selector": {"entity_type": "planet", "root_identity": "Deep"},
             "policy": {"case_sensitive": True}},
}
GEGNO_FACTION = {"Scin": {"zh": "格诺辛族", "tags": ["Faction"]}}
GEGNO_SPECIES = {"Scin": {"zh": "格诺辛族", "tags": ["Faction"]}}  # 跨文件同形同值
SUCCESSOR_FACTION = {"High Houses": "高等世家"}  # 原始字符串值形态
HISTORICAL_RECORD = {  # slice_NNNN.json 形态：历史人工校对记录，不是词条
    "a937a9c28b2d781fe5586179d12e3957": {"en": "(Try to convey that I intend no harm.)",
                                         "cn": "（试图表明我没有恶意。）", "proofread": True,
                                         "context_tag": "conversation", "context_id": "Incipias: The Derelict"},
}

EXPECTED_SLICE_TERMS = 7  # Arach, Kimek, region Deep, planet Deep, Scin×2, High Houses


def write_slice_fixture(root: Path) -> Path:
    slice_dir = root / "slice"
    for relative, document in (
            ("Coalition/Species.json", COALITION_SPECIES),
            ("Gegno/Faction.json", GEGNO_FACTION),
            ("Gegno/Species.json", GEGNO_SPECIES),
            ("Republic/Planet.json", PLANET),
            ("Successor/Faction.json", SUCCESSOR_FACTION),
            ("region.json", REGION),
            ("slice_0001.json", HISTORICAL_RECORD),
            ("proper_nouns.json", {"Deep": {"zh": "不应作为词条"}}),
    ):
        path = slice_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document, ensure_ascii=False, indent=1), encoding="utf-8")
    return slice_dir


def write_commodity_fixture(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    document = {"version": 1, "description": "commodities.txt 商品名称顺序映射表。zh 留空则该项保持英文。",
                "input": "es_translation/data/commodities.txt", "output": "es_translation/zh_cn/commodities.txt",
                "entries": [
                    {"index": 1, "type": "commodity_item", "context": "Food", "en": "acorns", "zh": "橡子"},
                    {"index": 2, "type": "commodity_name", "context": "", "en": "Food", "zh": ""},
                    {"index": 3, "type": "commodity_item", "context": "", "en": "  ", "zh": "空白英文名"},
                ]}
    path = root / "commodities_zh.json"
    path.write_text(json.dumps(document, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def write_reference_fixture(root: Path) -> Path:
    reference_dir = root / "翻译依据"
    reference_dir.mkdir(parents=True, exist_ok=True)
    (reference_dir / "coalition_翻译依据.md").write_text(
        "# Coalition 翻译依据\n\n| Arach | 阿拉奇 | 人工裁决 #69A | - |\n", encoding="utf-8")
    (reference_dir / "commodities_翻译依据.md").write_text(
        "# commodities_翻译依据\n\n| acorns | 橡子 | 常规食物直译 | — |\n", encoding="utf-8")
    return reference_dir


@pytest_asyncio.fixture
async def glossary_stack(tmp_path):
    """Isolated main DB + editable glossary stack (pattern of the terminology integration tests)."""
    old_path = db_manager.db_path
    await db_manager.close_async_engine()
    db_manager.db_path = str(tmp_path / "main.sqlite")
    engine = db_manager.get_async_engine()
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    releases = TermReleaseService(BatchRepository(tmp_path / "batch.sqlite"),
                                  BatchArtifacts(tmp_path / "artifacts"))
    bridge = GlossaryTerminologyService(db_manager, releases)
    yield bridge, GlossaryManager()
    await db_manager.close_async_engine()
    db_manager.db_path = old_path


def make_service(bridge, root: Path, **overrides) -> EndlessSkyTerminologyService:
    return EndlessSkyTerminologyService(bridge, root, **overrides)


async def fetch_rows(manager: GlossaryManager, glossary_id: int):
    page = await manager.get_glossary_entries_paginated(glossary_id, 1, 5000)
    return page["entries"]


def row_by_english(rows, english):
    return [row for row in rows if row["translations"].get("en") == english]


def evidence(row, role):
    return next(item for item in row["raw_metadata"]["terminology"]["evidence_refs"]
                if item["role"] == role)


# ---------------------------------------------------------------------------
# ① slice 活词条转换：policy/来源/语义范围/审核信息/扩展元数据
# ---------------------------------------------------------------------------
async def test_slice_terms_preserve_policy_source_scope_and_extension(glossary_stack, tmp_path):
    bridge, manager = glossary_stack
    root = tmp_path / "es_root"
    write_slice_fixture(root)
    write_reference_fixture(root)
    service = make_service(bridge, root)

    conversion = service.convert_slice_terms()
    assert conversion.stats["converted"] == EXPECTED_SLICE_TERMS
    assert {record["key"] for record in conversion.skipped_terms} == {"X", "地球", "Ok"}
    assert {record["reason"] for record in conversion.skipped_terms} == {"invalid_key", "empty_translation"}
    assert conversion.skipped_files == [{"file": "proper_nouns.json", "reason": "detached_source",
                                         "note": "slice/README.md: proper_nouns.json 已脱钩，不再是术语依据"}]
    assert conversion.stats["historical_record_files_untouched"] == 1  # slice_0001.json 原样保留
    assert conversion.stats["cross_file_duplicate_groups"] == 1       # Scin ×2

    report = await service.import_terminology(report_path=tmp_path / "report.json", approved=True)
    slice_glossary = next(item for item in report["glossaries"] if item["import_key"] == SLICE_IMPORT_KEY)
    assert slice_glossary["entry_count"] == EXPECTED_SLICE_TERMS
    assert slice_glossary["review_states"] == {"reviewed": EXPECTED_SLICE_TERMS}
    assert slice_glossary["eligible_count"] == EXPECTED_SLICE_TERMS

    rows = await fetch_rows(manager, slice_glossary["glossary_id"])
    assert len(rows) == EXPECTED_SLICE_TERMS

    # policy/原始来源/扩展元数据：raw_term 逐字保留整个源记录。
    arach = row_by_english(rows, "Arach")[0]
    detail = arach["raw_metadata"]["terminology"]
    assert detail["sense"] == COALITION_SPECIES["Arach"]["policy"]["guidance"]  # 语义范围原文
    assert detail["source_id"] == "es_translation/slice/Coalition/Species.json"
    record = evidence(arach, "es_slice_source_record")
    assert record["origin"] == "Coalition/Species.json"
    assert record["source_root"] == "es_translation/slice"
    assert record["raw_term"] == COALITION_SPECIES["Arach"]  # 含 policy/forbidden_forms/exclude_patterns 原样
    assert detail["review_state"] == "reviewed"
    assert detail["reviewer"] == "es_slice_adjudication"
    assert detail["unverified_dimensions"] == ["es_slice_per_term_reviewer"]
    assert detail["review_basis"] == review_basis(arach["translations"]["en"],
                                                  arach["translations"][LOCALE], detail)
    assert arach["translations"][LOCALE] == "阿拉奇"
    assert arach["variants"]["en"] == []  # ES 结构化别名不映射进 Remis 字符串别名

    # 语义范围派生（无 guidance）：category + selector + tags。
    kimek = row_by_english(rows, "Kimek")[0]
    assert kimek["raw_metadata"]["terminology"]["sense"] == "Endless Sky 语义范围：Species；tags: Species, Coalition"
    assert "coalition_翻译依据.md" in kimek["raw_metadata"]["terminology"]["context_keys"]
    assert "es-slice:Coalition/Species.json" in kimek["raw_metadata"]["terminology"]["context_keys"]

    # 同形不同义保持独立 concept（region Deep→星渊 vs 行星 Deep→幽海星）。
    deeps = row_by_english(rows, "Deep")
    assert {row["translations"][LOCALE] for row in deeps} == {"星渊", "幽海星"}
    assert len({row["entry_id"] for row in deeps}) == 2
    assert len({row["raw_metadata"]["terminology"]["concept_id"] for row in deeps}) == 2
    planet_deep = next(row for row in deeps if row["translations"][LOCALE] == "幽海星")
    assert evidence(planet_deep, "es_slice_effective_selector")["selector"] == \
        {"entity_type": "planet", "root_identity": "Deep"}
    assert "entity_type=planet, root_identity=Deep" in planet_deep["raw_metadata"]["terminology"]["sense"]
    region_deep = next(row for row in deeps if row["translations"][LOCALE] == "星渊")
    assert evidence(region_deep, "es_slice_effective_selector")["selector"] == {}

    # 原始字符串值形态与跨文件同值词条。
    houses = row_by_english(rows, "High Houses")[0]
    assert houses["translations"][LOCALE] == "高等世家"
    assert evidence(houses, "es_slice_source_record")["raw_term"] == "高等世家"
    scin = row_by_english(rows, "Scin")
    assert len(scin) == 2 and {row["raw_metadata"]["terminology"]["source_id"] for row in scin} == \
        {"es_translation/slice/Gegno/Faction.json", "es_translation/slice/Gegno/Species.json"}

    # 报告落盘且与返回一致（含 import_key 溯源）。
    persisted = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert persisted["status"] == "success"
    glossary = await manager.get_glossary_by_id(slice_glossary["glossary_id"])
    assert glossary["raw_metadata"]["terminology_import_key"] == SLICE_IMPORT_KEY


# ---------------------------------------------------------------------------
# ② commodities_zh.json：zh 留空跳过并记录；资料入口指向 commodities 依据
# ---------------------------------------------------------------------------
async def test_commodity_conversion_records_empty_zh_and_links_reference(glossary_stack, tmp_path):
    bridge, manager = glossary_stack
    root = tmp_path / "es_root"
    write_commodity_fixture(root)
    write_reference_fixture(root)
    service = make_service(bridge, root)

    report = await service.import_terminology(approved=True)
    conversion = report["conversion"]["commodities"]
    assert conversion["converted"] == 1
    assert [record["reason"] for record in conversion["skipped_term_records"]] == \
        ["empty_translation", "empty_english"]
    skipped = {record["key"]: record for record in conversion["skipped_term_records"]}
    assert skipped["#2:Food"]["reason"] == "empty_translation"  # zh 留空 = 保持英文

    commodity_glossary = next(item for item in report["glossaries"]
                              if item["import_key"] == "es-commodity-terms-v1")
    assert commodity_glossary["review_states"] == {"candidate": 1}
    rows = await fetch_rows(manager, commodity_glossary["glossary_id"])
    acorns = row_by_english(rows, "acorns")[0]
    detail = acorns["raw_metadata"]["terminology"]
    assert acorns["translations"][LOCALE] == "橡子"
    assert detail["sense"] == "Endless Sky 商品名（commodity_item）；分类/上下文：Food"
    assert detail["source_id"] == "es_translation/commodities_zh.json#entries/1"
    assert detail["context_keys"] == ["es-commodity:#1", "commodities_翻译依据.md"]
    assert evidence(acorns, "es_commodity_source_record")["raw_entry"]["zh"] == "橡子"
    assert detail["audit_reason"].startswith("迁移自 es_translation/commodities_zh.json")


# ---------------------------------------------------------------------------
# ③ 缺失/空数据安静跳过并记录；不建词条、不抛错
# ---------------------------------------------------------------------------
async def test_missing_and_empty_sources_are_quietly_skipped(glossary_stack, tmp_path):
    bridge, manager = glossary_stack
    root = tmp_path / "es_root"
    root.mkdir()

    report = await make_service(bridge, root).import_terminology(approved=True)
    assert report["status"] == "success" and report["glossaries"] == []
    reasons = {record["source"]: record["reason"] for record in report["skipped_sources"]}
    assert reasons["slice"] == "slice_directory_missing"
    assert reasons["commodities_zh.json"] == "commodities_file_missing"
    assert reasons["reference_material"] == "directory_missing"
    assert report["historical_reference_sources"] == []
    assert await manager.get_available_glossaries("endless_sky") == []

    # 数据存在但词条为空：同样安静跳过（slice 目录存在但无活词条；commodities 全空 zh）。
    root2 = tmp_path / "es_root_empty"
    (root2 / "slice").mkdir(parents=True)
    (root2 / "commodities_zh.json").write_text(json.dumps(
        {"version": 1, "entries": [{"index": 0, "type": "commodity_name", "context": "", "en": "Food", "zh": ""}]},
        ensure_ascii=False), encoding="utf-8")
    report2 = await make_service(bridge, root2).import_terminology(approved=True)
    reasons2 = {record["source"]: record["reason"] for record in report2["skipped_sources"]}
    assert reasons2["slice"] == "terms_empty"
    assert reasons2["commodities_zh.json"] == "terms_empty"
    assert report2["glossaries"] == []


# ---------------------------------------------------------------------------
# ④ 历史参考来源标记：只记 sha256/角色，绝不导入
# ---------------------------------------------------------------------------
async def test_historical_sources_marked_not_imported(glossary_stack, tmp_path):
    bridge, manager = glossary_stack
    root = tmp_path / "es_root"
    write_slice_fixture(root)
    cache_payload = {"meta": "translate cache v2",
                     "ZZZ Cache Only Term": {"en": "Cache Only", "cn": "仅缓存词条", "proofread": True}}
    cache = root / ".translate_cache_v2.json"
    cache.write_text(json.dumps(cache_payload, ensure_ascii=False), encoding="utf-8")
    tm_db = root / "translation_memory.sqlite3"
    tm_db.write_bytes(b"SQLite format 3\x00historic")
    (root / "translation_memory").mkdir()

    report = await make_service(bridge, root).import_terminology(approved=True)
    markers = {item["role"]: item for item in report["historical_reference_sources"]}
    assert set(markers) == {"historical_bilingual_cache", "historical_tm_database", "historical_tm_system"}
    assert markers["historical_bilingual_cache"]["sha256"] == sha256_file(cache)
    assert markers["historical_tm_database"]["sha256"] == sha256_file(tm_db)
    assert all(item["imported"] is False for item in markers.values())
    assert "review §3.1" in markers["historical_bilingual_cache"]["note"]

    # 缓存里的双语对没有任何一条进入术语库。
    slice_glossary = next(item for item in report["glossaries"] if item["import_key"] == SLICE_IMPORT_KEY)
    assert slice_glossary["entry_count"] == EXPECTED_SLICE_TERMS
    rows = await fetch_rows(manager, slice_glossary["glossary_id"])
    assert all("Cache Only" not in json.dumps(row["raw_metadata"], ensure_ascii=False) for row in rows)
    assert not row_by_english(rows, "ZZZ Cache Only Term")


# ---------------------------------------------------------------------------
# ⑤ 资料入口登记：路径引用 + 哈希，不做内容编译
# ---------------------------------------------------------------------------
async def test_reference_material_registered_as_path_references(glossary_stack, tmp_path):
    bridge, _ = glossary_stack
    root = tmp_path / "es_root"
    write_slice_fixture(root)
    reference_dir = write_reference_fixture(root)
    service = make_service(bridge, root)

    report = await service.import_terminology(approved=True)
    registered = report["reference_material"]["registered"]
    assert {item["name"] for item in registered} == \
        {"coalition_翻译依据.md", "commodities_翻译依据.md"}
    for item in registered:
        assert item["registered_as"] == "path_reference"
        assert item["content_imported"] is False
        assert item["sha256"] == hashlib.sha256((reference_dir / item["name"]).read_bytes()).hexdigest()
        assert item["bytes"] == (reference_dir / item["name"]).stat().st_size
        assert Path(item["path"]).is_file()
    # 词条级资料入口是路径引用（context_keys），未编译任何依据内容。
    assert report["conversion"]["slice"]["converted"] == EXPECTED_SLICE_TERMS


# ---------------------------------------------------------------------------
# ⑥ 审批契约：未授权不产生任何写入
# ---------------------------------------------------------------------------
async def test_import_requires_explicit_approval(glossary_stack, tmp_path):
    bridge, manager = glossary_stack
    root = tmp_path / "es_root"
    write_slice_fixture(root)
    service = make_service(bridge, root)
    with pytest.raises(EndlessSkyTerminologyError) as error:
        await service.import_terminology(approved=False)
    assert error.value.code == "approval_required"
    assert await manager.get_available_glossaries("endless_sky") == []


# ---------------------------------------------------------------------------
# ⑦ 真实 es_translation 数据：与现行 TM loader 逐词对齐 + 真实导入
# ---------------------------------------------------------------------------
def _real_loader_entries():
    """Load the current authority loader read-only (no sys.path pollution)."""
    package = types.ModuleType("es_tm_probe")
    package.__path__ = [str(ES_TRANSLATION_ROOT / "translation_memory")]
    sys.modules.pop("es_tm_probe", None)
    sys.modules["es_tm_probe"] = package
    spec = importlib.util.spec_from_file_location(
        "es_tm_probe.glossary", ES_TRANSLATION_ROOT / "translation_memory" / "glossary.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.load_entries(ES_TRANSLATION_ROOT / "slice")


def _source_tree_hashes(slice_root: Path):
    hashes = {}
    for path in sorted(slice_root.rglob("*.json")):
        if path.is_file():
            hashes[path.relative_to(slice_root).as_posix()] = sha256_file(path)
    commodities = slice_root.parent / "commodities_zh.json"
    if commodities.is_file():
        hashes["../commodities_zh.json"] = sha256_file(commodities)
    return hashes


async def test_real_es_translation_conversion_matches_current_loader(glossary_stack, tmp_path):
    bridge, manager = glossary_stack
    assert ES_TRANSLATION_ROOT.is_dir(), "es_translation/ must exist beside Remis/"
    slice_root = ES_TRANSLATION_ROOT / "slice"
    before = _source_tree_hashes(slice_root)

    service = make_service(bridge, ES_TRANSLATION_ROOT)
    report = await service.import_terminology(report_path=tmp_path / "real-report.json", approved=True)
    assert report["status"] == "success"
    assert report["skipped_sources"] == []  # 真实树无缺失来源

    slice_glossary = next(item for item in report["glossaries"] if item["import_key"] == SLICE_IMPORT_KEY)
    commodity_glossary = next(item for item in report["glossaries"]
                              if item["import_key"] == "es-commodity-terms-v1")

    # 与现行 loader 的词条集合逐词对齐（词形、有效 selector、译名）。
    loader_entries = _real_loader_entries()
    converted = service.convert_slice_terms()
    loader_keys = {(entry.source, canonical_json(entry.selector), entry.target)
                   for entry in loader_entries}
    converted_keys = set()
    for term in converted.terms:
        selector = next(ref["selector"] for ref in term["evidence_refs"]
                        if ref["role"] == "es_slice_effective_selector")
        converted_keys.add((term["source"], canonical_json(selector), term["translation"]))
    assert len(loader_entries) == 2398
    assert converted.stats["converted"] == 2398
    assert converted_keys == loader_keys

    # commodities：1133 条有 zh 的词条 + 22 条留空（全部 commodity_name，安静跳过）。
    assert commodity_glossary["entry_count"] == 1133
    assert report["conversion"]["commodities"]["skipped_terms"] == 22
    assert {record["reason"] for record in report["conversion"]["commodities"]["skipped_term_records"]} == \
        {"empty_translation"}

    # 人工裁决状态映射：slice 词条全部 reviewed，commodity 词条 candidate。
    assert slice_glossary["review_states"] == {"reviewed": 2398}
    assert commodity_glossary["review_states"] == {"candidate": 1133}

    # 资料入口：36 份依据文档全部登记为路径引用。
    assert report["reference_material"]["count"] == 36
    assert all(item["content_imported"] is False for item in report["reference_material"]["registered"])

    # 历史来源标记：缓存与旧 TM 库仅记录，不导入。
    roles = {item["role"] for item in report["historical_reference_sources"]}
    assert roles == {"historical_bilingual_cache", "historical_tm_database", "historical_tm_system"}
    assert all(item["imported"] is False for item in report["historical_reference_sources"])

    # 抽查真实同形不同义与 policy 保留。
    rows = await fetch_rows(manager, slice_glossary["glossary_id"])
    deeps = row_by_english(rows, "Deep")
    assert {row["translations"][LOCALE] for row in deeps} >= {"星渊", "幽海星"}
    region_deep = next(row for row in deeps if row["translations"][LOCALE] == "星渊")
    assert evidence(region_deep, "es_slice_source_record")["origin"] == "region.json"
    assert "forbidden_forms" in json.dumps(
        evidence(region_deep, "es_slice_source_record")["raw_term"], ensure_ascii=False)
    keystone = row_by_english(rows, "Key Stone")[0]
    raw_keystone = evidence(keystone, "es_slice_source_record")["raw_term"]
    assert raw_keystone["policy"]["case_sensitive"] is False
    assert raw_keystone["policy"]["aliases"] == [
        {"source": "keystone", "target": "钥石"}, {"source": "keystones", "target": "钥石"}]
    nest = row_by_english(rows, "Nest")
    senses = {row["raw_metadata"]["terminology"]["sense"] for row in nest}
    assert any(sense.startswith("自由世界母舰") for sense in senses)

    # es_translation 源树逐字节未动（迁移只读保证）。
    after = _source_tree_hashes(slice_root)
    assert after == before
    persisted = json.loads((tmp_path / "real-report.json").read_text(encoding="utf-8"))
    assert persisted["glossaries"] == report["glossaries"]

    # 重跑幂等：同一 import_key 返回同一术语库，不重复建档。
    rerun = await service.import_terminology(approved=True)
    assert [item["glossary_id"] for item in rerun["glossaries"]] == \
        [item["glossary_id"] for item in report["glossaries"]]
    assert rerun["glossaries"][0]["entry_count"] == slice_glossary["entry_count"]
