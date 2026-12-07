"""Issue decisions validate the actual current file, not just cached sidecar data."""
from datetime import datetime, timezone
import json
from pathlib import Path

from scripts.core.game_adapters.proofreading import _binding, _verify_frozen_source
from scripts.core.game_adapters.workflow_bridge import atomic_write
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError
from scripts.core.game_adapters.endless_sky_rules import CLASSIFICATION_STRUCTURAL
from scripts.utils.validation_issue_identity import enrich_issue
from scripts.core.services.proofreading_service import ProofreadingConflictError


def load_issue_records(agent, project):
    try:
        return agent.scanner._load_sidecar(agent._sidecar_path(project))
    except ValueError as exc:
        raise EndlessSkyAgentError("es_issue_state_unreadable", str(exc), status_code=409) from exc


def record_issue_decision(agent, project, files, issue_id, decision, reason, fingerprint):
    if decision not in {"accepted", "ignored", "deferred"} or not reason.strip():
        raise EndlessSkyAgentError("es_invalid_decision", "Provide a supported decision and a reason.", status_code=422)
    records = load_issue_records(agent, project)
    record = next((record for record in records if record.get("issue_id") == issue_id), None)
    if record is None:
        raise EndlessSkyAgentError("es_issue_not_found", "Issue is not in this project's current alert set.", status_code=404)
    if record.get("error_code") in {"es.source_changed", "es.review_required"}:
        raise EndlessSkyAgentError("es_review_result_required", "Resolve source review through a complete review result.", status_code=422)
    enriched = enrich_issue(record)
    if enriched.get("classification") == CLASSIFICATION_STRUCTURAL or record.get("blocking"):
        raise EndlessSkyAgentError("es_decision_not_allowed", "Structural errors cannot be waived by an issue decision.", status_code=422)
    if not fingerprint:
        raise EndlessSkyAgentError("es_observation_required", "Provide the observation fingerprint.", status_code=428)
    if fingerprint != record.get("observation_fingerprint"):
        raise EndlessSkyAgentError("es_decision_stale", "Observation fingerprint changed; reread the issue.", status_code=409)
    verify_live_observation(agent, project, files, record)
    status = {"accepted": "accepted_reasonable", "ignored": "ignored", "deferred": None}.get(decision)
    if status:
        record["status"] = status
    record["assessment"] = {"decision": decision, "reason": reason, "decided_at": datetime.now(timezone.utc).isoformat(),
                            "observation_fingerprint": record.get("observation_fingerprint")}
    atomic_write(agent._sidecar_path(project), json.dumps(records, ensure_ascii=False, indent=2))
    return dict(record)


def verify_live_observation(agent, project, files, record):
    try:
        root = agent._target_root(project).resolve()
        target = (root / record["file_name"]).resolve()
        if not target.is_relative_to(root) or not any(
                file.get("file_type") == "translation" and Path(file["file_path"]).resolve() == target for file in files):
            raise ValueError("Issue target is no longer registered in this translation tree.")
        adapter = agent._adapter()
        source, _, _ = _binding(project, target, adapter)
        _verify_frozen_source(adapter, target, source)
        text = target.read_text(encoding="utf-8")
        if record.get("key"):
            options = {"relative_path": record["file_name"]}
            targets = {entry.key: entry.value for entry in adapter.parse_text(text, target, options).entries}
            sources = {entry.key: entry.value for entry in adapter.parse(source, options).entries}
            if (record["key"] not in targets or record["key"] not in sources
                    or targets[record["key"]] != record.get("target_str")
                    or sources[record["key"]] != record.get("source_str")):
                raise ValueError("Source or translation changed after this issue was observed.")
        else:
            lines = text.splitlines()
            line = int(record.get("line_number") or 0)
            if not 0 < line <= len(lines) or lines[line - 1] != record.get("target_str"):
                raise ValueError("The observed line changed.")
        params = record.get("details_params") or {}
        term = params.get("term")
        if term:
            current = agent.project_context.resolve(project).glossary.get(term)
            if current and current != params.get("expectedTranslation"):
                raise ValueError("Terminology changed after this issue was observed.")
    except (OSError, ValueError, KeyError, ProofreadingConflictError) as exc:
        raise EndlessSkyAgentError("es_decision_stale", str(exc), status_code=409) from exc
