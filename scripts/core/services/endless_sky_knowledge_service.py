"""Bounded, read-only project evidence for reviewers and translation prompts."""
from __future__ import annotations

import json
import re
from pathlib import Path

from scripts.core.services.tm_reference_service import TmReferenceService
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError


class EndlessSkyKnowledgeService:
    def __init__(self, tm=None, reviewed_lookup=None):
        self.tm = tm or TmReferenceService()
        self.reviewed_lookup = reviewed_lookup

    def for_entry(self, project, file_name, source, field_role, related_terms,
                  reference_root="") -> dict:
        references = self._references(project, file_name, reference_root)
        budget = 6000
        needles = [item["term"] for item in related_terms]
        needles.extend(re.findall(r"[A-Za-z]{4,}", source))
        for item in references:
            path = Path(item["path"]) if item.get("path") else None
            item["available"] = bool(path and path.is_file())
            item["excerpt"] = ""
            if not item["available"] or budget <= 0:
                continue
            try:
                if path.stat().st_size > 2_000_000:
                    item["error"] = "reference_too_large"
                    continue
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                item["error"] = "reference_unreadable"
                continue
            excerpt = self._excerpt(text, needles, min(2000, budget))
            item.update(excerpt=excerpt, truncated=excerpt != text)
            budget -= len(excerpt)
        try:
            history = self.tm.context_matches(source, field_role, limit=3)
            history_status = "available" if history else "no_match"
        except (OSError, ValueError):
            history, history_status = [], "unavailable"
        current, current_status = [], "no_match"
        if self.reviewed_lookup:
            try:
                current = self.reviewed_lookup(project, source, field_role)
                current_status = "available" if current else "no_match"
            except (OSError, ValueError, EndlessSkyAgentError):
                current_status = "unavailable"
        return {"reference_material": references, "historical_translations": history,
                "history_status": history_status, "reference_only": True,
                "reviewed_translations": current, "current_review_status": current_status}

    @staticmethod
    def _references(project, file_name, reference_root):
        namespace = Path(file_name.split("/", 1)[0]).stem.lower()
        namespace = {"successor": "successors", "wanderers": "wanderer"}.get(namespace, namespace)
        names = list(dict.fromkeys([f"{namespace}_翻译依据.md", "general_翻译依据.md",
                                   "universal_翻译依据.md"]))
        registered = {}
        report = Path(project["source_path"]) / ".remis_terminology_import_report.json"
        if report.is_file():
            try:
                payload = json.loads(report.read_text(encoding="utf-8"))
                registered = {item["name"]: item["path"]
                              for item in payload.get("reference_material", {}).get("registered", [])}
            except (OSError, ValueError, TypeError, KeyError):
                registered = {}
        return [{"name": name, "path": str(Path(reference_root) / name) if reference_root
                 else registered.get(name)} for name in names]

    @staticmethod
    def _excerpt(text, needles, limit):
        if len(text) <= limit:
            return text
        paragraphs = text.split("\n\n")
        needles = {needle.casefold() for needle in needles if needle}
        scores = [sum(needle in folded for needle in needles) for folded in map(str.casefold, paragraphs)]
        ranked = sorted(enumerate(paragraphs), key=lambda pair: -scores[pair[0]])
        chosen = []
        remaining = limit
        for position, paragraph in ranked:
            if remaining <= 2:
                break
            selected = paragraph[:remaining - 2]
            chosen.append((position, selected))
            remaining -= len(selected) + 2
        return "\n\n".join(value for _, value in sorted(chosen))
