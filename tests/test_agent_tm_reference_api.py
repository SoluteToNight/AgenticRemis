"""Route tests for the legacy-TM reference exit (agent_tm_reference).

The store stays reference-only: these tests pin that the routes are read-only,
that they are honest when the side database has not been distilled yet, and
that lookups are exact-match with the active variant first.
"""
import pytest
from fastapi.testclient import TestClient

from scripts.core.services import tm_reference_service as tm_module


VARIANT_ROWS = [
    {"tm_variant_id": 11, "source_hash": "hb1", "source": "An Alien Encounter",
     "target": "外星遭遇", "field_role": "name", "context_profile": "mission|name|prose",
     "adapter": "mission", "content_status": "active"},
    {"tm_variant_id": 12, "source_hash": "hb1", "source": "An Alien Encounter",
     "target": "异星相逢", "field_role": "name", "context_profile": "mission|name|prose",
     "adapter": "mission", "content_status": "superseded"},
]


@pytest.fixture
def client():
    from scripts.web_server import app

    return TestClient(app)


@pytest.fixture
def reference_db(tmp_path, monkeypatch):
    path = tmp_path / "tm_reference.sqlite"
    # The routes resolve the side-database path through the service module, so
    # patching the module global keeps production code untouched.
    monkeypatch.setattr(tm_module, "TM_REFERENCE_DB_PATH", str(path))
    service = tm_module.TmReferenceService(str(path))
    service.import_variants(VARIANT_ROWS, source_db="legacy.sqlite",
                            imported_at="2026-01-01T00:00:00+00:00")
    return path


def test_stats_reports_unavailable_before_distillation(client, tmp_path, monkeypatch):
    monkeypatch.setattr(tm_module, "TM_REFERENCE_DB_PATH",
                        str(tmp_path / "missing.sqlite"))
    payload = client.get("/api/agent/tm-reference/stats").json()
    assert payload["available"] is False
    assert "has not been distilled" in payload["note"]


def test_stats_reports_counts_and_runs(client, reference_db):
    payload = client.get("/api/agent/tm-reference/stats").json()
    assert payload["available"] is True
    assert payload["total"] == 2
    assert payload["by_status"] == {"active": 1, "superseded": 1}
    assert payload["import_runs"] == 1


def test_lookup_returns_active_first_and_marks_reference_only(client, reference_db):
    payload = client.get("/api/agent/tm-reference/lookup",
                         params={"source": "An Alien Encounter"}).json()
    assert payload["reference_only"] is True
    assert payload["count"] == 2
    assert payload["matches"][0]["content_status"] == "active"
    assert payload["matches"][0]["target"] == "外星遭遇"


def test_lookup_by_hash_and_miss(client, reference_db):
    hit = client.get("/api/agent/tm-reference/lookup",
                     params={"source_hash": "hb1"}).json()
    assert hit["count"] == 2
    miss = client.get("/api/agent/tm-reference/lookup",
                      params={"source": "没有这句"}).json()
    assert miss["count"] == 0 and miss["matches"] == []


def test_lookup_requires_a_query(client, reference_db):
    response = client.get("/api/agent/tm-reference/lookup")
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "tm_reference_query_required"


def test_routes_never_write(client, reference_db):
    before = reference_db.read_bytes()
    client.get("/api/agent/tm-reference/stats")
    client.get("/api/agent/tm-reference/lookup", params={"source": "An Alien Encounter"})
    assert reference_db.read_bytes() == before, "reference lookups must stay read-only"
