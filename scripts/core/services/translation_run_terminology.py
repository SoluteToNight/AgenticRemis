"""Read-only search of a run’s frozen terminology."""
from typing import Any


def query_run_terminology(terms: list[dict[str, Any]], query: str = "", *, limit: int = 50) -> dict[str, Any]:
    """Search frozen run terminology by source, alias, translation, sense, or tag."""
    needle = (query or "").strip().casefold()
    matched = []
    for term in terms or []:
        if needle:
            haystack = " ".join(
                [
                    str(term.get("source") or ""),
                    str(term.get("translation") or ""),
                    str(term.get("sense") or ""),
                    " ".join(str(a) for a in (term.get("aliases") or [])),
                    " ".join(str(t) for t in (term.get("tags") or [])),
                ]
            ).casefold()
            if needle not in haystack:
                continue
        matched.append(term)
    total = len(matched)
    return {
        "query": query,
        "total": total,
        "returned": min(total, limit),
        "truncated": total > limit,
        "terms": matched[:limit],
    }
