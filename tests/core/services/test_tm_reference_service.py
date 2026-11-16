"""Tests for the distilled legacy-TM reference store (tm_reference_service).

The store is reference-only: it must never be reachable from the save chain,
so these tests pin the import idempotency contract and the read semantics
(active variants first, exact source matching) on a throwaway side database.
"""
import pytest

from scripts.core.services.tm_reference_service import TmReferenceService


@pytest.fixture
def service(tmp_path) -> TmReferenceService:
    return TmReferenceService(str(tmp_path / "tm_reference.sqlite"))


VARIANT_ROWS = [
    {"tm_variant_id": 1, "source_hash": "h1", "source": "An Alien Encounter",
     "target": "外星遭遇", "field_role": "name", "context_profile": "mission|name|prose",
     "adapter": "mission", "content_status": "active"},
    {"tm_variant_id": 2, "source_hash": "h1", "source": "An Alien Encounter",
     "target": "外星遭遇（旧）", "field_role": "name", "context_profile": "mission|name|prose",
     "adapter": "mission", "content_status": "superseded"},
    {"tm_variant_id": 3, "source_hash": "h2", "source": "Became trapped",
     "target": "被困", "field_role": "log_text", "context_profile": "mission|log_text|prose",
     "adapter": "mission", "content_status": "conflict"},
]


def test_import_is_create_only_and_idempotent(service):
    first = service.import_variants(VARIANT_ROWS, source_db="old.sqlite",
                                    imported_at="2026-01-01T00:00:00+00:00")
    assert first == {"rows_seen": 3, "rows_inserted": 3, "source_db": "old.sqlite"}

    second = service.import_variants(VARIANT_ROWS, source_db="old.sqlite",
                                     imported_at="2026-01-02T00:00:00+00:00")
    assert second["rows_seen"] == 3
    assert second["rows_inserted"] == 0, "re-run must not duplicate or rewrite rows"

    stats = service.stats()
    assert stats["total"] == 3
    assert stats["by_status"] == {"active": 1, "superseded": 1, "conflict": 1}
    assert stats["import_runs"] == 2


def test_updated_row_is_not_overwritten_by_reimport(service):
    service.import_variants(VARIANT_ROWS, source_db="old.sqlite",
                            imported_at="2026-01-01T00:00:00+00:00")
    changed = [dict(VARIANT_ROWS[0], target="新译文")]
    service.import_variants(changed, source_db="old.sqlite",
                            imported_at="2026-01-02T00:00:00+00:00")
    hits = service.lookup_by_source("An Alien Encounter")
    assert len(hits) == 2
    assert all(hit["target"] != "新译文" for hit in hits), \
        "create-only import must not overwrite an existing variant"


def test_lookup_prefers_active_variants(service):
    service.import_variants(VARIANT_ROWS, source_db="old.sqlite",
                            imported_at="2026-01-01T00:00:00+00:00")
    hits = service.lookup_by_source("An Alien Encounter")
    assert hits[0]["content_status"] == "active"
    assert hits[0]["target"] == "外星遭遇"
    assert {hit["content_status"] for hit in hits} == {"active", "superseded"}


def test_lookup_by_source_hash_and_misses(service):
    service.import_variants(VARIANT_ROWS, source_db="old.sqlite",
                            imported_at="2026-01-01T00:00:00+00:00")
    by_hash = service.lookup_by_source_hash("h2")
    assert len(by_hash) == 1 and by_hash[0]["target"] == "被困"
    assert service.lookup_by_source("没有这句") == []
    assert service.lookup_by_source_hash("nope") == []


def test_import_records_run_history(service):
    service.import_variants(VARIANT_ROWS[:1], source_db="old.sqlite",
                            imported_at="2026-01-01T00:00:00+00:00")
    service.import_variants(VARIANT_ROWS[1:], source_db="old.sqlite",
                            imported_at="2026-01-01T01:00:00+00:00")
    stats = service.stats()
    assert stats["total"] == 3 and stats["import_runs"] == 2
