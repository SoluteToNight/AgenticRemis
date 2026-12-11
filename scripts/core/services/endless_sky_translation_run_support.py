"""ES-specific incremental filtering, semantic-unit grouping, rich context, and M1 in-place apply."""
from __future__ import annotations

import re
from collections import OrderedDict
from pathlib import Path
from typing import Any

from scripts.core.batch_artifacts import fingerprint
from scripts.core.batch_repository import BatchConflict
from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.endless_sky_lexer import parse_text as lex_es_text
from scripts.core.game_adapters.endless_sky_review_units import _group as es_unit_group
from scripts.core.services.endless_sky_durable_save import EndlessSkyDurableSave
from scripts.core.services.endless_sky_translation_run_adapter import visible_es_source
from scripts.core.services.endless_sky_knowledge_service import EndlessSkyKnowledgeService
from scripts.core.services.endless_sky_project_context import EndlessSkyProjectContextService
from scripts.core.services.endless_sky_save_operations import digest_bytes

_PHRASE_TOKEN_RE = re.compile(r"<([A-Za-z0-9 _'-]+)>")


def enrich_es_snapshot(
    snapshot: dict[str, Any],
    registered_files: list[dict[str, Any]],
    *,
    mode: str,
    declared_retained: set[str],
) -> None:
    """Attach semantic_unit_id, existing target bindings, and incremental selection to an ES snapshot."""
    from scripts.core.services.endless_sky_align_service import load_source_state
    from scripts.core.services.endless_sky_review_requirements import changed_sources

    adapter = EndlessSkyAdapter()
    translation_by_rel = _index_translation_files(adapter, registered_files)
    source_state_files = load_source_state(snapshot["source_root"]).get("files", {})

    for file_item in snapshot["files"]:
        if not file_item["selected"]:
            continue
        rel = file_item["relative_path"]
        # Strip leading data/ if present for matching ES tree-relative path.
        es_rel = rel[5:] if rel.startswith("data/") else rel
        target_info = translation_by_rel.get(es_rel) or translation_by_rel.get(rel)
        target_values: dict[str, str] = {}
        if target_info:
            file_item["target_file_id"] = target_info["file_id"]
            file_item["target_path"] = target_info["file_path"]
            file_item["target_revision"] = target_info["target_revision"]
            target_values = target_info["values"]

        # Map each entry to its ES semantic unit using the review unit grouper.
        nodes, _ = lex_es_text(file_item["content"])
        by_path = {node.node_path: node for node in nodes}
        doc = adapter.parse_text(file_item["content"], Path(file_item["path"]), {"relative_path": es_rel})
        unit_by_key = {
            entry.key: f"{kind}:{addr}"
            for entry in doc.entries
            for kind, addr in (es_unit_group(entry, by_path),)
        }
        expected_sources = source_state_files.get(es_rel) or source_state_files.get(rel) or {}
        changed_keys = set(changed_sources(doc, expected_sources).keys()) if expected_sources else set()

        selected_entries: list[dict[str, Any]] = []
        skipped_count = 0
        for entry in file_item["entries"]:
            entry["semantic_unit_id"] = unit_by_key.get(entry["key"], f"text:{entry['key']}")
            current = target_values.get(entry["key"])
            if current is not None:
                entry["current_translation"] = current
            if entry["key"] in changed_keys:
                entry["source_changed"] = True
            if mode == "incremental" and entry["key"] not in changed_keys and _is_already_translated(entry, current, declared_retained):
                skipped_count += 1
                continue
            selected_entries.append(entry)

        file_item["entries"] = selected_entries
        file_item["skipped_already_translated"] = skipped_count


def _index_translation_files(adapter: EndlessSkyAdapter, registered_files: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for item in registered_files:
        if item.get("file_type") != "translation":
            continue
        path = Path(item["file_path"])
        if not path.is_file():
            continue
        raw = path.read_bytes()
        doc = adapter.parse_text(raw.decode("utf-8"), path)
        rel = doc.metadata["relative_path"]
        indexed[rel] = {
            "file_id": item["file_id"],
            "file_path": str(path.resolve()),
            "target_revision": digest_bytes(raw),
            "values": {e.key: e.value for e in doc.entries},
        }
    return indexed


def _is_already_translated(entry: dict[str, Any], current: str | None, declared_retained: set[str]) -> bool:
    if current is None:
        return False
    source = str(entry.get("source") or "")
    if not source:
        return True
    if not current.strip():
        return entry.get("field_role") in {"word", "phrase_word"}
    if current != source:
        return True
    if source in declared_retained:
        return True
    return not any(char.isalpha() for char in visible_es_source(source))


def group_es_entries_by_unit(entries: list[dict[str, Any]], settings: dict[str, Any]):
    """Pack ES entries into batches without splitting semantic units (descriptions/phrases/etc.)."""
    units: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
    for entry in entries:
        unit_id = str(entry.get("semantic_unit_id") or entry["id"])
        units.setdefault(unit_id, []).append(entry)

    max_entries = int(settings["group_size"])
    max_chars = int(settings["max_group_chars"])
    batch: list[dict[str, Any]] = []
    chars = 0
    for unit_entries in units.values():
        unit_chars = sum(len(e["source"]) + len(e["context"]) for e in unit_entries)
        if batch and (len(batch) + len(unit_entries) > max_entries or chars + unit_chars > max_chars):
            yield batch
            batch, chars = [], 0
        if len(unit_entries) > max_entries or unit_chars > max_chars:
            # Oversized single unit: yield it in contiguous chunks keeping unit identity intact.
            chunk: list[dict[str, Any]] = []
            chunk_chars = 0
            for e in unit_entries:
                esize = len(e["source"]) + len(e["context"])
                if chunk and (len(chunk) >= max_entries or chunk_chars + esize > max_chars):
                    yield chunk
                    chunk, chunk_chars = [], 0
                chunk.append(e)
                chunk_chars += esize
            if chunk:
                yield chunk
            continue
        batch.extend(unit_entries)
        chars += unit_chars
    if batch:
        yield batch


def build_phrase_index(source_root: str) -> dict[str, list[str]]:
    """Build a lightweight read-only index of Phrase definitions for cross-file context."""
    root = Path(source_root)
    adapter = EndlessSkyAdapter()
    phrases: dict[str, list[str]] = {}
    for resource in adapter.discover(root, {}).resources:
        try:
            text = resource.path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if "phrase " not in text:
            continue
        nodes, _ = lex_es_text(text)
        current_phrase: str | None = None
        for node in nodes:
            if not node.parent_path:
                current_phrase = node.tokens[1].text if node.key == "phrase" and len(node.tokens) >= 2 else None
            elif current_phrase and node.tokens and node.key not in ("word", "phrase", "replace"):
                bucket = phrases.setdefault(current_phrase, [])
                if len(bucket) < 12:
                    bucket.append(node.tokens[0].text)
    return phrases


def build_es_batch_evidence(
    project: dict[str, Any],
    file_rel: str,
    entries: list[dict[str, Any]],
    matched_terms: list[dict[str, Any]],
    *,
    reference_root: str,
    phrase_index: dict[str, list[str]],
) -> dict[str, Any]:
    """Attach bounded ES reference docs (翻译依据), TM precedents, and Phrase definitions."""
    knowledge = EndlessSkyKnowledgeService()
    es_rel = file_rel[5:] if file_rel.startswith("data/") else file_rel
    combined_source = "\n".join(e["source"] for e in entries)
    related = [{"term": t["source"]} for t in matched_terms if t.get("source")]
    first_role = str(entries[0].get("field_role") or "") if entries else ""
    evidence = knowledge.for_entry(project, es_rel, combined_source, first_role, related, reference_root=reference_root)

    # Bounded exact-source precedents across batch entries (up to 10 total).
    precedents: list[dict[str, Any]] = []
    for entry in entries:
        if len(precedents) >= 10:
            break
        try:
            matches = knowledge.tm.context_matches(entry["source"], str(entry.get("field_role") or ""), limit=2)
        except (OSError, ValueError):
            break
        for m in matches:
            precedents.append({"entry_id": entry["id"], "source": entry["source"], **m})

    # Cross-file Phrase runtime references for <...> tokens in this batch.
    referenced_phrases: dict[str, list[str]] = {}
    for token in _PHRASE_TOKEN_RE.findall(combined_source):
        if token in phrase_index and token not in referenced_phrases and len(referenced_phrases) < 15:
            referenced_phrases[token] = phrase_index[token][:8]

    return {
        "reference_material": [
            {"name": r["name"], "available": r.get("available", False), "excerpt": r.get("excerpt", ""), "truncated": r.get("truncated", False)}
            for r in evidence["reference_material"]
            if r.get("excerpt")
        ],
        "precedents": precedents,
        "runtime_phrases": referenced_phrases,
        "reference_only": True,
    }


async def plan_es_in_place_apply(
    run: dict[str, Any],
    snapshot: dict[str, Any],
    translations: dict[str, str],
    manager,
    db_path: str,
) -> dict[str, Any]:
    """Build an immutable M1 in-place apply plan targeting existing registered zh_cn/ files."""
    project = await manager.get_project(run["project_id"])
    if not project:
        raise BatchConflict("project_not_found", "Project not found.", 404)
    settings = EndlessSkyProjectContextService(db_path).resolve(project, locale=run["settings"]["target_locale"])
    file_plans: list[dict[str, Any]] = []
    for file_item in snapshot["files"]:
        if not file_item["selected"] or not file_item["entries"]:
            continue
        target_id = file_item.get("target_file_id")
        target_path = file_item.get("target_path")
        if not target_id or not target_path or not Path(target_path).is_file():
            raise BatchConflict(
                "es_target_file_missing",
                f"No registered ES translation file found for {file_item['relative_path']}; use new_output apply_mode or import the translation tree first.",
            )
        live_target_rev = digest_bytes(Path(target_path).read_bytes())
        if file_item.get("target_revision") and live_target_rev != file_item["target_revision"]:
            raise BatchConflict("es_target_stale", f"Target file {file_item['relative_path']} changed after the run was created.")
        entries_patch = [
            {"key": e["key"], "translation": translations[e["id"]]}
            for e in file_item["entries"]
            if e["id"] in translations
        ]
        file_plans.append({
            "file_id": target_id,
            "relative_path": file_item["relative_path"],
            "target_path": target_path,
            "base_revision": live_target_rev,
            "source_revision": file_item["sha256"],
            "entries": entries_patch,
        })
    plan_id = "es_run_apply_" + fingerprint([run["id"], settings.revision, [
        (fp["file_id"], fp["base_revision"], fp["source_revision"], len(fp["entries"])) for fp in file_plans
    ]])[:24]
    return {
        "id": plan_id,
        "run_id": run["id"],
        "project_id": run["project_id"],
        "apply_mode": "in_place_es",
        "config_revision": settings.revision,
        "target_locale": run["settings"]["target_locale"],
        "file_ids": [fp["file_id"] for fp in file_plans],
        "file_plans": file_plans,
        "entry_count": sum(len(fp["entries"]) for fp in file_plans),
    }


async def execute_es_in_place_apply(
    plan: dict[str, Any],
    approved: bool,
    manager,
    archive,
) -> dict[str, Any]:
    """Execute an M1 in-place apply plan via EndlessSkyDurableSave (restartable + rollbackable)."""
    if not approved:
        raise BatchConflict("approval_required", "Applying translations requires explicit authorization.")
    from scripts.core.services.proofreading_service import ProofreadingService

    project = await manager.get_project(plan["project_id"])
    if not project:
        raise BatchConflict("project_not_found", "Project not found.", 404)
    proofreading = ProofreadingService(project_manager=manager, archive_manager=archive)
    saver = EndlessSkyDurableSave(proofreading, project)
    operation_ids: list[str] = []
    output_paths: list[str] = []
    saved_entries = 0
    for fp in plan["file_plans"]:
        result = await saver.save(
            file_id=fp["file_id"],
            target=fp["target_path"],
            entries=fp["entries"],
            base_revision=fp["base_revision"],
            source_revision=fp["source_revision"],
            config_revision=plan["config_revision"],
            idempotency_key=f"{plan['id']}:{fp['file_id']}",
        )
        operation_ids.append(result["operation_id"])
        output_paths.append(fp["target_path"])
        saved_entries += len(result["saved_keys"])
    return {
        "operation_ids": operation_ids,
        "output_paths": output_paths,
        "archived_entries": saved_entries,
    }
