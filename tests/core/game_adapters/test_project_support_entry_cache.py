"""Verify discovery caches with ordinary RimWorld localization resources."""
from pathlib import Path

import pytest

from scripts.core.game_adapters import project_support
from scripts.core.game_adapters.rimworld import RimWorldAdapter


ONE_ENTRY = '<LanguageData><ProbeOne>First</ProbeOne></LanguageData>'
TWO_ENTRIES = '<LanguageData><ProbeOne>First</ProbeOne><ProbeTwo>Second</ProbeTwo></LanguageData>'


@pytest.fixture(autouse=True)
def reset_cache():
    project_support._ENTRY_INFO_CACHE.clear()
    yield
    project_support._ENTRY_INFO_CACHE.clear()


@pytest.fixture
def counting_parse(monkeypatch):
    calls = {"count": 0}
    original = RimWorldAdapter.parse

    def wrapper(self, path, metadata=None):
        calls["count"] += 1
        return original(self, path, metadata)

    monkeypatch.setattr(RimWorldAdapter, "parse", wrapper)
    return calls


def write_resource(root: Path, text: str, language="English") -> Path:
    path = root / "Languages" / language / "Keyed" / "Probe.xml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def source_entry_count(root: Path) -> int:
    support = project_support.inspect_support("rimworld", str(root))
    assert len(support["resources"]) == 1
    return support["resources"][0]["entry_count"]


def test_unchanged_entry_counts_use_cache(tmp_path, counting_parse):
    """Discovery validates keys once; cached entry counts need no second parse."""
    write_resource(tmp_path, ONE_ENTRY)
    assert source_entry_count(tmp_path) == 1
    warmed = counting_parse["count"]

    assert source_entry_count(tmp_path) == 1
    assert counting_parse["count"] == warmed + 1


def test_changed_source_file_is_reparsed_once(tmp_path, counting_parse):
    """A source edit needs both discovery validation and entry-count refresh."""
    write_resource(tmp_path, ONE_ENTRY)
    assert source_entry_count(tmp_path) == 1
    warmed = counting_parse["count"]

    write_resource(tmp_path, TWO_ENTRIES)
    assert source_entry_count(tmp_path) == 2
    assert counting_parse["count"] == warmed + 2


def test_manifest_translation_side_uses_same_cache(tmp_path, counting_parse):
    """Source discovery validates keys each time; unchanged targets stay cached."""
    source_root = tmp_path / "source"
    translation_root = tmp_path / "translation"
    write_resource(source_root, ONE_ENTRY)
    write_resource(translation_root, ONE_ENTRY, "ChineseSimplified")

    def discover():
        return project_support.discover_manifest(
            "probe", str(source_root), [str(translation_root)], "en", "rimworld", None)

    manifest = discover()
    assert len(manifest["files"]) == 2
    warmed = counting_parse["count"]
    assert discover()["files"] == manifest["files"]
    assert counting_parse["count"] == warmed + 1

    write_resource(translation_root, TWO_ENTRIES, "ChineseSimplified")
    translations = [entry for entry in discover()["files"] if entry["file_type"] == "translation"]
    assert translations[0]["original_key_count"] == 2
    assert counting_parse["count"] == warmed + 3
