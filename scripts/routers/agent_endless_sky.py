"""Agent HTTP contract for the Endless Sky alert loop (review §5).

Local capabilities, mounted in the existing Agent API style (see
``routers/agent_glossary_terminology.py`` for the registration pattern):

- ``POST /api/agent/endless-sky/scan``            — 扫描 (scope, counts, failures)
- ``GET  /api/agent/endless-sky/issues``          — 列告警 (paginated projection)
- ``POST /api/agent/endless-sky/context``         — 取上下文 (bounded entry view)
- ``POST /api/agent/endless-sky/save``            — 提交修订 (precheck = save)
- ``POST /api/agent/endless-sky/issues/decision`` — 记录决定
- ``POST /api/agent/endless-sky/align``           — 对齐 (M5 step ③: re-bind the
  zh tree onto a new upstream source tree; report JSON + affected-file rescan)
- ``POST /api/agent/endless-sky/translate-job``   — 翻译任务 (M6 step ②: model
  transport from the Remis provider system → ES precheck → controlled save)

The loop itself is local, deterministic and works with no model configured
(review §5 末段).  Only ``translate-job`` touches a provider, and it does so
through the existing provider system (catalog + key resolver + provider
runtime) — the route never reads, prints or stores an API key itself; the key
stays inside the handler the provider runtime builds.  The preflight endpoint
keeps reporting provider state truthfully; the other routes simply never
require it.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from scripts.app_settings import API_PROVIDERS, get_api_key
from scripts.core.services.agent_provider_catalog_service import (
    agent_key_resolver,
    agent_provider_catalog,
)
from scripts.core.services.endless_sky_agent_service import (
    EndlessSkyAgentError,
    EndlessSkyAgentService,
)
from scripts.core.services.endless_sky_translation_service import (
    EndlessSkyTranslationError,
    EndlessSkyTranslationService,
)
from scripts.core.services.provider_runtime import (
    handler_for_selection,
    resolve_provider_runtime,
)
from scripts.core.services.proofreading_service import (
    ProofreadingConflictError,
    ProofreadingDataError,
)
from scripts.schemas.agent_endless_sky import (
    AgentEndlessSkyAlignRequest,
    AgentEndlessSkyContextRequest,
    AgentEndlessSkyDecisionRequest,
    AgentEndlessSkySaveRequest,
    AgentEndlessSkyScanRequest,
    AgentEndlessSkyTranslateJobRequest,
    AgentEndlessSkyPackageReleaseRequest,
    AgentEndlessSkyRecoverRequest,
)
from scripts.shared.services import proofreading_service
from scripts.routers.agent_endless_sky_reviews import router as review_router

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/agent", tags=["Agent Endless Sky"])
router.include_router(review_router)


@router.get("/endless-sky/operations/{operation_id}")
async def endless_sky_operation_status(operation_id: str, project_id: str):
    from scripts.core.services.endless_sky_save_operations import EndlessSkySaveOperations
    try:
        project = await _service()._project(project_id)
        operations = EndlessSkySaveOperations(project)
        return operations.projection(operations.read(operation_id))
    except EndlessSkyAgentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=_detail(exc.code, exc.message, exc.extra)) from exc


@router.post("/endless-sky/operations/recover")
async def recover_endless_sky_save(request: AgentEndlessSkyRecoverRequest):
    from scripts.core.services.endless_sky_durable_save import EndlessSkyDurableSave
    try:
        project = await _service()._project(request.project_id)
        return await EndlessSkyDurableSave(proofreading_service, project).recover(request.operation_id)
    except EndlessSkyAgentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=_detail(exc.code, exc.message, exc.extra)) from exc


@router.get("/endless-sky/operations/{operation_id}/verify")
async def verify_endless_sky_save(operation_id: str, project_id: str):
    from scripts.core.services.endless_sky_durable_save import EndlessSkyDurableSave
    try:
        project = await _service()._project(project_id)
        return EndlessSkyDurableSave(proofreading_service, project).verify(operation_id)
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=409, detail=_detail("es_operation_verification_failed", str(exc))) from exc
    except EndlessSkyAgentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=_detail(exc.code, exc.message, exc.extra)) from exc


@router.post("/endless-sky/operations/rollback")
async def rollback_endless_sky_save(request: AgentEndlessSkyRecoverRequest):
    from scripts.core.services.endless_sky_durable_save import EndlessSkyDurableSave
    try:
        project = await _service()._project(request.project_id)
        return await EndlessSkyDurableSave(proofreading_service, project).rollback(request.operation_id)
    except EndlessSkyAgentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=_detail(exc.code, exc.message, exc.extra)) from exc


def _service() -> EndlessSkyAgentService:
    """Build the service per request so tests can wire isolated stacks."""
    return EndlessSkyAgentService(proofreading_service)


def _translation_service() -> EndlessSkyTranslationService:
    """Build the M6 translation job service over the same ES agent stack."""
    return EndlessSkyTranslationService(_service())


def _detail(code: str, message: str, extra: Optional[dict] = None) -> dict:
    detail = {"code": code, "message": message}
    if extra:
        detail.update(extra)
    return detail


def _require_translate_provider(provider_id: str) -> None:
    """Same provider gate as the translation plan route
    (``agent_translation_plan_service._require_provider``): unknown provider
    → 400, provider with unconfigured key → 409 with an actionable message."""
    provider = agent_provider_catalog(API_PROVIDERS).get(provider_id)
    if provider is None:
        raise EndlessSkyAgentError(
            "invalid_provider", "Unknown API provider", status_code=400)
    env_name = provider.get("api_key_env")
    if env_name and not agent_key_resolver(provider_id, env_name, API_PROVIDERS, get_api_key):
        raise EndlessSkyAgentError(
            "provider_setup_required",
            (
                f"{provider.get('name') or provider_id} requires an API key. "
                "Configure it in Remis Settings > API Settings. If the user does not "
                "know what an API key is, explain it before continuing."
            ),
            status_code=409)


def build_model_transport(api_provider: str, model: str):
    """Build the injected model-call transport from the Remis provider system.

    Resolves saved custom profiles through ``resolve_provider_runtime`` and
    built-in providers through the existing handler factory; the returned
    callable is the ``prompt -> raw model text`` contract the translation
    service expects.  No key is read or logged here — it stays inside the
    handler produced by the provider runtime.
    """
    runtime = resolve_provider_runtime(api_provider, model or None)
    handler = handler_for_selection(api_provider, model or None, runtime)

    async def transport(prompt: str) -> str:
        return await asyncio.to_thread(
            handler.generate_with_messages,
            [{"role": "user", "content": prompt}],
        )

    return transport


@router.post("/endless-sky/scan")
async def scan_endless_sky_project(request: AgentEndlessSkyScanRequest):
    """扫描：registered project + optional file scope → scope, counts, failures."""
    try:
        return await _service().scan(
            request.project_id,
            request.file_scope,
            glossary=request.glossary,
            declared_retained=request.declared_retained,
            policy_fingerprint=request.policy_fingerprint,
        )
    except ProofreadingConflictError as exc:
        raise HTTPException(status_code=409, detail=_detail(
            "proofreading_revision_conflict", str(exc))) from exc
    except EndlessSkyAgentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=_detail(
            exc.code, exc.message, exc.extra)) from exc


@router.get("/endless-sky/issues")
async def list_endless_sky_issues(
    project_id: str,
    file_id: str = "",
    file_name: str = "",
    error_code: str = "",
    status: str = "",
    severity: str = "",
    classification: str = "",
    blocking: Optional[bool] = None,
    review_queue: Optional[bool] = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
):
    """列告警：paginated Agent projection with filters; full identifiers."""
    try:
        return await _service().list_issues(
            project_id,
            file_id=file_id, file_name=file_name, error_code=error_code,
            status=status, severity=severity, classification=classification,
            blocking=blocking, review_queue=review_queue,
            offset=offset, limit=limit,
        )
    except ProofreadingConflictError as exc:
        raise HTTPException(status_code=409, detail=_detail(
            "proofreading_revision_conflict", str(exc))) from exc
    except EndlessSkyAgentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=_detail(
            exc.code, exc.message, exc.extra)) from exc


@router.post("/endless-sky/context")
async def get_endless_sky_entry_context(request: AgentEndlessSkyContextRequest):
    """取上下文：current entry, source/target, block context, terms, 资料入口."""
    try:
        return await _service().entry_context(
            request.project_id, request.file_id, request.key,
            glossary=request.glossary, reference_root=request.reference_root,
            declared_retained=request.declared_retained,
        )
    except ProofreadingConflictError as exc:
        raise HTTPException(status_code=409, detail=_detail(
            "proofreading_revision_conflict", str(exc))) from exc
    except EndlessSkyAgentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=_detail(
            exc.code, exc.message, exc.extra)) from exc


@router.post("/endless-sky/save")
async def save_endless_sky_revision(request: AgentEndlessSkySaveRequest):
    """提交修订：ES precheck (§4.4) → existing save service → local rescan.

    ``structure_patches`` is forwarded so the service entry can reject it
    explicitly (422 ``structure_patches_rejected``) instead of dropping it."""
    try:
        return await _service().save_revision(
            request.project_id, request.file_id,
            [entry.model_dump() for entry in request.entries],
            request.base_revision,
            config_revision=request.config_revision,
            source_revision=request.source_revision,
            idempotency_key=request.idempotency_key,
            structure_patches=[patch.model_dump() for patch in request.structure_patches],
            glossary=request.glossary,
            declared_retained=request.declared_retained,
            policy_fingerprint=request.policy_fingerprint,
        )
    except ProofreadingConflictError as exc:
        raise HTTPException(status_code=409, detail=_detail(
            "proofreading_revision_conflict", str(exc))) from exc
    except ProofreadingDataError as exc:
        # Same mapping as routers/proofreading.py: typed code + own status.
        raise HTTPException(status_code=exc.status_code, detail=_detail(
            exc.code, exc.message)) from exc
    except EndlessSkyAgentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=_detail(
            exc.code, exc.message, exc.extra)) from exc


@router.post("/endless-sky/issues/decision")
async def record_endless_sky_issue_decision(request: AgentEndlessSkyDecisionRequest):
    """记录决定：当前译文 / 暂缓 / 忽略质量误报；结构错误不可豁免."""
    try:
        return await _service().record_decision(
            request.project_id, request.issue_id, request.decision,
            request.reason, request.observation_fingerprint,
        )
    except ProofreadingConflictError as exc:
        raise HTTPException(status_code=409, detail=_detail(
            "proofreading_revision_conflict", str(exc))) from exc
    except EndlessSkyAgentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=_detail(
            exc.code, exc.message, exc.extra)) from exc


@router.post("/endless-sky/align")
async def align_endless_sky_project(request: AgentEndlessSkyAlignRequest):
    """对齐 (M5 step ③): re-bind the zh tree onto a new upstream source tree.

    Provider-free / zero-model.  The new root is probed with the discover
    root structure probe (must exist and yield at least one ES resource —
    防误指).  Returns file/entry classification counts, the moved / changed /
    mismatch list summaries and the new-version source hashes; the full
    report JSON (mismatch entries carry the complete old translation) is
    written to ``report_path`` or the project data directory default.  The
    affected files are rescanned through the existing sidecar chain, so
    ``es.source_changed`` / suspected-missing items land in the alert set.
    """
    try:
        return await _service().align_project(
            request.project_id,
            request.source_root,
            report_path=request.report_path,
            glossary=request.glossary,
            declared_retained=request.declared_retained,
            policy_fingerprint=request.policy_fingerprint,
        )
    except ProofreadingConflictError as exc:
        raise HTTPException(status_code=409, detail=_detail(
            "proofreading_revision_conflict", str(exc))) from exc
    except EndlessSkyAgentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=_detail(
            exc.code, exc.message, exc.extra)) from exc


@router.post("/endless-sky/translate-job")
async def translate_endless_sky_job(request: AgentEndlessSkyTranslateJobRequest):
    """翻译任务 (M6 step ②): candidates → injected transport → ES precheck →
    controlled save.

    The provider/model selection rides the existing Remis provider system
    (same gate as the translation plan route; unknown provider → 400
    ``invalid_provider``, unconfigured key → 409 ``provider_setup_required``).
    The built transport is injected into the service, which never reads a
    key.  Output governance: every reply is normalized and prechecked with
    ``validate_entry`` — structural errors are rejected before any disk
    write and recorded with their rule codes; quality warnings save and land
    in the review queue through the controlled save's local rescan."""
    try:
        _require_translate_provider(request.api_provider)
        transport = build_model_transport(request.api_provider, request.model)
        return await _translation_service().run_translation_job(
            request.project_id,
            transport=transport,
            file_scope=request.file_scope,
            limit=request.limit,
            glossary=request.glossary,
            glossary_id=request.glossary_id,
            glossary_locale=request.glossary_locale,
            declared_retained=request.declared_retained,
            policy_fingerprint=request.policy_fingerprint,
        )
    except ProofreadingConflictError as exc:
        raise HTTPException(status_code=409, detail=_detail(
            "proofreading_revision_conflict", str(exc))) from exc
    except ProofreadingDataError as exc:
        raise HTTPException(status_code=exc.status_code, detail=_detail(
            exc.code, exc.message)) from exc
    except EndlessSkyAgentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=_detail(
            exc.code, exc.message, exc.extra)) from exc
    except EndlessSkyTranslationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=_detail(
            exc.code, exc.message)) from exc


@router.post("/endless-sky/package-release")
async def package_endless_sky_release(request: AgentEndlessSkyPackageReleaseRequest):
    """Package a zh_cn translation tree aligned to a specific Git release tag
    while keeping incremental translation tracking the latest upstream commit."""
    from scripts.core.services.endless_sky_release_package import EndlessSkyReleasePackager
    try:
        return await EndlessSkyReleasePackager(_service()).package_release(
            request.project_id,
            request.git_repo_path,
            request.release_tag,
            request.output_dir,
            language=request.language,
            create_zip=request.create_zip,
            create_source_zip=request.create_source_zip,
            expected_commit_sha=request.expected_commit_sha,
            snapshot_id=request.snapshot_id,
            approved=request.approved,
        )
    except EndlessSkyAgentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=_detail(
            exc.code, exc.message, exc.extra)) from exc
