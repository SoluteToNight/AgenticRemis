"""Provider-free external reviewer workflow; results do not write translations."""
from __future__ import annotations

from pathlib import Path

from scripts.core.batch_artifacts import BatchArtifacts, fingerprint
from scripts.core.batch_repository import BatchConflict
from scripts.core.endless_sky_coverage_repository import EndlessSkyCoverageRepository
from scripts.core.services.endless_sky_save_operations import EndlessSkySaveOperations
from scripts.core.services.endless_sky_review_snapshots import EndlessSkyReviewSnapshots
from scripts.core.services.endless_sky_review_evidence import EndlessSkyReviewEvidence
from scripts.core.services.endless_sky_review_runtime import EndlessSkyReviewRuntime
from scripts.core.services.proofreading_service import ProofreadingConflictError
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError


async def _inline(function, *args):
    return function(*args)


class EndlessSkyReviewService:
    def __init__(self, agent, storage):
        self.agent = agent
        storage = Path(storage)
        self.repository = EndlessSkyCoverageRepository(storage / "batch.sqlite")
        self.artifacts = BatchArtifacts(storage / "artifacts")
        self.snapshots = EndlessSkyReviewSnapshots(agent, self.artifacts)
        self.evidence = EndlessSkyReviewEvidence(agent, self.artifacts)

    def batch(self, project_id, batch_id):
        batch = self.repository.get(batch_id, "es_review_batch")
        if batch["project_id"] != project_id:
            raise BatchConflict("review_batch_not_found", "Batch does not belong to this project.", 404)
        return {**batch, "counts": self.repository.counts(batch_id)}

    def task(self, project_id, task_id):
        task = self.repository.task(task_id)
        if task["project_id"] != project_id:
            raise BatchConflict("review_task_not_found", "Task does not belong to this project.", 404)
        return task

    async def create(self, project_id, key, actor, file_scope=None, member_keys=None):
        request_digest = fingerprint([project_id, actor, file_scope,
                                      sorted(member_keys) if member_keys is not None else None])
        identity = "es_batch_" + fingerprint([project_id, key])
        try:
            existing = self.batch(project_id, identity)
        except BatchConflict as exc:
            if exc.status != 404:
                raise
        else:
            if existing["request_fingerprint"] != request_digest:
                raise BatchConflict("review_batch_idempotency_conflict", "Batch key has another requested scope.")
            return existing
        scan = await self.agent.scan(project_id, file_scope)
        if scan["failed_files"]:
            raise BatchConflict("review_scope_incomplete", "Repair failed scope files before creating review tasks.")
        project = await self.agent._project(project_id)
        with EndlessSkySaveOperations(project).guard():
            EndlessSkySaveOperations(project).require_available("")
            tasks = await self._freeze_files(project, scan["scanned_files"], member_keys)
            payload = {"request_fingerprint": request_digest, "actor": actor,
                       "file_scope": file_scope, "member_keys": sorted(member_keys or []), "task_count": len(tasks),
                       "scope_snapshot": fingerprint(tasks)}
            batch = self.repository.create_batch(project_id, key, payload, tasks)
        return self.batch(project_id, batch["id"])

    async def _freeze_files(self, project, files, member_keys):
        settings = self.agent.project_context.resolve(project)
        term_catalog = self.evidence.project(project["project_id"], settings.reviewed_terms)
        runtime = EndlessSkyReviewRuntime(self.agent._adapter(), project, self.artifacts)
        selected, found = set(member_keys or []), set()
        tasks = []
        for record in files:
            file = await self.snapshots.file(project["project_id"], record["file_id"])
            references, reference_deps = self.evidence.file(project, file["file_name"], settings.reference_root)
            for unit in file["units"].values():
                keys = {member["key"] for member in unit["members"]}
                if member_keys is not None and not keys & selected:
                    continue
                found.update(keys & selected)
                contexts = {digest: file["contexts"][digest] for digest in unit["context_artifacts"]}
                runtime_context = runtime.freeze(unit, contexts)
                dependencies = [*runtime_context["dependencies"], *reference_deps]
                frozen = self.snapshots.freeze(file, unit, settings, dependencies)
                runtime_index = {key: value for key, value in runtime_context.items()
                                 if key not in {"definitions", "related", "dependencies"}}
                runtime_index["definitions_catalog"] = self.artifacts.put(runtime_context.get("definitions", []))
                runtime_index["related_catalog"] = self.artifacts.put(runtime_context.get("related", []))
                runtime_catalog = self.artifacts.put(runtime_index)
                frozen.update(term_catalog=term_catalog, reference_catalog=references,
                              runtime_catalog=runtime_catalog)
                frozen["baseline"] = fingerprint([frozen["baseline"], term_catalog, references, runtime_catalog])
                tasks.append({"unit_id": unit["unit_id"], "artifact_ref": self.artifacts.put(frozen)})
        if selected != found:
            raise BatchConflict("review_member_not_found", "Requested member keys do not all bind in the selected scope.", 422)
        if not tasks:
            raise BatchConflict("review_empty_scope", "Scope contains no reviewable units.", 422)
        return tasks

    def _context_page(self, project_id, task_id, offset, limit):
        task = self.task(project_id, task_id)
        frozen = self.artifacts.get(task["artifact_ref"])
        return task, frozen, self.snapshots.context(frozen, offset, limit)

    def _context_response(self, task, frozen, context, project, independent_archive):
        context.update(self.evidence.context(
            frozen, context["members"], project, independent_archive=independent_archive))
        return {"task": task, "context": context}

    async def context(self, project_id, task_id, offset=0, limit=100, *, run_sync=_inline):
        task, frozen, context = await run_sync(self._context_page, project_id, task_id, offset, limit)
        project = await self.agent._project(project_id)
        return await run_sync(self._context_response, task, frozen, context, project, run_sync is not _inline)

    async def claim(self, project_id, batch_id, reviewer, session_id, lease_seconds=900):
        self.batch(project_id, batch_id)
        project = await self.agent._project(project_id)
        cache = {}
        with EndlessSkySaveOperations(project).guard():
            EndlessSkySaveOperations(project).require_available("")
            while True:
                task = self.repository.claim(batch_id, reviewer, session_id, lease_seconds)
                if task is None:
                    return {"task": None, "counts": self.repository.counts(batch_id)}
                frozen = self.artifacts.get(task["artifact_ref"])
                try:
                    await self.snapshots.current(frozen, cache, validation_only=True)
                except BatchConflict as exc:
                    if exc.code not in {"review_baseline_stale", "review_dependency_stale"}:
                        raise
                    self.repository.transition(task["id"], {"leased"}, "conflict")
                    continue
                except EndlessSkyAgentError as exc:
                    if exc.code not in {"es_file_not_found", "es_source_not_bound", "es_file_not_translation"}:
                        raise
                    self.repository.transition(task["id"], {"leased"}, "conflict")
                    continue
                except (ProofreadingConflictError, ValueError, FileNotFoundError):
                    self.repository.transition(task["id"], {"leased"}, "conflict")
                    continue
                return await self.context(project_id, task["id"])

    async def submit(self, project_id, task_id, reviewer, session_id, attempt, action,
                     patch, reviewed_keys, reason, baseline, key, reviewed_pages=None):
        task = self.task(project_id, task_id)
        request_digest = fingerprint([task_id, reviewer, session_id, attempt, action, patch,
                                      sorted(reviewed_keys), reason, baseline, reviewed_pages or []])
        prior = self.repository.find_result(project_id, key)
        if prior:
            if prior["request_fingerprint"] != request_digest:
                raise BatchConflict("review_result_idempotency_conflict", "Result key has another request.")
            return prior
        frozen = self.artifacts.get(task["artifact_ref"])
        if baseline != frozen["baseline"]:
            raise BatchConflict("review_context_mismatch", "Use the frozen baseline returned with this task.")
        values = self.snapshots.validate_result(frozen, action, patch, reviewed_keys, reason, reviewed_pages)
        project = await self.agent._project(project_id)
        with EndlessSkySaveOperations(project).guard():
            EndlessSkySaveOperations(project).require_available("")
            stale = None
            try:
                await self.snapshots.current(frozen, validation_only=True)
            except (BatchConflict, ProofreadingConflictError, EndlessSkyAgentError, ValueError, OSError) as exc:
                stale = str(exc)
            payload = {"action": action, "reason": reason, "member_patch": patch, "values": values,
                       "baseline": baseline, "snapshot_ref": task["artifact_ref"],
                       "request_fingerprint": request_digest, "stale": stale,
                       "reviewed_pages": reviewed_pages or [],
                       "disposition": "conflict" if stale else {
                           "defer": "deferred", "flag_conflict": "conflict"}.get(action, "submitted")}
            return self.repository.submit(task_id, reviewer, session_id, attempt, payload, key)

    async def accept(self, project_id, batch_id, key, actor, task_ids=None):
        self.batch(project_id, batch_id)
        request_digest = fingerprint([batch_id, actor, sorted(task_ids) if task_ids is not None else None])
        receipt_id = "es_accept_" + fingerprint([batch_id, key])
        try:
            prior = self.repository.get(receipt_id, "es_review_acceptance")
        except BatchConflict as exc:
            if exc.status != 404:
                raise
        else:
            if prior["request_fingerprint"] != request_digest:
                raise BatchConflict("review_accept_idempotency_conflict", "Acceptance key has another request.")
            return prior
        project = await self.agent._project(project_id)
        selected, cache = {}, {}
        with EndlessSkySaveOperations(project).guard():
            EndlessSkySaveOperations(project).require_available("")
            tasks = [self.task(project_id, task_id) for task_id in task_ids] if task_ids is not None else self.repository.all_tasks(batch_id, {"submitted"})
            for task in tasks:
                if task["batch_id"] != batch_id or task["status"] not in {"submitted", "accepted"}:
                    raise BatchConflict("review_accept_invalid_state", "Accept only submitted results in this batch.")
                result = self.repository.result(task["result_id"])
                frozen = self.artifacts.get(task["artifact_ref"])
                await self.snapshots.current(frozen, cache, validation_only=True)
                if result["snapshot_ref"] != task["artifact_ref"]:
                    raise BatchConflict("review_result_snapshot_changed", "Result belongs to another frozen snapshot.")
                if result.get("stale") or result["action"] not in {"accept_current", "set_translation"}:
                    raise BatchConflict("review_accept_conflict", "Deferred or conflicted results cannot be accepted.")
                selected[task["id"]] = result["id"]
            if not selected:
                raise BatchConflict("review_no_submitted_results", "No submitted results were selected.", 422)
            return self.repository.accept(batch_id, key, request_digest, selected, actor)

    async def retract(self, project_id, task_id, actor, reason):
        task = self.task(project_id, task_id)
        project = await self.agent._project(project_id)
        with EndlessSkySaveOperations(project).guard():
            EndlessSkySaveOperations(project).require_available("")
            frozen = self.artifacts.get(task["artifact_ref"])
            await self.snapshots.current(frozen, validation_only=True)
            return self.repository.retract(task_id, reason, actor)

    def runtime_context(self, project_id, task_id, digest, offset=0, limit=100):
        task = self.task(project_id, task_id)
        frozen = self.artifacts.get(task["artifact_ref"])
        runtime = self.snapshots.runtime(frozen)
        allowed = [*runtime["definitions"], *runtime.get("related", [])]
        if digest not in allowed:
            raise BatchConflict("review_context_not_bound", "Runtime artifact is not part of this task.", 404)
        context = self.artifacts.get(digest)
        offset, limit = max(0, offset), max(1, min(limit, 500))
        total = max(len(context["source_nodes"]), len(context.get("target_nodes", [])))
        return {**{key: value for key, value in context.items() if key not in {"source_nodes", "target_nodes"}},
                "source_nodes": context["source_nodes"][offset:offset + limit],
                "target_nodes": context.get("target_nodes", [])[offset:offset + limit],
                "offset": offset, "total": total, "next_offset": offset + limit if offset + limit < total else None,
                "truncated": offset != 0 or limit < total}

    def dependencies(self, project_id, task_id, offset=0, limit=100):
        task = self.task(project_id, task_id)
        frozen = self.artifacts.get(task["artifact_ref"])
        runtime = self.snapshots.runtime(frozen)
        dependencies = self.snapshots.dependencies(frozen)
        offset, limit = max(0, offset), max(1, min(limit, 500))
        total = max(len(dependencies), len(runtime.get("definitions", [])), len(runtime.get("related", [])))
        return {"dependencies": dependencies[offset:offset + limit],
                "definitions": runtime.get("definitions", [])[offset:offset + limit],
                "related": runtime.get("related", [])[offset:offset + limit], "offset": offset, "total": total,
                "next_offset": offset + limit if offset + limit < total else None,
                "truncated": offset != 0 or limit < total}

    def terminology(self, project_id, task_id, query, offset=0, limit=100):
        task = self.task(project_id, task_id)
        frozen = self.artifacts.get(task["artifact_ref"])
        catalog = self.artifacts.get(frozen["term_catalog"])
        selected = []
        for entry in catalog:
            terms = [*entry["translations"].values(), *entry["variants"].get("en", [])]
            if any(query.casefold() in str(term).casefold() for term in terms):
                source = str(entry["metadata"].get("source_text") or entry["translations"].get("en") or "")
                selected.extend({**item, "relation": "lookup"} for item in
                                self.agent.project_context.select_terminology([entry], source, source))
        return {"terms": selected[offset:offset + limit], "offset": offset, "limit": limit,
                "total": len(selected), "frozen": True}
