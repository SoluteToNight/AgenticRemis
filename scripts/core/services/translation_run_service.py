"""Provider-independent translation runs over frozen Remis project sources."""
import asyncio
import time
from pathlib import Path

from scripts.core.batch_apply_service import BatchApplyService
from scripts.core.batch_artifacts import fingerprint
from scripts.core.batch_prompts import group_entries, relevant_terms
from scripts.core.batch_repository import BatchConflict
from scripts.core.batch_sources import freeze_sources, language_configuration, require_current_sources

from .endless_sky_translation_run_adapter import load_es_run_context, query_run_terminology
from .endless_sky_translation_run_support import (
    build_es_batch_evidence,
    build_phrase_index,
    enrich_es_snapshot,
    execute_es_in_place_apply,
    group_es_entries_by_unit,
    plan_es_in_place_apply,
)
from .translation_run_batches import TranslationRunBatches


class TranslationRunService:
    def __init__(self, repository, artifacts, manager, archive, output_root, terms, project_guard=None, db_path=None):
        self.repository, self.artifacts, self.manager, self.archive, self.terms = repository, artifacts, manager, archive, terms
        self.db_path = db_path
        self.workers = TranslationRunBatches(repository, artifacts)
        self.apply_service = BatchApplyService(repository, artifacts, manager, archive, output_root, project_guard)

    async def create(self, request):
        if not request.source_version.strip():
            raise BatchConflict("source_version_required", "Supply a source version label.", 400)
        try:
            request.style_guide.encode("utf-8")
            request.source_version.encode("utf-8")
            snapshot = await freeze_sources(self.manager, request)
        except UnicodeEncodeError:
            raise BatchConflict("invalid_translation_context", "Version and style text must be valid Unicode.", 400) from None
        except OSError:
            raise BatchConflict("source_unavailable", "A registered source could not be read.") from None
        settings = request.model_dump(exclude={"project_id", "source_version", "file_ids", "allow_provisional_terms"})
        settings["target_locale"] = language_configuration(request.target_locale, request.game_language_slot)["code"]
        release, terms, es_policy = await self._terms(request, snapshot, settings["target_locale"])
        project = await self.manager.get_project(request.project_id)
        if snapshot["game_id"] == "endless_sky":
            registered = await self.manager.get_project_files(request.project_id)
            declared = set((es_policy or {}).get("declared_retained") or ())
            enrich_es_snapshot(snapshot, registered, mode=settings["mode"], declared_retained=declared)
            if not any(f["entries"] for f in snapshot["files"] if f["selected"]):
                raise BatchConflict("no_pending_es_entries", "All selected Endless Sky entries are already translated and up to date.", 409)
        source_artifact = self.artifacts.put(snapshot)
        terms_artifact = self.artifacts.put(terms) if terms else None
        revision = fingerprint([snapshot["game_id"], snapshot["source_locale"], snapshot["source_column"],
                                [(file["relative_path"], file["sha256"]) for file in snapshot["files"]]])
        identity = fingerprint([1, request.source_version, source_artifact, settings, release, es_policy])
        job = {"id": "translation_run_" + identity, "project_id": request.project_id,
               "source_version": request.source_version, "source_revision": revision, "fingerprint": identity,
               "source_artifact": source_artifact, "terms_artifact": terms_artifact, "es_policy": es_policy,
               "settings": settings, "term_release": release,
               "game_id": snapshot["game_id"], "adapter_id": snapshot["adapter_id"],
               "source_locale": snapshot["source_locale"], "created_at": time.time(), "apply_status": "not_applied"}
        try:
            self.get(job["id"])
        except BatchConflict as error:
            if error.status != 404:
                raise
            await asyncio.to_thread(self._store_batches, job, snapshot, settings, terms, project)
        return await self.status(job["id"])

    async def _terms(self, request, snapshot, locale):
        release, terms = None, []
        if request.term_release_id:
            release, terms = self.terms.get(request.term_release_id, snapshot["game_id"], locale)
            if release["maturity"] == "provisional" and not request.allow_provisional_terms:
                raise BatchConflict("provisional_terms_require_choice", "Acknowledge provisional terminology explicitly.")
        es_policy = None
        if snapshot["game_id"] == "endless_sky":
            db_path = self.db_path
            if not db_path:
                from scripts.app_settings import REMIS_DB_PATH
                db_path = REMIS_DB_PATH
            project = await self.manager.get_project(request.project_id)
            if project and Path(db_path).exists():
                es_ctx = load_es_run_context(project, locale, str(db_path))
                terms = [*terms, *es_ctx["terms"]]
                es_policy = {
                    "declared_retained": es_ctx["declared_retained"],
                    "term_conflicts": es_ctx["term_conflicts"],
                    "glossary_ids": es_ctx["glossary_ids"],
                    "reference_root": es_ctx["reference_root"],
                    "config_revision": es_ctx["config_revision"],
                }
        return release, terms, es_policy

    def _store_batches(self, job, snapshot, settings, terms, project=None):
        is_es = snapshot["game_id"] == "endless_sky"
        phrase_index = build_phrase_index(snapshot["source_root"]) if is_es else {}
        ref_root = str((job.get("es_policy") or {}).get("reference_root") or "")
        entry_keys = ("id", "key", "source", "context", "quote", "kind", "field_role",
                      "semantic_unit_id", "current_translation", "source_changed")
        batches = []
        for file in snapshot["files"]:
            if not file["selected"] or not file["entries"]:
                continue
            grouper = group_es_entries_by_unit if is_es else group_entries
            for group in grouper(file["entries"], settings):
                entries = [{key: entry[key] for key in entry_keys if key in entry} for entry in group]
                matched = relevant_terms(terms, entries, game_id=snapshot["game_id"])
                batch_doc = {"file": file["relative_path"], "entries": entries, "terms": matched}
                if is_es and project:
                    batch_doc["es_evidence"] = build_es_batch_evidence(
                        project, file["relative_path"], entries, matched,
                        reference_root=ref_root, phrase_index=phrase_index,
                    )
                ref = self.artifacts.put(batch_doc)
                batches.append((ref, len(entries)))
        self.repository.create(job, batches)

    def get(self, run_id):
        return self.repository.get(run_id, "job")

    def list(self, project_id, limit, offset):
        runs = self.repository.list_jobs(project_id, limit, offset)
        return {"runs": [self._summary(run) for run in runs], "limit": limit, "offset": offset}

    def _summary(self, run):
        summary = {key: run[key] for key in ("id", "project_id", "source_version", "source_revision", "game_id",
                                             "source_locale", "created_at", "apply_status")}
        summary.update(target_locale=run["settings"]["target_locale"], progress=self.repository.progress(run["id"]))
        if run.get("es_policy"):
            summary["es_policy"] = run["es_policy"]
        if run["apply_status"] == "applied":
            summary.update(output_paths=run["output_paths"], archived_entries=run["archived_entries"])
            if run.get("operation_ids"):
                summary["operation_ids"] = run["operation_ids"]
        return summary

    async def status(self, run_id):
        run = self.get(run_id)
        result = self._summary(run)
        progress, stage = result["progress"], run["apply_status"]
        blockers = []
        actions = []
        source_check = "pending"
        if progress["pending"]:
            blockers.append("pending_entries")
        if progress["needs_review"]:
            blockers.append("review_required")
            actions.append("resolve_review")
        if progress["problem_batches"]:
            actions.append("inspect_problems")
        if progress["claimable_batches"]:
            actions.append("claim_batch")
        if progress["leased_batches"]:
            actions.append("wait_for_workers")
        if not blockers and stage != "applied":
            try:
                await self._require_current(self.artifacts.get(run["source_artifact"]))
                source_check = "current"
            except BatchConflict as error:
                source_check = "blocked"
                blockers.append(error.code)
        ready_plan = run.get("ready_apply_plan_id")
        if not blockers and stage != "applied":
            if stage in ("in_progress", "recovery_required"):
                actions.append("recover_apply")
                ready_plan = run["apply_plan_id"]
            elif run.get("apply_plan_error") and not ready_plan:
                blockers.append(run["apply_plan_error"])
                actions.append("retry_plan_apply")
            else:
                actions.append("apply" if ready_plan else "plan_apply")
        result.update(apply_ready=not blockers and stage == "not_applied", can_apply="apply" in actions,
                      apply_blockers=blockers,
                      source_check=source_check if stage != "applied" else "verified_on_apply",
                      apply_plan_id=ready_plan, allowed_actions=actions)
        return result

    async def _require_current(self, snapshot):
        try:
            await require_current_sources(self.manager, snapshot)
        except OSError:
            raise BatchConflict("source_unavailable", "A registered source could not be read.") from None

    def claim(self, run_id, request):
        self.get(run_id)
        return {"run_id": run_id, "claim": self.repository.claim(run_id, request.lease_seconds)}

    def read_batch(self, run_id, batch_id, request):
        run = self.get(run_id)
        payload = self.workers.read(run_id, batch_id, request.lease_token)
        result = {**payload, "source_locale": run["source_locale"], "target_locale": run["settings"]["target_locale"],
                  "game_id": run["game_id"], "style_guide": run["settings"]["style_guide"]}
        if run.get("es_policy"):
            result["es_policy"] = run["es_policy"]
        return result

    def terminology(self, run_id, query="", limit=50):
        run = self.get(run_id)
        terms = self.artifacts.get(run["terms_artifact"]) if run.get("terms_artifact") else []
        return {"run_id": run_id, **query_run_terminology(terms, query, limit=limit)}

    def problems(self, run_id, limit, offset):
        self.get(run_id)
        rows = self.repository.problem_batches(run_id, limit, offset)
        return {"batches": [{"batch_id": batch_id, "entries": [
            {"entry_id": key, "codes": item["codes"], "needs_review": item["review"]} for key, item in problems.items()
        ]} for batch_id, problems in rows], "limit": limit, "offset": offset}

    async def plan_apply(self, run_id):
        run = self.get(run_id)
        existing_plan = run.get("apply_plan_id") or run.get("ready_apply_plan_id")
        if existing_plan:
            if run["apply_status"] != "applied":
                await self._require_current(self.artifacts.get(run["source_artifact"]))
            return self._preview(self.repository.get(existing_plan, "apply"))
        progress = self.repository.progress(run_id)
        if progress["accepted"] != progress["entries"]:
            raise BatchConflict("translation_run_incomplete", "Finish validation and resolve outstanding review items before applying.")
        snapshot = self.artifacts.get(run["source_artifact"])
        await self._require_current(snapshot)
        values = self.repository.translations(run_id)
        collection = {"translations": values, "complete_file_ids": [file["file_id"] for file in snapshot["files"] if file["selected"]]}
        if len(values) != progress["entries"]:
            raise BatchConflict("translation_run_integrity_error", "Stored translations do not match the frozen version.")
        run = self.repository.update(run_id, {"collection_artifact": self.artifacts.put(collection)})
        if run["settings"].get("apply_mode") == "in_place_es" and run["game_id"] == "endless_sky":
            db_path = self.db_path
            if not db_path:
                from scripts.app_settings import REMIS_DB_PATH
                db_path = REMIS_DB_PATH
            plan = await plan_es_in_place_apply(run, snapshot, values, self.manager, str(db_path))
            journal = self.repository.put("apply", plan)
            self.repository.update(run_id, {"ready_apply_plan_id": journal["id"], "apply_plan_error": None})
            return self._preview(journal)
        try:
            journal = await self.apply_service.plan(run, run, snapshot, collection)
        except BatchConflict as error:
            self.repository.update(run_id, {"apply_plan_error": error.code})
            raise
        self.repository.update(run_id, {"ready_apply_plan_id": journal["id"], "apply_plan_error": None})
        return self._preview(journal)

    def _preview(self, journal):
        if journal.get("apply_mode") == "in_place_es":
            return {
                "apply_plan_id": journal["id"],
                "apply_mode": "in_place_es",
                "file_ids": journal["file_ids"],
                "target_paths": [fp["target_path"] for fp in journal["file_plans"]],
                "target_locale": journal["target_locale"],
                "entry_count": journal["entry_count"],
                "config_revision": journal["config_revision"],
                "requires_approval": True,
            }
        values = self.artifacts.get(journal["collection_artifact"])["translations"]
        return {"apply_plan_id": journal["id"], "file_ids": journal["file_ids"],
                "output_directory": str(Path(journal["final_parent"]) / journal["target_locale"]),
                "target_locale": journal["target_locale"],
                "entry_count": len(values), "archive_overwrite_count": sum(
                    prior is not None and prior != values[key] for key, prior in journal["archive_before"].items()),
                "requires_approval": True}

    async def apply(self, run_id, request):
        run = self.get(run_id)
        journal = self.repository.get(request.apply_plan_id, "apply")
        if request.apply_plan_id != run.get("ready_apply_plan_id"):
            raise BatchConflict("apply_plan_mismatch", "Apply plan belongs to another run.")
        if journal.get("apply_mode") == "in_place_es":
            outcome = await execute_es_in_place_apply(journal, request.approved, self.manager, self.archive)
            self.repository.update(run_id, {
                "apply_status": "applied",
                "apply_plan_id": journal["id"],
                "output_paths": outcome["output_paths"],
                "archived_entries": outcome["archived_entries"],
                "operation_ids": outcome["operation_ids"],
            })
            return await self.status(run_id)
        await self.apply_service.apply(run, journal, request.approved)
        return await self.status(run_id)
