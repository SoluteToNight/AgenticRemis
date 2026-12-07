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
    if not source:
        return []
    storage = review_storage_for(agent.proofreading.project_manager)
    path = storage / "batch.sqlite"
    if not path.is_file():
        return []
    try:
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM es_review_examples WHERE project_id=? AND source=? AND locale=? "
                "AND (?='' OR field_role=? OR field_role='') ORDER BY reviewed_at DESC,member_key",
                (project["project_id"], source, locale, field_role, field_role)).fetchall()
    except sqlite3.Error:
        return []
    if not rows:
        return []
    coverage = EndlessSkyReviewCoverage(agent, storage)
    index = coverage.repository.coverage(project["project_id"])
    requirements = coverage.repository.requirements(project["project_id"])
    settings = agent.project_context.resolve(project)
    archive = EndlessSkyArchiveBinding(agent.proofreading.archive_manager, project, EndlessSkySaveOperations(project).root, readonly=True)
    cache, examples, seen, verified, member_indexes = {}, [], set(), {}, {}
    for row in rows:
        entry = index.get(row["unit_id"])
        if not entry or entry["receipt_ref"] != row["receipt_ref"]:
            continue
        try:
            if row["unit_id"] not in verified:
                target = agent._target_root(project) / row["file_name"]
                file = coverage.snapshots.read_file(project, {"file_id": row["file_id"], "file_path": str(target)}, cache)
                unit = file["units"].get(row["unit_id"])
                invalid = not unit or coverage._invalid(entry, project, file, unit, settings, archive, cache)
                required = unit and any(member["key"] in requirements and requirements[member["key"]]["source_hash"] ==
                                       digest_bytes(member["source"].encode("utf-8")) for member in unit["members"])
                verified[row["unit_id"]] = None if invalid or required else unit
                member_indexes[row["unit_id"]] = {member["key"]: member for member in unit["members"]} if unit else {}
            unit = verified[row["unit_id"]]
            if unit is None:
                continue
            member = member_indexes[row["unit_id"]].get(row["member_key"])
            if not member or member["source"] != source or member["target"] != row["target"]:
                continue
            receipt = coverage.artifacts.get(row["receipt_ref"])
            identity = (source, member["target"], unit["root_identity"])
            if identity not in seen:
                seen.add(identity)
                examples.append({"source": source, "target": member["target"], "field_role": member["field_role"],
                                 "root_type": unit["root_type"], "root_identity": unit["root_identity"],
                                 "file_name": row["file_name"], "result_id": entry["result_id"],
                                 "reviewer": receipt["reviewer"], "reference_only": True, "origin": "remis_current_review"})
            if len(examples) >= max(1, min(limit, 10)):
                break
        except (ValueError, OSError, KeyError, EndlessSkyAgentError, ProofreadingConflictError):
            continue
    return examples
