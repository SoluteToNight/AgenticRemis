"""Entry-info cache tests for ``project_support`` (per-request full-tree re-parse fix).

The proofreading GET/save chains rebuild the transient disk manifest on every
request; before the stat-signature cache, each rebuild re-parsed every source
and translation file, so one large-project request paid an O(tree) parse cost
(observed: 14s proofreading GET and 30s save on the 193-file es_translation
tree).  These tests pin the cache contract: an unchanged file is parsed once
per server process, a changed file is re-parsed exactly once, and the reported
entry counts keep reflecting the file contents.

Fixtures are transcribed in the same idiom as ``test_endless_sky.py`` (real
CRLF shape; the ``spaceport ""`` empty word slot is a legal entry per the
review §6 M3 semantics).  Nothing under ``es_translation/`` is touched.
"""
from pathlib import Path

import pytest

from scripts.core.game_adapters import project_support
from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.registry import resource_adapter

# Transcribed from test_endless_sky.py EYE_PLANET (planet "The Eye", legal
# empty spaceport slot), renamed for cache isolation.
PLANET_ONE = 'planet "Cache Probe One"\r\n\tspaceport ""\r\n'
PLANET_TWO = (
    'planet "Cache Probe One"\r\n'
    '\tspaceport ""\r\n'
    "\r\n"
    'planet "Cache Probe Two"\r\n'
    '\tspaceport ""\r\n'
)


@pytest.fixture(autouse=True)
def _reset_cache():
    project_support._ENTRY_INFO_CACHE.clear()
    yield
    project_support._ENTRY_INFO_CACHE.clear()


@pytest.fixture
def counting_parse(monkeypatch):
    """Count EndlessSkyAdapter.parse calls without changing behaviour."""
    calls = {"n": 0}
    original = EndlessSkyAdapter.parse

    def wrapper(self, path, metadata=None):
        calls["n"] += 1
        return original(self, path, metadata)

    monkeypatch.setattr(EndlessSkyAdapter, "parse", wrapper)
    return calls


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Real ES data files use CRLF endings; newline="" keeps them verbatim.
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    return path


def source_entry_count(root: Path) -> int:
    support = project_support.inspect_support("endless_sky", str(root))
    assert support["resources"], "expected the probe file to be discovered"
    return support["resources"][0]["entry_count"]


def test_unchanged_files_are_parsed_once(tmp_path, counting_parse):
    root = tmp_path / "proj"
    write(root / "data" / "probe.txt", PLANET_ONE)
    assert resource_adapter("endless_sky") is not None

    first_count = source_entry_count(root)
    parses_after_first = counting_parse["n"]
    assert parses_after_first == 1

    second_count = source_entry_count(root)
    assert counting_parse["n"] == parses_after_first, "unchanged file must not re-parse"
    assert second_count == first_count


def test_changed_source_file_is_reparsed_once(tmp_path, counting_parse):
    root = tmp_path / "proj"
    write(root / "data" / "probe.txt", PLANET_ONE)
    first_count = source_entry_count(root)
    warmed = counting_parse["n"]

    write(root / "data" / "probe.txt", PLANET_TWO)
    second_count = source_entry_count(root)
    assert counting_parse["n"] == warmed + 1, "only the changed file may re-parse"
    assert second_count > first_count


def test_manifest_translation_side_uses_same_cache(tmp_path, counting_parse):
    project_root = tmp_path / "proj"
    zh_root = tmp_path / "zh_cn"
    write(project_root / "data" / "probe.txt", PLANET_ONE)
    write(zh_root / "probe.txt", PLANET_ONE)

    manifest = project_support.discover_manifest(
        "proj", str(project_root), [str(zh_root)], "en", "endless_sky", None)
    translation = [f for f in manifest["files"] if f["file_type"] == "translation"]
    assert len(manifest["files"]) == 2
    assert len(translation) == 1
    assert translation[0]["original_key_count"] == 1
    warmed = counting_parse["n"]

    manifest_again = project_support.discover_manifest(
        "proj", str(project_root), [str(zh_root)], "en", "endless_sky", None)
    assert counting_parse["n"] == warmed, "unchanged trees must not re-parse"

    write(zh_root / "probe.txt", PLANET_TWO)
    manifest_after = project_support.discover_manifest(
        "proj", str(project_root), [str(zh_root)], "en", "endless_sky", None)
    assert counting_parse["n"] == warmed + 1, "only the changed file may re-parse"
    after = [f for f in manifest_after["files"] if f["file_type"] == "translation"]
    assert after[0]["original_key_count"] == 2
