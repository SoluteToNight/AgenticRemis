"""Endless Sky integration helpers for provider-independent translation runs."""
from __future__ import annotations

from typing import Any

from scripts.core.game_adapters.endless_sky_rules import validate_entry
from scripts.core.services.endless_sky_project_context import EndlessSkyProjectContextService


def load_es_run_context(project: dict[str, Any], locale: str, db_path: str) -> dict[str, Any]:
    """Load reviewed ES terminology (with disambiguation metadata) and retained policy."""
    service = EndlessSkyProjectContextService(db_path)
    context = service.resolve(project, locale=locale)
    conflict_set = set(context.conflicts)
    renderings_by_surface: dict[str, set[str]] = {}
    raw_items: list[dict[str, Any]] = []

    for entry in context.reviewed_terms:
        translations = entry.get("translations") or {}
        meta = entry.get("metadata") or {}
        detail = meta.get("terminology") or {}
        es_meta = meta.get("endless_sky") or {}
        source = str(meta.get("source_text") or translations.get("en") or "").strip()
        rendering = str(translations.get(locale) or translations.get("zh-CN") or "").strip()
        if not source or not rendering:
            continue
        aliases = [str(a) for a in (entry.get("variants") or {}).get("en", []) if str(a).strip()]
        for surface in (source, *aliases):
            renderings_by_surface.setdefault(surface, set()).add(rendering)
        item: dict[str, Any] = {
            "concept_id": f"es_term:{entry['glossary_id']}:{entry['entry_id']}",
            "source": source,
            "translation": rendering,
            "sense": detail.get("sense") or "",
            "aliases": aliases,
            "context_keys": list(detail.get("context_keys") or []),
            "review_state": detail.get("review_state") or "reviewed",
        }
        if isinstance(es_meta, dict):
            if es_meta.get("tags"):
                item["tags"] = list(es_meta["tags"])
            if es_meta.get("selector"):
                item["selector"] = dict(es_meta["selector"])
            if es_meta.get("policy_aliases"):
                item["policy_aliases"] = list(es_meta["policy_aliases"])
        raw_items.append(item)

    terms: list[dict[str, Any]] = []
    for item in raw_items:
        surfaces = [item["source"], *item.get("aliases", [])]
        conflicting = [s for s in surfaces if s in conflict_set]
        if conflicting:
            item["ambiguous"] = True
            item["disambiguation_required"] = True
            item["conflicting_renderings"] = sorted(
                {r for s in conflicting for r in renderings_by_surface.get(s, ())}
            )
        terms.append(item)

    return {
        "terms": terms,
        "declared_retained": list(context.declared_retained),
        "term_conflicts": list(context.conflicts),
        "glossary_ids": list(context.glossary_ids),
        "reference_root": context.reference_root,
        "config_revision": context.revision,
    }


def validate_es_translation(entry: dict[str, Any], translation: str) -> list[dict[str, Any]]:
    """Run ES structural rules (including es-v2 escape preservation) for translation runs."""
    from scripts.core.game_adapters.contracts import Entry

    source = str(entry.get("source") or "")
    es_entry = Entry(
        key=str(entry.get("key") or entry.get("id") or ""),
        value=source,
        line_number=0,
        metadata={"field_role": str(entry.get("field_role") or "")},
    )
    issues = validate_entry(es_entry, translation)
    return [
        {"code": issue.code, "message": issue.message, "severity": issue.severity}
        for issue in issues
        if issue.blocking or issue.severity == "error"
    ]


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
