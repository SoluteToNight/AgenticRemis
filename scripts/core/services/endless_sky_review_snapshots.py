"""Freeze and validate complete review units using the existing ES bindings."""
from __future__ import annotations

from pathlib import Path

from scripts.core.batch_artifacts import fingerprint
from scripts.core.batch_repository import BatchConflict
from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.endless_sky_review_discovery import locate_review_translation
from scripts.core.game_adapters.endless_sky_review_units import build_review_units, REVIEW_CONTEXT_VERSION
from scripts.core.game_adapters.endless_sky_rules import RULESET_VERSION, validate_entry
from scripts.core.game_adapters.proofreading import _binding, _verify_frozen_source
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError
from scripts.core.services.endless_sky_review_parse_cache import source_document, validation_topology
from scripts.core.services.endless_sky_save_operations import digest_bytes


class EndlessSkyReviewSnapshots:
    def __init__(self, agent, artifacts):
        self.agent = agent
        self.artifacts = artifacts

    async def file(self, project_id, file_id, cache=None, *, validation_only=False, file_hint=None):
        if cache is not None and file_id in cache:
            return cache[file_id]
        project, record = await self._translation_file(project_id, file_id, file_hint)
        return self.read_file(project, record, cache, validation_only=validation_only)

    async def _translation_file(self, project_id, file_id, hint):
        if hint:
            from scripts.app_settings import resolve_path
            from scripts.core.services.project_version_context import read_project_sidecar
            project = await self.agent._project(project_id)
            config = read_project_sidecar(project["source_path"]).get("config")
            roots = config.get("translation_dirs") if isinstance(config, dict) else None
            if (isinstance(roots, list) and len(roots) == 1 and isinstance(roots[0], str) and roots[0]
                    and project.get("translation_dirs") == [resolve_path(roots[0])]):
                record = locate_review_translation(project, file_id, hint)
                if record is not None:
                    return project, record
        return await self.agent._translation_file(project_id, file_id)

    def read_file(self, project, record, cache=None, *, validation_only=False):
        file_id = record["file_id"]
        if cache is not None and file_id in cache:
            return cache[file_id]
        target = Path(record["file_path"])
        if not target.resolve().is_relative_to(self.agent._target_root(project).resolve()):
            raise BatchConflict("review_file_outside_project", "Review file is outside the registered translation tree.")
        relative = self.agent._file_identity(self.agent._target_root(project), target)
        adapter = self.agent._adapter()
        source, language, _ = _binding(project, target, adapter)
        cached_validation = validation_only and type(adapter) is EndlessSkyAdapter
        _verify_frozen_source(adapter, target, source,
                              read_document=source_document if cached_validation else None)
        source_bytes, target_bytes = source.read_bytes(), target.read_bytes()
        if cached_validation:
            units, contexts = validation_topology(source, target, relative, source_bytes, target_bytes)
            self.artifacts.ensure_review_topologies(contexts)
            result = {"project": project, "record": record, "file_name": relative,
                      "target_path": target, "target_revision": digest_bytes(target_bytes),
                      "source_revision": digest_bytes(source_bytes), "units": units}
            if cache is not None:
                cache[file_id] = result
            return result
        options = {"relative_path": relative}
        source_doc = adapter.parse_text(source_bytes.decode("utf-8"), source, options)
        target_doc = adapter.parse_text(target_bytes.decode("utf-8"), target, options)
        built = build_review_units(source_doc, target_doc)
        for digest, context in built["contexts"].items():
            if self.artifacts.put(context) != digest:
                raise BatchConflict("review_context_integrity", "Context artifact identity mismatch.")
        result = {"project": project, "record": record, "source_path": source, "target_path": target,
                  "source_doc": source_doc, "target_doc": target_doc, "file_name": relative,
                  "source_revision": digest_bytes(source_bytes), "target_revision": digest_bytes(target_bytes),
                  "language": language, "units": {unit["unit_id"]: unit for unit in built["units"]}}
        result["contexts"] = built["contexts"]
        if cache is not None:
            cache[file_id] = result
        return result

    def freeze(self, file, unit, settings, dependencies=None):
        dependency_catalog = self.artifacts.put(dependencies or [])
        return {"project_id": file["project"]["project_id"], "file_id": file["record"]["file_id"],
                "source_root": file["project"]["source_path"], "game_id": file["project"].get("game_id"),
                "source_language": file["project"].get("source_language", "en"),
                "file_name": file["file_name"], "unit": unit,
                "source_revision": file["source_revision"], "target_revision": file["target_revision"],
                "config_revision": settings.revision, "ruleset_version": RULESET_VERSION,
                "context_version": REVIEW_CONTEXT_VERSION, "dependency_catalog": dependency_catalog,
                "baseline": fingerprint([unit["baseline"], file["source_revision"], settings.revision,
                                          dependency_catalog, REVIEW_CONTEXT_VERSION])}

    def dependencies(self, frozen):
        return self.artifacts.get(frozen["dependency_catalog"]) if frozen.get("dependency_catalog") else frozen.get("dependencies", [])

    def runtime(self, frozen):
        runtime = self.artifacts.get(frozen["runtime_catalog"]) if frozen.get("runtime_catalog") else frozen.get("runtime_context", {})
        if runtime.get("definitions_catalog"):
            runtime["definitions"] = self.artifacts.get(runtime["definitions_catalog"])
            runtime["related"] = self.artifacts.get(runtime["related_catalog"])
        return runtime

    async def current(self, frozen, cache=None, allowed_updates=None, *, validation_only=False):
        from scripts.core.services.endless_sky_review_runtime import require_dependencies
        require_dependencies(self.dependencies(frozen), allowed_updates,
                             cache=cache.setdefault("_dependencies", {}) if cache is not None else None)
        file = await self.file(frozen["project_id"], frozen["file_id"], cache,
                               validation_only=validation_only,
                               file_hint=frozen.get("file_name") if validation_only else None)
        settings_cache = cache.setdefault("_settings", {}) if cache is not None else {}
        if frozen["project_id"] not in settings_cache:
            context = self.agent.project_context
            settings_cache[frozen["project_id"]] = (
                self._validation_revision(file["project"]) if validation_only
                else context.resolve(file["project"]))
        settings = settings_cache[frozen["project_id"]]
        revision = settings if validation_only else settings.revision
        unit_id = frozen["unit"]["unit_id"]
        baseline = file["units"].get(unit_id, {}).get("baseline")
        if (baseline != frozen["unit"]["baseline"]
                or file["source_revision"] != frozen["source_revision"]
                or revision != frozen["config_revision"]
                or frozen["context_version"] != REVIEW_CONTEXT_VERSION
                or frozen["ruleset_version"] != RULESET_VERSION):
            raise BatchConflict("review_baseline_stale", "Source, members, context or project policy changed.")
        return file, settings

    def _validation_revision(self, project):
        context = self.agent.project_context
        try:
            return context.review_revision(project, validate_metadata=True)
        except (EndlessSkyAgentError, OSError, ValueError, TypeError, KeyError):
            # Preserve the full resolver's error ordering for malformed policy.
            return context.resolve(project).revision

    def validate_result(self, frozen, action, patch, reviewed_keys, reason, reviewed_pages=None):
        if not reason.strip():
            raise BatchConflict("review_reason_required", "Record the review reason.", 422)
        unit = frozen["unit"]
        keys = {member["key"] for member in unit["members"]}
        if set(patch) - keys:
            raise BatchConflict("review_member_unknown", "Patch contains a member outside the frozen group.", 422)
        if action in {"defer", "flag_conflict"}:
            if patch:
                raise BatchConflict("review_deferred_patch", "Deferred results cannot also modify translations.", 422)
            return {}
        self._require_confirmation(frozen, reviewed_keys, reviewed_pages or [])
        if action == "accept_current" and patch:
            raise BatchConflict("review_accept_has_patch", "Accept-current must preserve every member.", 422)
        values = {member["key"]: member["target"] for member in unit["members"]}
        values.update(patch)
        from scripts.core.game_adapters.contracts import Entry
        failures = []
        for member in unit["members"]:
            entry = Entry(member["key"], member["source"], member["source_line"],
                          {"allow_empty": member["allow_empty"]})
            failures.extend(finding for finding in validate_entry(entry, values[member["key"]]) if finding.blocking)
        if failures:
            raise BatchConflict("review_structural_rejected", "; ".join(
                f"{finding.key}: {finding.error_code}" for finding in failures), 422)
        return values

    @staticmethod
    def _require_confirmation(frozen, reviewed_keys, pages):
        members = frozen["unit"]["members"]
        if pages:
            if reviewed_keys:
                raise BatchConflict("review_confirmation_mixed", "Use member keys or page receipts, not both.", 422)
            covered = set()
            for page in pages:
                offset, count = page["offset"], page["count"]
                selected = members[offset:offset + count]
                expected = fingerprint([frozen["baseline"], offset, selected])
                if count < 1 or offset < 0 or len(selected) != count or page["digest"] != expected:
                    raise BatchConflict("review_page_receipt_invalid", "Page receipt does not match the frozen content.", 422)
                covered.update(range(offset, offset + count))
            complete = covered == set(range(len(members)))
        else:
            keys = {member["key"] for member in members}
            complete = len(reviewed_keys) == len(set(reviewed_keys)) and set(reviewed_keys) == keys
        if not complete:
            raise BatchConflict("review_members_incomplete", "Confirm every frozen group member before submission.", 422)

    def context(self, frozen, offset=0, limit=100):
        unit = frozen["unit"]
        offset, limit = max(0, offset), max(1, min(limit, 500))
        members = unit["members"][offset:offset + limit]
        summary = {key: value for key, value in unit.items() if key not in {"members", "truncated"}}
        runtime = self.runtime(frozen)
        projected = {key: value for key, value in runtime.items() if key not in {"definitions", "related", "dependencies"}}
        for field in ("definitions", "related"):
            projected[field] = runtime.get(field, [])[:100]
            projected[field + "_count"] = len(runtime.get(field, []))
        projected["truncated"] = any(projected[field + "_count"] > 100 for field in ("definitions", "related"))
        return {**summary, "baseline": frozen["baseline"], "file_id": frozen["file_id"],
                "source_revision": frozen["source_revision"], "config_revision": frozen["config_revision"],
                "members": members, "offset": offset, "limit": limit,
                "member_page_receipt": {"offset": offset, "count": len(members),
                                        "digest": fingerprint([frozen["baseline"], offset, members])} if members else None,
                "next_offset": offset + len(members) if offset + len(members) < unit["member_count"] else None,
                "truncated": offset != 0 or len(members) != unit["member_count"],
                "dependency_count": len(self.dependencies(frozen)), "runtime_context": projected}

    def root_context(self, frozen, digest, offset=0, limit=100):
        if digest not in frozen["unit"]["context_artifacts"]:
            raise BatchConflict("review_context_not_bound", "Artifact is not part of this task.", 404)
        context = self.artifacts.get(digest)
        offset, limit = max(0, offset), max(1, min(limit, 500))
        total = max(len(context["source_topology"]), len(context["target_topology"]), len(context["members"]))
        return {"artifact_ref": digest, "offset": offset, "total": total,
                "source_topology": context["source_topology"][offset:offset + limit],
                "target_topology": context["target_topology"][offset:offset + limit],
                "members": context["members"][offset:offset + limit],
                "next_offset": offset + limit if offset + limit < total else None,
                "truncated": offset != 0 or limit < total}
