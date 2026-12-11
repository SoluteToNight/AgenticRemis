"""Resolve the reviewed terminology and policy shared by every ES operation."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from scripts.core.batch_repository import BatchConflict
from scripts.core.glossary_terminology_service import GlossaryTerminologyService
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError
from scripts.core.game_adapters.endless_sky_rules import RULESET_VERSION


@dataclass
class EndlessSkyProjectContext:
    glossary: dict[str, str]
    declared_retained: list[str]
    reference_root: str
    revision: str
    glossary_ids: list[int]
    conflicts: list[str]
    reviewed_terms: list[dict]
    term_metadata: dict[str, dict[str, Any]] = field(default_factory=dict)

    def projection(self) -> dict:
        return {"config_revision": self.revision, "glossary_ids": self.glossary_ids,
                "term_count": len(self.glossary), "term_conflicts": self.conflicts,
                "declared_retained": self.declared_retained,
                "reference_root": self.reference_root, "ruleset_version": RULESET_VERSION}


class EndlessSkyProjectContextService:
    def __init__(self, db_path: str):
        self.db_path = db_path

    def resolve(self, project: Mapping[str, Any], *, glossary=None,
                declared_retained=None, glossary_id=None, locale="zh-CN",
                reference_root="") -> EndlessSkyProjectContext:
        config = self._config(project)
        policy, retained = self._policy(config, declared_retained)
        terms, ids, conflicts, evidence = self._reviewed_terms(str(project["project_id"]), glossary_id, locale)
        bound_terms = terms.copy()
        if glossary_id is not None:
            bound_terms, _, _, bound_evidence = self._reviewed_terms(str(project["project_id"]), None, locale)
        else:
            bound_evidence = evidence
        terms.update({str(key): str(value) for key, value in dict(glossary or {}).items()})
        root = reference_root or str(policy.get("reference_root") or "")
        if root:
            from scripts.app_settings import resolve_path
            root = resolve_path(root)
        revision = self._revision(terms, bound_terms, policy, retained, evidence, bound_evidence,
                                  self._workspace(project, config))
        term_metadata = self._build_term_metadata(evidence, terms)
        return EndlessSkyProjectContext(terms, retained, root, revision, ids, conflicts, evidence, term_metadata)

    def review_revision(self, project: Mapping[str, Any], *, validate_metadata=False) -> str:
        config = self._config(project)
        policy, retained = self._policy(config)
        try:
            # Read the actual rows in one SQLite snapshot. The cache holds only a
            # derived hash and cannot conceal a glossary edit or binding change.
            inputs = self._glossary_inputs(str(project["project_id"]), None)
            return self._review_revision(
                inputs, json.dumps(policy, sort_keys=True), tuple(retained),
                json.dumps(self._workspace(project, config), sort_keys=True), validate_metadata)
        except (sqlite3.Error, ValueError, TypeError, KeyError, BatchConflict) as exc:
            raise self._terminology_error(exc) from exc

    @staticmethod
    @lru_cache(maxsize=4)
    def _review_revision(inputs, policy, retained, workspace, validate_metadata):
        terms, _, _, evidence = EndlessSkyProjectContextService._collect_terms(inputs, "zh-CN")
        if validate_metadata:
            EndlessSkyProjectContextService._build_term_metadata(evidence, terms)
        return EndlessSkyProjectContextService._revision(
            terms, terms, json.loads(policy), retained, evidence, evidence, json.loads(workspace))

    @staticmethod
    def _revision(terms, bound_terms, policy, retained, evidence, bound_evidence, workspace):
        payload = {"glossary": terms, "bound_glossary": bound_terms, "policy": policy,
                   "declared_retained": retained, "ruleset_version": RULESET_VERSION,
                   "terminology_evidence": evidence, "bound_terminology_evidence": bound_evidence,
                   "workspace": workspace}
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()

    @staticmethod
    def _policy(config, declared_retained=None):
        policy = config.get("endless_sky", {})
        if not isinstance(policy, dict):
            raise EndlessSkyAgentError("es_invalid_project_policy", "Invalid Endless Sky project policy.",
                                      status_code=409)
        retained = policy.get("declared_retained", [])
        if not isinstance(retained, list) or any(not isinstance(item, str) for item in retained):
            raise EndlessSkyAgentError("es_invalid_project_policy", "declared_retained must be a string list.",
                                      status_code=409)
        return policy, sorted(set(retained) | set(declared_retained or ()))

    @staticmethod
    def _workspace(project, config):
        from scripts.app_settings import resolve_path
        directories = config.get("translation_dirs", project.get("translation_dirs", []))
        if not isinstance(directories, list) or any(not isinstance(path, str) for path in directories):
            raise EndlessSkyAgentError("es_invalid_project_policy", "Translation roots must be a path list.", status_code=409)
        return {"project_id": project["project_id"], "game_id": project.get("game_id"),
                "source_root": str(Path(project["source_path"]).resolve()),
                "translation_roots": [str(Path(resolve_path(path)).resolve()) for path in directories],
                "source_language": config.get("source_language", project.get("source_language", "en"))}

    @staticmethod
    def _config(project):
        path = Path(project["source_path"]) / ".remis_project.json"
        if not path.exists():
            return {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            config = payload.get("config", {})
            if not isinstance(config, dict):
                raise ValueError("Project config must be an object.")
            return config
        except (OSError, ValueError, AttributeError) as exc:
            raise EndlessSkyAgentError("es_invalid_project_policy",
                                      "Could not read Endless Sky project configuration.", status_code=409) from exc

    def _reviewed_terms(self, project_id: str, glossary_id: int | None,
                        locale: str):
        try:
            return self._collect_terms(self._glossary_inputs(project_id, glossary_id), locale)
        except (sqlite3.Error, ValueError, TypeError, KeyError, BatchConflict) as exc:
            raise self._terminology_error(exc) from exc

    @staticmethod
    def _terminology_error(exc):
        return EndlessSkyAgentError("es_project_context_unavailable",
                                    "Could not load project terminology: " + str(exc), status_code=409)

    def _glossary_inputs(self, project_id, glossary_id):
        path = Path(self.db_path).resolve()
        inputs = []
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            ids = {int(row[0]) for row in connection.execute(
                "SELECT glossary_id FROM project_glossary_bindings WHERE project_id = ?", (project_id,))}
            if glossary_id is not None:
                ids.add(int(glossary_id))
            for identity in sorted(ids):
                glossary = connection.execute("SELECT game_id, raw_metadata FROM glossaries WHERE glossary_id = ?",
                                              (identity,)).fetchone()
                cursor = connection.execute("SELECT * FROM entries WHERE glossary_id = ? ORDER BY entry_id",
                                            (identity,))
                inputs.append((identity, glossary, tuple(column[0] for column in cursor.description), tuple(cursor)))
        return tuple(inputs)

    @staticmethod
    def _collect_terms(inputs, locale):
        candidates: dict[str, set[str]] = {}
        evidence = []
        ids = []
        for identity, glossary, columns, rows in inputs:
            EndlessSkyProjectContextService._read_glossary(
                identity, glossary, columns, rows, locale, candidates, evidence)
            ids.append(identity)
        conflicts = sorted(term for term, values in candidates.items() if len(values) > 1)
        terms = {term: next(iter(values)) for term, values in candidates.items() if len(values) == 1}
        return terms, ids, conflicts, evidence

    @staticmethod
    def _read_glossary(identity, glossary, columns, rows, locale, candidates, evidence):
        if not glossary or glossary[0] != "endless_sky":
            raise ValueError(f"Glossary {identity} is not an Endless Sky glossary.")
        metadata = json.loads(glossary[1] or "{}")
        if metadata.get("terminology_locale", locale) != locale:
            raise ValueError(f"Glossary {identity} has a different terminology locale.")
        for row in rows:
            record = dict(zip(columns, row))
            for field in ("raw_metadata", "translations", "variants"):
                record[field] = json.loads(record[field] or "{}")
            detail = record["raw_metadata"].get("terminology") or {}
            if not isinstance(detail, dict):
                raise ValueError("Invalid terminology metadata.")
            if detail.get("review_state") not in {"reviewed", "approved"}:
                continue
            terms, _, states = GlossaryTerminologyService._terms([record], locale)
            if not (states.get("reviewed") or states.get("approved")):
                continue
            evidence.append({"glossary_id": identity, "entry_id": record["entry_id"],
                             "translations": record["translations"], "variants": record["variants"],
                             "metadata": record["raw_metadata"]})
            for term in terms:
                for surface in [term.source, *term.aliases]:
                    candidates.setdefault(surface, set()).add(term.translation)

    @staticmethod
    def _build_term_metadata(evidence: list[dict], terms: Mapping[str, str]) -> dict[str, dict[str, Any]]:
        """Extract entity_type, slice origin, and forbidden/superseded forms per term.

        Collects three sources so suffix-dropped edits are never missed:
        1. explicit ``policy.forbidden_forms`` from imported slice records (or detail metadata);
        2. shortened ``previous_translation`` recorded in ``human_review`` / ``model_review``
           (when ``current_translation`` is a substring of ``previous_translation``);
        3. ``entity_type`` and ``origin`` for suffix-residue detection (Planet/System/Ship).
        """
        meta_by_term: dict[str, dict[str, Any]] = {}
        for entry in evidence:
            raw_meta = entry.get("metadata") or {}
            detail = raw_meta.get("terminology") or {}
            if not isinstance(detail, dict):
                continue
            translations = entry.get("translations") or {}
            source_term = str(raw_meta.get("source_text") or translations.get("en") or "")
            if not source_term:
                continue
            surfaces = [source_term, *(entry.get("variants", {}).get("en") or ())]
            origin, entity_type, forbidden = EndlessSkyProjectContextService._term_policy_fields(
                detail, str(terms.get(source_term) or translations.get("zh-CN") or "").strip())
            for surface in surfaces:
                if surface not in terms:
                    continue
                bucket = meta_by_term.setdefault(surface, {})
                if entity_type and not bucket.get("entity_type"):
                    bucket["entity_type"] = entity_type
                if origin and not bucket.get("origin"):
                    bucket["origin"] = origin
                if forbidden:
                    existing = list(bucket.get("forbidden_forms") or ())
                    for item in forbidden:
                        if item not in existing:
                            existing.append(item)
                    bucket["forbidden_forms"] = existing
        return meta_by_term

    @staticmethod
    def _term_policy_fields(detail, current):
        origin = ""
        entity_type = ""
        forbidden: list[str] = []
        for key in detail.get("context_keys") or ():
            if isinstance(key, str) and key.startswith("es-slice:"):
                origin = key[len("es-slice:"):]
                break
        for ref in detail.get("evidence_refs") or ():
            if not isinstance(ref, dict):
                continue
            role = ref.get("role")
            if role == "es_slice_source_record":
                if not origin and isinstance(ref.get("origin"), str):
                    origin = ref["origin"]
                raw_term = ref.get("raw_term")
                if isinstance(raw_term, dict):
                    policy = raw_term.get("policy")
                    if isinstance(policy, dict) and isinstance(policy.get("forbidden_forms"), list):
                        forbidden.extend(str(item) for item in policy["forbidden_forms"] if str(item).strip())
            elif role == "es_slice_effective_selector":
                selector = ref.get("selector")
                if isinstance(selector, dict) and selector.get("entity_type"):
                    entity_type = str(selector["entity_type"])
        if isinstance(detail.get("forbidden_forms"), list):
            forbidden.extend(str(item) for item in detail["forbidden_forms"] if str(item).strip())
        for review_key in ("human_review", "model_review"):
            review = detail.get(review_key)
            if not isinstance(review, dict):
                continue
            prev = review.get("previous_translation")
            if not isinstance(prev, str) or not prev.strip():
                continue
            prev = prev.strip()
            if current and prev != current and current in prev:
                forbidden.append(prev)
        return origin, entity_type, forbidden

    def terminology_evidence(self, project_id, source, owner=""):
        _, _, _, evidence = self._reviewed_terms(project_id, None, "zh-CN")
        return self.select_terminology(evidence, source, owner)

    @staticmethod
    def select_terminology(evidence, source, owner=""):
        related = []
        for entry in evidence:
            translations = entry["translations"]
            term = str(entry["metadata"].get("source_text") or translations.get("en") or "")
            aliases = entry["variants"].get("en", [])
            if term and (term in source or term == owner or any(alias in source for alias in aliases)):
                detail = entry["metadata"].get("terminology", {})
                related.append({"term": term, "rendering": translations.get("zh-CN", ""),
                                "relation": "owner" if term == owner else "direct",
                                "sense": detail.get("sense"), "context_keys": detail.get("context_keys", []),
                                "evidence_refs": detail.get("evidence_refs", []), "aliases": aliases,
                                "review_state": detail.get("review_state"), "entry_id": entry["entry_id"]})
        return related
