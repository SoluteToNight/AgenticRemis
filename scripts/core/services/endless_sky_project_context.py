"""Resolve the reviewed terminology and policy shared by every ES operation."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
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
        policy = config.get("endless_sky", {})
        if not isinstance(policy, dict):
            raise EndlessSkyAgentError("es_invalid_project_policy", "Invalid Endless Sky project policy.",
                                      status_code=409)
        retained = policy.get("declared_retained", [])
        if not isinstance(retained, list) or any(not isinstance(item, str) for item in retained):
            raise EndlessSkyAgentError("es_invalid_project_policy", "declared_retained must be a string list.",
                                      status_code=409)
        retained = sorted(set(retained) | set(declared_retained or ()))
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
        payload = {"glossary": terms, "bound_glossary": bound_terms, "policy": policy,
                   "declared_retained": retained, "ruleset_version": RULESET_VERSION,
                   "terminology_evidence": evidence, "bound_terminology_evidence": bound_evidence,
                   "workspace": self._workspace(project, config)}
        revision = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        return EndlessSkyProjectContext(terms, retained, root, revision, ids, conflicts, evidence)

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
        path = Path(self.db_path).resolve()
        try:
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only=ON")
                connection.execute("BEGIN")
                ids = {int(row[0]) for row in connection.execute(
                    "SELECT glossary_id FROM project_glossary_bindings WHERE project_id = ?", (project_id,))}
                if glossary_id is not None:
                    ids.add(int(glossary_id))
                candidates: dict[str, set[str]] = {}
                evidence = []
                for identity in sorted(ids):
                    self._read_glossary(connection, identity, locale, candidates, evidence)
        except (sqlite3.Error, ValueError, TypeError, KeyError, BatchConflict) as exc:
            raise EndlessSkyAgentError("es_project_context_unavailable",
                                      "Could not load project terminology: " + str(exc), status_code=409) from exc
        conflicts = sorted(term for term, values in candidates.items() if len(values) > 1)
        terms = {term: next(iter(values)) for term, values in candidates.items() if len(values) == 1}
        return terms, sorted(ids), conflicts, evidence

    @staticmethod
    def _read_glossary(connection, identity, locale, candidates, evidence):
        glossary = connection.execute("SELECT game_id, raw_metadata FROM glossaries WHERE glossary_id = ?",
                                      (identity,)).fetchone()
        if not glossary or glossary["game_id"] != "endless_sky":
            raise ValueError(f"Glossary {identity} is not an Endless Sky glossary.")
        metadata = json.loads(glossary["raw_metadata"] or "{}")
        if metadata.get("terminology_locale", locale) != locale:
            raise ValueError(f"Glossary {identity} has a different terminology locale.")
        rows = connection.execute("SELECT * FROM entries WHERE glossary_id = ? ORDER BY entry_id",
                                  (identity,)).fetchall()
        for row in rows:
            record = dict(row)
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
