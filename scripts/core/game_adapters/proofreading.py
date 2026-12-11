"""Resource proofreading inside the existing archive-backed edit workflow."""
from pathlib import Path
import hashlib

from .output_records import output_record
from .registry import resource_adapter
from .workflow_bridge import atomic_write, safe_output


def _binding(project, target, adapter):
    package_root, record = output_record(target)
    source_root = Path(project["source_path"])
    if record:
        source = safe_output(source_root, record["source_path"])
        return source, record["language"], {e["key"]: e["source"] for e in record["entries"]}
    target_document = adapter.parse(Path(target))
    target_keys = {entry.key for entry in target_document.entries}
    discovery = adapter.discover(
        source_root,
        {"code": project.get("source_language", "en")},
        project.get("game_version"),
    )
    matches = []
    for resource in discovery.resources:
        document = adapter.parse(resource.path, resource.metadata)
        values = {entry.key: entry.value for entry in document.entries}
        if target_keys and target_keys.issubset(values):
            matches.append((resource.path, values))
    if len(matches) != 1:
        raise ValueError("Source resource cannot be matched uniquely; select the correct source Mod")
    from scripts.app_settings import LANGUAGES
    languages = [lang["code"] for lang in LANGUAGES.values()
                 if adapter.language_folder(lang).casefold() in [part.casefold() for part in Path(target).parts]]
    if len(languages) != 1:
        raise ValueError("Target resource language cannot be resolved uniquely")
    return matches[0][0], languages[0], matches[0][1]


async def get_proofread_data(service, project, target_file_path, file_id):
    adapter = resource_adapter(project["game_id"])
    target = Path(target_file_path)
    document = adapter.parse(target)
    source_file, language, source = _binding(project, target, adapter)
    _, record = output_record(target)
    context = {}
    if adapter.id == "endless_sky":
        from scripts.core.services.endless_sky_project_context import EndlessSkyProjectContextService
        settings = EndlessSkyProjectContextService(service.project_manager.db_path).resolve(project)
        context["config_revision"] = settings.revision
    pending = {entry["key"] for entry in record.get("entries", []) if entry.get("needs_review")}
    rows = [{"entry_id": f"entry-{index}", "row_type": "translation",
             "line_number": entry.line_number, "key": entry.key,
             "source_value": source.get(entry.key, ""), "ai_value": entry.value,
             "final_value": entry.value, "editable": entry.key in source,
             "issues": ([{"code": "source_changed_review_required", "severity": "warning"}]
                        if entry.key in pending else []) + [d.as_dict() for d in adapter.validate(source.get(entry.key, ""), entry.value)]}
            for index, entry in enumerate(document.entries)]
    return {"file_id": file_id, "file_path": str(target), "mod_name": project.get("name", ""),
            "target_language": language, "rows": rows,
            "entries": [{"key": r["key"], "original": r["source_value"],
                         "translation": r["final_value"], "line_number": r["line_number"]} for r in rows],
            "file_content": document.source_text, "ai_content": document.source_text,
            "final_content": document.source_text,
            "document_revision": hashlib.sha256(target.read_bytes()).hexdigest(),
            "source_revision": hashlib.sha256(source_file.read_bytes()).hexdigest(), **context}


def _verify_frozen_source(adapter, target: Path, source_file: Path, *, read_document=None) -> None:
    """Review §3.3 (源与目标修订): the output manifest freezes the English
    source revision the binding was built from. When that file no longer
    matches, the Agent must refresh the file and re-bind before saving."""
    _, record = output_record(target)
    recorded_hash = record.get("source_hash")
    if not recorded_hash:
        return
    try:
        current = (read_document or adapter.parse)(source_file)
        observed_hash = hashlib.sha256(current.source_text.encode("utf-8")).hexdigest()
    except (OSError, UnicodeError, ValueError):
        observed_hash = None
    if observed_hash != recorded_hash:
        from scripts.core.services.proofreading_service import ProofreadingConflictError
        raise ProofreadingConflictError(
            "The frozen English source changed after the proofreading binding was "
            "created; refresh the proofreading data for this file before saving."
        )


def _archive_source_relative(discovery, source_file: Path, source_root: Path) -> str:
    """Archive baselines store the discovery-relative resource path (for tree
    rooted games this is the tree-relative path, not the mod-root-relative
    one), so the proofreading update must look the source up the same way."""
    resolved = source_file.resolve()
    for resource in discovery.resources:
        if resource.path.resolve() == resolved:
            return resource.relative_path
    return resolved.relative_to(source_root).as_posix()


def _record_es_save_provenance(adapter, project, target: Path,
                               submitted, source) -> None:
    """Endless Sky only: refresh the alignment source state after a GUI save.

    The agent save path refreshes the per-key source binding
    (``endless_sky_agent_service._record_saved_provenance``) right after the
    controlled save, so the informational ``es.source_changed`` review item
    for a fixed key leaves the persisted alert set on the next scan of the
    file.  The GUI save chain runs through this module instead and must
    refresh the same binding, or that item can never be cleared through the
    GUI alone.  ``source`` is the frozen per-key source text resolved by
    ``_binding`` (hash-verified against the source file by
    ``_verify_frozen_source``), so it is exactly what the binding must hold.
    No-op for other games, unresolvable translation roots and unchanged
    bindings; a failing state write raises (no opaque masking).
    """
    from .endless_sky import EndlessSkyAdapter
    if not isinstance(adapter, EndlessSkyAdapter):
        return
    from scripts.app_settings import resolve_path
    from scripts.core.services.endless_sky_align_service import (
        load_source_state,
        write_source_state,
    )
    from scripts.core.services.project_version_context import read_project_sidecar

    # translation_dirs[0] is the zh tree root the scan/align chain keys the
    # state by; ProjectManager.get_project does not merge the sidecar config,
    # so read it here exactly like EndlessSkyAgentService._with_translation_dirs.
    sidecar = read_project_sidecar(str(project.get("source_path") or ""))
    config = sidecar.get("config", {}) if isinstance(sidecar.get("config"), dict) else {}
    raw = config.get("translation_dirs", [])
    dirs = ([resolve_path(path) for path in raw if isinstance(path, str) and path]
            if isinstance(raw, list) else [])
    if not dirs:
        return
    zh_root = Path(str(dirs[0]))
    try:
        file_name = target.resolve().relative_to(zh_root.resolve()).as_posix()
    except ValueError:
        return
    source_root = Path(str(project.get("source_path") or ""))
    state = load_source_state(source_root)
    files = dict(state.get("files") or {})
    file_state = dict(files.get(file_name) or {})
    changed = False
    for key in submitted:
        value = source.get(key)
        if value is not None and file_state.get(key) != value:
            file_state[key] = value
            changed = True
    if not changed:
        return
    files[file_name] = file_state
    write_source_state(source_root, files)


async def save_proofread_data(service, project, target_file_path, file_id,
                              entries_list, structure_patches=None, *, source_revision=""):
    if structure_patches:
        raise ValueError("Game resource structure is preserved; edit translation values only")
    adapter = resource_adapter(project["game_id"])
    target = Path(target_file_path)
    discovery = adapter.discover(
        Path(project["source_path"]),
        {"code": project.get("source_language", "en")},
        project.get("game_version"),
    )
    if target.resolve() in {resource.path.resolve() for resource in discovery.resources}:
        raise ValueError("Source resources are read-only; edit a translation package")
    document = adapter.parse(target)
    source_file, language, source = _binding(project, target, adapter)
    if adapter.id == "endless_sky":
        from scripts.core.services.proofreading_service import ProofreadingDataError, ProofreadingConflictError
        if not source_revision:
            raise ProofreadingDataError("source_revision_required",
                                        "Reload proofreading context and provide source_revision.", status_code=428)
        if hashlib.sha256(source_file.read_bytes()).hexdigest() != source_revision:
            raise ProofreadingConflictError("The English source changed after review context was loaded.")
    _verify_frozen_source(adapter, target, source_file)
    values = {entry.key: entry.value for entry in document.entries}
    submitted = [str(entry.get("key", "")) for entry in entries_list]
    if len(submitted) != len(set(submitted)) or not set(submitted).issubset(values):
        raise ValueError("Unknown or duplicate proofreading keys")
    for entry in entries_list:
        key, value = entry["key"], str(entry["translation"])
        if key not in source:
            raise ValueError(f"Invalid translation tokens or missing source: {key}")
        blocking = [d for d in adapter.validate(source[key], value) if d.severity == "error"]
        if blocking:
            # Surface the entry key and the concrete rule reason; the shared
            # service layer re-raises this typed error instead of folding the
            # failure into a reason-less save failure.
            reasons = "; ".join(f"{d.code}: {d.message}" for d in blocking)
            from scripts.core.services.proofreading_service import ProofreadingDataError
            raise ProofreadingDataError(
                "invalid_translation_tokens",
                f"{key}: translation rejected by game rules ({reasons})",
                status_code=422)
        values[key] = value
    rendered = adapter.render(document, values, {"code": language})
    if len(rendered) != 1:
        raise ValueError("Proofreading must address exactly one target resource")
    rewritten = next(iter(rendered.values()))
    atomic_write(target, rewritten)
    try:
        count = service.archive_manager.update_translations(
            project.get("name", ""),
            _archive_source_relative(
                discovery, source_file, Path(project["source_path"]).resolve()),
            entries_list, language,
            project_id=project.get("project_id"))
        if count != len(entries_list):
            raise RuntimeError("Proofreading archive did not persist every submitted entry")
    except Exception:
        atomic_write(target, document.source_text)
        raise
    from .review_state import acknowledge
    acknowledge(target, submitted)
    # 与 agent 保存契约同一 provenance 刷新：GUI 保存修复的 key 必须能在
    # 下一次扫描时把 es.source_changed 消出持久告警集（仅清 manifest 的
    # needs_review 消不掉它——那是另一套状态）。
    _record_es_save_provenance(adapter, project, target, submitted, source)
    await service.project_manager.update_file_status_with_kanban_sync(project["project_id"], file_id, "done")
    return {"status": "success", "document_revision": hashlib.sha256(target.read_bytes()).hexdigest()}
