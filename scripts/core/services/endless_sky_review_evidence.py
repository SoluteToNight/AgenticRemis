"""Content-addressed policy and reference evidence for frozen review tasks."""
from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
import re

from scripts.core.services.endless_sky_save_operations import digest_bytes
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError
from scripts.core.services.endless_sky_review_examples import ReviewedExampleLookup


@lru_cache(maxsize=4)
def _decode_catalog(payload):
    return json.loads(payload.decode("utf-8"))


class EndlessSkyReviewEvidence:
    def __init__(self, agent, artifacts):
        self.agent, self.artifacts = agent, artifacts

    def project(self, project_id, evidence=None):
        if evidence is None:
            _, _, _, evidence = self.agent.project_context._reviewed_terms(project_id, None, "zh-CN")
        return self.artifacts.put(evidence)

    def file(self, project, file_name, reference_root=""):
        references = self.agent.knowledge._references(project, file_name, reference_root)
        documents, dependencies = [], []
        for reference in references:
            item = dict(reference)
            path = Path(item["path"]) if item.get("path") else None
            item["available"] = bool(path and path.is_file())
            if item["available"]:
                raw = path.read_bytes()
                dependencies.append({"path": str(path.resolve()), "hash": digest_bytes(raw), "role": "reference"})
                if len(raw) > 2_000_000:
                    item["error"] = "reference_too_large"
                else:
                    item["text_artifact"] = self.artifacts.put({"text": raw.decode("utf-8")})
            documents.append(item)
        return self.artifacts.put(documents), dependencies

    def context(self, frozen, members, project=None, *, independent_archive=False):
        source = "\n".join(member["source"] for member in members)
        payload = self.artifacts.read_verified(frozen["term_catalog"])
        catalog = _decode_catalog(payload) if len(payload) <= 8_000_000 else json.loads(payload.decode("utf-8"))
        terms = deepcopy(self.agent.project_context.select_terminology(catalog, source, frozen["unit"]["root_identity"]))
        needles = [item["term"] for item in terms] + re.findall(r"[A-Za-z]{4,}", source[:20000])
        references, remaining = [], 6000
        for item in self.artifacts.get(frozen["reference_catalog"]):
            projected = {key: value for key, value in item.items() if key != "text_artifact"}
            if item.get("text_artifact"):
                text = self.artifacts.get(item["text_artifact"])["text"]
                excerpt = self.agent.knowledge._excerpt(text, needles, min(2000, remaining)) if remaining else ""
                projected.update(excerpt=excerpt, truncated=excerpt != text)
                remaining -= len(excerpt)
            references.append(projected)
        historical, seen, current, current_status = [], set(), [], "no_match"
        lookup = None
        for member in members[:10]:
            if project and self.agent.knowledge.reviewed_lookup and len(current) < 3:
                try:
                    if lookup is None:
                        lookup = ReviewedExampleLookup(self.agent, project, independent_archive=independent_archive)
                    examples = lookup.find(member["source"], member["field_role"])
                    current.extend(examples[:3 - len(current)])
                except (ValueError, OSError, EndlessSkyAgentError):
                    current_status = "unavailable"
            try:
                matches = self.agent.knowledge.tm.context_matches(member["source"], member["field_role"], limit=3)
            except (OSError, ValueError):
                matches = []
            for match in matches:
                if match["tm_variant_id"] not in seen and len(historical) < 3:
                    seen.add(match["tm_variant_id"])
                    historical.append({**match, "entry_key": member["key"]})
        return {"related_terms": terms, "reference_material": references,
                "historical_translations": historical, "history_reference_only": True,
                "reviewed_translations": current,
                "current_review_status": "available" if current else current_status,
                "related_terms_scope": "returned_members_and_owner"}
