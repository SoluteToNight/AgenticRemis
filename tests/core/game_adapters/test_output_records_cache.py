"""Manifest cache tests for ``output_records`` (per-call manifest re-parse fix).

``output_record()`` re-read and re-parsed the package manifest JSON on every
call; manifest discovery calls it once per translation file per rebuild, so a
proofreading GET/save on a large tree re-parsed the same JSON hundreds of
times (observed: ~10s of JSON work per request on the 193-file es_translation
tree).  These tests pin the cache contract: the manifest is parsed once per
stat signature, a rewritten manifest is re-parsed exactly once, and records
handed to callers are copies — mutating a returned record cannot poison the
cache.
"""
import json
from pathlib import Path

import pytest

from scripts.core.game_adapters import output_records
from scripts.core.game_adapters.workflow_bridge import MANIFEST, atomic_write


@pytest.fixture(autouse=True)
def _reset_cache():
    output_records._MANIFEST_CACHE.clear()
    yield
    output_records._MANIFEST_CACHE.clear()


class _CountingJson:
    """Delegating json shim counting loads() calls in the module under test."""

    def __init__(self):
        self.loads_calls = 0

    def loads(self, text):
        self.loads_calls += 1
        return json.loads(text)

    def dumps(self, obj, **kwargs):
        return json.dumps(obj, **kwargs)


@pytest.fixture
def counting_json(monkeypatch):
    shim = _CountingJson()
    monkeypatch.setattr(output_records, "json", shim)
    return shim


def write_manifest(root: Path, payload: dict) -> Path:
    path = root / MANIFEST
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return path


def test_manifest_is_parsed_once_per_signature(tmp_path, counting_json):
    root = tmp_path / "pkg"
    write_manifest(root, {"files": {"a.txt": {"language": "zh-CN", "entries": [
        {"key": "k", "source": "s", "needs_review": True}]}}})
    target = root / "a.txt"
    target.write_text("content", encoding="utf-8")

    parent, record = output_records.output_record(target)
    assert parent == root
    assert record["entries"][0]["key"] == "k"
    assert counting_json.loads_calls == 1

    _, record_again = output_records.output_record(target)
    assert counting_json.loads_calls == 1, "unchanged manifest must not re-parse"
    assert record_again == record


def test_rewritten_manifest_is_reparsed_once(tmp_path, counting_json):
    root = tmp_path / "pkg"
    write_manifest(root, {"files": {"a.txt": {"language": "zh-CN", "entries": [
        {"key": "k", "source": "s", "needs_review": True}]}}})
    target = root / "a.txt"
    target.write_text("content", encoding="utf-8")
    output_records.output_record(target)

    write_manifest(root, {"files": {"a.txt": {"language": "zh-CN", "entries": [
        {"key": "k", "source": "s", "needs_review": False}]}}})
    _, record = output_records.output_record(target)
    assert counting_json.loads_calls == 2, "only the rewritten manifest re-parses"
    assert record["entries"][0]["needs_review"] is False


def test_returned_record_is_a_copy(tmp_path, counting_json):
    root = tmp_path / "pkg"
    write_manifest(root, {"files": {"a.txt": {"language": "zh-CN", "entries": [
        {"key": "k", "source": "s", "needs_review": True}]}}})
    target = root / "a.txt"
    target.write_text("content", encoding="utf-8")

    _, record = output_records.output_record(target)
    record["entries"][0]["needs_review"] = "MUTATED"

    _, fresh = output_records.output_record(target)
    assert fresh["entries"][0]["needs_review"] is True


def test_missing_record_still_returns_empty(tmp_path, counting_json):
    root = tmp_path / "pkg"
    write_manifest(root, {"files": {"other.txt": {"language": "zh-CN", "entries": []}}})
    target = root / "a.txt"
    target.write_text("content", encoding="utf-8")

    parent, record = output_records.output_record(target)
    assert parent is None and record == {}


def test_atomic_write_invalidates_cache(tmp_path):
    """The save chain acknowledges through atomic_write; the next read must
    observe the new needs_review flags (mtime-based invalidation)."""
    root = tmp_path / "pkg"
    manifest_path = write_manifest(root, {"files": {"a.txt": {"language": "zh-CN",
                                                              "entries": [
        {"key": "k", "source": "s", "needs_review": True}]}}})
    target = root / "a.txt"
    target.write_text("content", encoding="utf-8")
    _, record = output_records.output_record(target)
    assert record["entries"][0]["needs_review"] is True

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"]["a.txt"]["entries"][0]["needs_review"] = False
    atomic_write(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

    _, record_after = output_records.output_record(target)
    assert record_after["entries"][0]["needs_review"] is False
