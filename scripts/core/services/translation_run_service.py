"""Provider-independent translation runs over frozen Remis project sources."""
import asyncio
import time
from pathlib import Path

from scripts.core.batch_apply_service import BatchApplyService
from scripts.core.batch_artifacts import fingerprint
from scripts.core.batch_prompts import relevant_terms
from scripts.core.batch_repository import BatchConflict
from scripts.core.batch_sources import freeze_sources, language_configuration, require_current_sources

from scripts.core.game_adapters.translation_run_policy import run_policy_for_game

from .translation_run_batches import TranslationRunBatches
from .translation_run_terminology import query_run_terminology


class TranslationRunService:
    def __init__(self, repository, artifacts, manager, archive, output_root, terms, project_guard=None, db_path=None):
        self.repository, self.artifacts, self.manager, self.terms = repository, artifacts, manager, terms
        self.archive, self.db_path = archive, db_path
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
        release, terms = self._terms(request, snapshot, settings["target_locale"])
        policy = run_policy_for_game(snapshot["game_id"])
        if settings["mode"] not in policy.modes or settings["apply_mode"] not in policy.apply_modes:
            raise BatchConflict("unsupported_translation_run_mode", "This game adapter does not support the requested run mode.", 400)
        prepared = await policy.prepare(self.manager, self.db_path, snapshot, settings)
        terms = [*terms, *prepared.terms]
        source_artifact = self.artifacts.put(snapshot)
        revision = fingerprint([snapshot["game_id"], snapshot["source_locale"], snapshot["source_column"],
                                [(file["relative_path"], file["sha256"]) for file in snapshot["files"]]])
        identity_parts = policy.identity_parts(settings, release, prepared.state)
        identity = fingerprint([1, request.source_version, source_artifact, *identity_parts])
        job = {"id": "translation_run_" + identity, "project_id": request.project_id,
               "source_version": request.source_version, "source_revision": revision, "fingerprint": identity,
               "source_artifact": source_artifact, "settings": settings, "term_release": release,
               "terms_artifact": self.artifacts.put(terms) if terms else None, policy.state_key: prepared.state,
               "game_id": snapshot["game_id"], "adapter_id": snapshot["adapter_id"],
               "source_locale": snapshot["source_locale"], "created_at": time.time(), "apply_status": "not_applied"}
        try:
            self.get(job["id"])
        except BatchConflict as error:
            if error.status != 404:
                raise
            await asyncio.to_thread(self._store_batches, job, snapshot, settings, terms, policy, prepared.project)
        return await self.status(job["id"])

    def _terms(self, request, snapshot, locale):
        if not request.term_release_id:
            return None, []
        release, terms = self.terms.get(request.term_release_id, snapshot["game_id"], locale)
        if release["maturity"] == "provisional" and not request.allow_provisional_terms:
            raise BatchConflict("provisional_terms_require_choice", "Acknowledge provisional terminology explicitly.")
        return release, terms

    def _store_batches(self, job, snapshot, settings, terms, policy, project):
        evidence = policy.batch_evidence(snapshot, job[policy.state_key], project)
        batches = []
        for file in snapshot["files"]:
            if not file["selected"]:
                continue
            for group in policy.group_entries(file["entries"], settings):
                entries = [{key: entry[key] for key in policy.entry_keys if key in entry} for entry in group]
                matched = relevant_terms(terms, entries, game_id=snapshot["game_id"])
                document = {"file": file["relative_path"], "entries": entries, "terms": matched}
                if evidence:
                    document.update(evidence(file["relative_path"], entries, matched))
                ref = self.artifacts.put(document)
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
        summary.update(self._policy_metadata(run))
        if run["apply_status"] == "applied":
            summary.update(output_paths=run["output_paths"], archived_entries=run["archived_entries"])
            if run.get("operation_ids"):
                summary["operation_ids"] = run["operation_ids"]
        return summary

    @staticmethod
    def _policy_metadata(run):
        key = run_policy_for_game(run["game_id"]).state_key
        return {key: run[key]} if run.get(key) else {}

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
        return {**payload, "source_locale": run["source_locale"], "target_locale": run["settings"]["target_locale"],
                "game_id": run["game_id"], "style_guide": run["settings"]["style_guide"], **self._policy_metadata(run)}

    def terminology(self, run_id, query="", limit=50):
        run = self.get(run_id)
        terms = self.artifacts.get(run["terms_artifact"]) if run.get("terms_artifact") else []
        if not terms and run.get("term_release") and not run.get("terms_artifact"):
            _, terms = self.terms.get(run["term_release"]["id"], run["game_id"], run["settings"]["target_locale"])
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
            return self._preview(run, self.repository.get(existing_plan, "apply"))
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
        try:
            mode = run["settings"].get("apply_mode", "new_output")
            if mode == "new_output":
                journal = await self.apply_service.plan(run, run, snapshot, collection)
            else:
                policy = run_policy_for_game(run["game_id"])
                self._require_apply_mode(policy, mode)
                plan = await policy.plan_apply(run, snapshot, values, self.manager, self.db_path)
                journal = self.repository.put("apply", {**plan, "apply_mode": mode})
        except BatchConflict as error:
            self.repository.update(run_id, {"apply_plan_error": error.code})
            raise
        self.repository.update(run_id, {"ready_apply_plan_id": journal["id"], "apply_plan_error": None})
        return self._preview(run, journal)

    @staticmethod
    def _require_apply_mode(policy, mode):
        if mode not in policy.apply_modes:
            raise BatchConflict("unsupported_translation_run_mode", "This game adapter cannot apply the stored run.", 409)

    def _preview(self, run, journal):
        mode = journal.get("apply_mode", "new_output")
        if mode != "new_output":
            policy = run_policy_for_game(run["game_id"])
            self._require_apply_mode(policy, mode)
            return policy.preview_apply(journal)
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
        mode = journal.get("apply_mode", "new_output")
        if mode == "new_output":
            await self.apply_service.apply(run, journal, request.approved)
        else:
            if not request.approved:
                raise BatchConflict("approval_required", "Applying translations requires explicit authorization.")
            policy = run_policy_for_game(run["game_id"])
            self._require_apply_mode(policy, mode)
            outcome = await policy.apply(journal, self.manager, self.archive)
            self.repository.update(run_id, {
                **outcome, "apply_status": "applied", "apply_plan_id": journal["id"],
            })
        return await self.status(run_id)
