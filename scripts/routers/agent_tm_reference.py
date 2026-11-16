"""Agent read-only entry points over the legacy-TM reference store (review §3.1).

``TmReferenceService`` distils the only durable translation knowledge of the
retired TM v14 database — the deduplicated ``translation_variants`` pairs —
into a side database.  Until now nothing exposed it: the store was importable
and queryable only from Python, so the migration's "historical bilingual
reference" ended at a file on disk.

These routes are deliberately **reference only**:

- they never feed the save chain, the archive, or any reuse path — no route
  here writes anything;
- lookups are exact-match (by source text or its hash) and return the legacy
  pairs with their field role / context profile, so a reviewer can compare
  them beside an align mismatch instead of trusting them silently;
- ``/stats`` reports sizes and import history only (no rows).

No model, no provider, no credentials.
"""
from fastapi import APIRouter, HTTPException, Query

from scripts.core.services.tm_reference_service import (
    TmReferenceService,
    tm_reference_db_exists,
)

router = APIRouter(prefix="/api/agent/tm-reference", tags=["Agent TM reference"])


def _service() -> TmReferenceService:
    return TmReferenceService()


@router.get("/stats")
def tm_reference_stats():
    """Store availability, variant counts and import-run history."""
    if not tm_reference_db_exists():
        return {
            "available": False,
            "note": "The legacy-TM reference side database has not been distilled yet.",
        }
    try:
        stats = _service().stats()
    except Exception as exc:  # unreadable/corrupt side database
        raise HTTPException(status_code=500, detail={
            "code": "tm_reference_unreadable",
            "message": f"Legacy-TM reference store cannot be read: {exc}",
        }) from exc
    return {"available": True, **stats}


@router.get("/lookup")
def tm_reference_lookup(
    source: str = Query(default="", max_length=20000),
    source_hash: str = Query(default="", max_length=200),
    limit: int = Query(default=10, ge=1, le=50),
):
    """Exact-match legacy pairs for one source text (or its hash).

    Exactly one of ``source`` / ``source_hash`` is required.  Results are
    reference material for a human decision: active variants first, then the
    superseded/conflict rows for the same text.
    """
    if not source and not source_hash:
        raise HTTPException(status_code=400, detail={
            "code": "tm_reference_query_required",
            "message": "Provide source or source_hash for the lookup.",
        })
    if not tm_reference_db_exists():
        return {
            "available": False,
            "matches": [],
            "note": "The legacy-TM reference side database has not been distilled yet.",
        }
    service = _service()
    matches = (
        service.lookup_by_source_hash(source_hash, limit=limit)
        if source_hash else service.lookup_by_source(source, limit=limit)
    )
    return {
        "available": True,
        "query": {"source": source, "source_hash": source_hash, "limit": limit},
        "count": len(matches),
        "matches": matches,
        "reference_only": True,
    }
