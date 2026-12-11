"""Bind Endless Sky’s translation rules to the shared Agent run workflow."""
from pathlib import Path

from scripts.core.batch_repository import BatchConflict
from scripts.core.services.endless_sky_translation_run_adapter import (
    load_es_run_context,
    validate_es_translation,
    visible_es_source,
)
from scripts.core.services.endless_sky_translation_run_support import (
    build_es_batch_evidence,
    build_phrase_index,
    enrich_es_snapshot,
    execute_es_in_place_apply,
    group_es_entries_by_unit,
    plan_es_in_place_apply,
)

from .translation_run_policy import RunPreparation, TranslationRunPolicy


def _project_database(db_path):
    if db_path is None:
        from scripts.app_settings import REMIS_DB_PATH
        return str(REMIS_DB_PATH)
    return str(db_path)


def _collapse_snippet(value, *, limit=160, from_end=False):
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    if len(text) <= limit:
        return text
    return ("..." + text[-(limit - 3):]) if from_end else (text[: limit - 3] + "...")


def _format_entry_context(relative, entry, csv_context):
    if csv_context:
        return f"{relative}:{entry.line_number} {csv_context}"
    meta = entry.metadata if isinstance(entry.metadata, dict) else {}
    details = []
    for key in ("root_type", "root_name", "field_role", "owner", "passage", "kind", "slot", "speaker", "label"):
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            details.append(f"{key}={value.strip()}")
    quote = meta.get("quote")
    if isinstance(quote, str) and quote:
        details.append(f"quote={quote}")
    before = _collapse_snippet(meta.get("context_before"), limit=160, from_end=True)
    after = _collapse_snippet(meta.get("context_after"), limit=140, from_end=False)
    if before:
        details.append(f"before={before}")
    if after:
        details.append(f"after={after}")
    return f"{relative}:{entry.line_number} {' | '.join(details)}".rstrip()


class EndlessSkyRunPolicy(TranslationRunPolicy):
    state_key = "es_policy"
    modes = frozenset({"full", "incremental"})
    apply_modes = frozenset({"new_output", "in_place_es"})
    entry_keys = (*TranslationRunPolicy.entry_keys, "quote", "kind", "field_role",
                  "semantic_unit_id", "current_translation", "source_changed")

    def identity_parts(self, settings, release, state):
        # Preserve the input to the historical ES run ID calculation.
        return [settings, release, state]

    def entry_context(self, relative, entry, context):
        return _format_entry_context(relative, entry, context)

    def entry_metadata(self, entry):
        field_role = (entry.metadata or {}).get("field_role")
        return {"field_role": field_role} if field_role else {}

    def visible_text(self, source):
        return visible_es_source(source)

    def validate_entry(self, entry, translation):
        return validate_es_translation(entry, translation)

    def allows_empty(self, entry):
        return not entry["source"].strip() or entry.get("field_role") in {"word", "phrase_word"}

    def retains_source(self, entry, state):
        return entry["source"] in ((state or {}).get("declared_retained") or ())

    async def prepare(self, manager, db_path, snapshot, settings):
        db_path = _project_database(db_path)
        project = await manager.get_project(snapshot["project_id"])
        terms, state = [], None
        if project and Path(db_path).is_file():
            state = load_es_run_context(project, settings["target_locale"], db_path)
            terms = state.pop("terms")
        files = await manager.get_project_files(snapshot["project_id"])
        declared = set((state or {}).get("declared_retained") or ())
        enrich_es_snapshot(snapshot, files, mode=settings["mode"], declared_retained=declared)
        if not any(file["entries"] for file in snapshot["files"] if file["selected"]):
            raise BatchConflict("no_pending_es_entries", "All selected Endless Sky entries are already translated and up to date.")
        return RunPreparation(terms=terms, state=state, project=project)

    def group_entries(self, entries, settings):
        return group_es_entries_by_unit(entries, settings)

    def batch_evidence(self, snapshot, state, project):
        if not project:
            return None
        phrase_index = build_phrase_index(snapshot["source_root"])
        reference_root = str((state or {}).get("reference_root") or "")

        def build(relative, entries, terms):
            return {"es_evidence": build_es_batch_evidence(
                project, relative, entries, terms, reference_root=reference_root,
                phrase_index=phrase_index,
            )}

        return build

    async def plan_apply(self, run, snapshot, translations, manager, db_path):
        return await plan_es_in_place_apply(run, snapshot, translations, manager, _project_database(db_path))

    def preview_apply(self, journal):
        return {
            "apply_plan_id": journal["id"], "apply_mode": journal["apply_mode"],
            "file_ids": journal["file_ids"],
            "target_paths": [file["target_path"] for file in journal["file_plans"]],
            "target_locale": journal["target_locale"], "entry_count": journal["entry_count"],
            "config_revision": journal["config_revision"], "requires_approval": True,
        }

    async def apply(self, journal, manager, archive):
        return await execute_es_in_place_apply(journal, True, manager, archive)
