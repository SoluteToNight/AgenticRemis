"""Exact, reference-only examples from still-current Remis review receipts."""
import sqlite3

from scripts.core.services.endless_sky_review_storage import review_storage_for
from scripts.core.services.endless_sky_review_coverage import EndlessSkyReviewCoverage
from scripts.core.services.endless_sky_archive_binding import EndlessSkyArchiveBinding
from scripts.core.services.endless_sky_save_operations import EndlessSkySaveOperations
from scripts.core.services.endless_sky_save_operations import digest_bytes
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError
from scripts.core.services.proofreading_service import ProofreadingConflictError


def reviewed_examples(agent, project, source, field_role="", locale="zh-CN", limit=3):
    return ReviewedExampleLookup(agent, project, locale).find(source, field_role, limit)


def _candidate_rows(path, project_id, source, field_role, locale):
    if not path.is_file():
        return []
    try:
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as connection:
            connection.row_factory = sqlite3.Row
            return connection.execute(
                "SELECT * FROM es_review_examples WHERE project_id=? AND source=? AND locale=? "
                "AND (?='' OR field_role=? OR field_role='') ORDER BY reviewed_at DESC,member_key",
                (project_id, source, locale, field_role, field_role)).fetchall()
    except sqlite3.Error:
        return []


class ReviewedExampleLookup:
    """Share current-review verification within a single context request."""

    def __init__(self, agent, project, locale="zh-CN", *, independent_archive=False):
        self.agent, self.project, self.locale = agent, project, locale
        self.storage = review_storage_for(agent.proofreading.project_manager)
        self.cache, self.verified = {}, {}
        self.coverage = None
        self.independent_archive = independent_archive

    def _prepare(self):
        agent, project = self.agent, self.project
        coverage = EndlessSkyReviewCoverage(agent, self.storage)
        self.index = coverage.repository.coverage(project["project_id"])
        self.requirements = coverage.repository.requirements(project["project_id"])
        self.revision = agent.project_context.review_revision(project)
        archive = EndlessSkyArchiveBinding(
            agent.proofreading.archive_manager, project, EndlessSkySaveOperations(project).root, readonly=True)
        self.archive_values = archive.read_committed_values if self.independent_archive else archive.values
        self.coverage = coverage

    def _verify(self, row, entry):
        receipt = self.coverage.artifacts.get(row["receipt_ref"])
        if receipt["config_revision"] != self.revision:
            return None
        target = self.agent._target_root(self.project) / row["file_name"]
        file = self.coverage.snapshots.read_file(
            self.project, {"file_id": row["file_id"], "file_path": str(target)}, self.cache, validation_only=True)
        unit = file["units"].get(row["unit_id"])
        if not unit or self.coverage._invalid(entry, self.project, file, unit, self.revision, self.archive_values, self.cache):
            return None
        if any(member["key"] in self.requirements and self.requirements[member["key"]]["source_hash"] ==
               digest_bytes(member["source"].encode("utf-8")) for member in unit["members"]):
            return None
        return unit, {member["key"]: member for member in unit["members"]}, receipt

    def find(self, source, field_role="", limit=3):
        if not source:
            return []
        rows = _candidate_rows(
            self.storage / "batch.sqlite", self.project["project_id"], source, field_role, self.locale)
        if not rows:
            return []
        if self.coverage is None:
            self._prepare()
        examples, seen = [], set()
        for row in rows:
            entry = self.index.get(row["unit_id"])
            if not entry or entry["receipt_ref"] != row["receipt_ref"]:
                continue
            try:
                unit_id = row["unit_id"]
                if unit_id not in self.verified:
                    self.verified[unit_id] = self._verify(row, entry)
                verified = self.verified[unit_id]
                if verified is None:
                    continue
                unit, members, receipt = verified
                member = members.get(row["member_key"])
                if not member or member["source"] != source or member["target"] != row["target"]:
                    continue
                identity = (source, member["target"], unit["root_identity"])
                if identity not in seen:
                    seen.add(identity)
                    examples.append({"source": source, "target": member["target"], "field_role": member["field_role"],
                                     "root_type": unit["root_type"], "root_identity": unit["root_identity"],
                                     "file_name": row["file_name"], "result_id": entry["result_id"],
                                     "reviewer": receipt["reviewer"], "reference_only": True,
                                     "origin": "remis_current_review"})
                if len(examples) >= max(1, min(limit, 10)):
                    break
            except (ValueError, OSError, KeyError, EndlessSkyAgentError, ProofreadingConflictError):
                continue
        return examples
