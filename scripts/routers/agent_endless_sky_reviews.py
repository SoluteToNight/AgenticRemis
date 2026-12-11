"""HTTP surface for frozen, provider-free ES review and Admin delivery."""
import inspect
from typing import Optional, List

from anyio import CapacityLimiter, to_thread
from anyio.lowlevel import RunVar
from fastapi import APIRouter, HTTPException, Query

from scripts.core.batch_repository import BatchConflict
from scripts.core.services.endless_sky_agent_errors import EndlessSkyAgentError
from scripts.core.services.endless_sky_review_service import EndlessSkyReviewService
from scripts.core.services.endless_sky_review_application import EndlessSkyReviewApplication
from scripts.core.services.endless_sky_review_coverage import EndlessSkyReviewCoverage
from scripts.core.batch_artifacts import fingerprint
from scripts.core.services.proofreading_service import ProofreadingConflictError, ProofreadingDataError
from scripts.schemas.endless_sky_review import (
    CreateReviewBatch, ReviewBatchAdmin, ClaimReviewTask, ReviewHeartbeat, SubmitReviewResult,
    ReviewTaskAdmin, ReviewApplyRequest, ProjectRequest,
    ExternalOutputObserveRequest, ExternalOutputAcceptRequest,
    LegacyMigrationInspectRequest, LegacyMigrationImportRequest,
)

router = APIRouter(prefix="/endless-sky/reviews", tags=["Agent Endless Sky Review"])
_context_workers = RunVar("es_review_context_workers")


async def _context_io(function, *args):
    limiter = _context_workers.get(None)
    if limiter is None:
        limiter = CapacityLimiter(2)
        _context_workers.set(limiter)
    return await to_thread.run_sync(function, *args, limiter=limiter)


def _service():
    from scripts.routers.agent_endless_sky import _service as agent_service
    from scripts.core.services.endless_sky_review_storage import review_storage_for
    agent = agent_service()
    return EndlessSkyReviewService(agent, review_storage_for(agent.proofreading.project_manager))


async def _run(function, *args, **kwargs):
    try:
        result = function(*args, **kwargs)
        return await result if inspect.isawaitable(result) else result
    except BatchConflict as exc:
        raise HTTPException(exc.status, detail={"code": exc.code, "message": str(exc)}) from exc
    except EndlessSkyAgentError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code, "message": exc.message, **exc.extra}) from exc
    except ProofreadingConflictError as exc:
        raise HTTPException(409, detail={"code": "review_baseline_stale", "message": str(exc)}) from exc
    except ProofreadingDataError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code, "message": exc.message}) from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(409, detail={"code": "review_context_unavailable", "message": str(exc)}) from exc


@router.post("/batches")
async def create_batch(request: CreateReviewBatch):
    return await _run(_service().create, request.project_id, request.idempotency_key, request.actor,
                      request.file_scope, request.member_keys)


@router.get("/coverage")
async def current_coverage(project_id: str, file_ids: Optional[List[str]] = Query(None)):
    service = _service()
    coverage = EndlessSkyReviewCoverage(service.agent, service.repository.path.parent)
    report = await _run(coverage.evaluate, project_id, file_ids)
    return {key: value for key, value in report.items() if key != "units"}


@router.get("/examples")
async def current_examples(project_id: str, source: str = Query(min_length=1), field_role: str = "", limit: int = Query(3, ge=1, le=10)):
    service = _service()
    project = await _run(service.agent._project, project_id)
    from scripts.core.services.endless_sky_review_examples import reviewed_examples
    return {"examples": await _run(reviewed_examples, service.agent, project, source, field_role, "zh-CN", limit),
            "reference_only": True}


@router.get("/queue")
async def current_queue(project_id: str, states: str = "unreviewed,stale,required", queue_id: Optional[str] = None,
                        file_ids: Optional[List[str]] = Query(None), offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    service = _service()
    selected = {state for state in states.split(",") if state}
    if not selected.issubset({"reviewed", "unreviewed", "stale", "required"}):
        raise HTTPException(422, detail={"code": "review_queue_state_invalid", "message": "Unknown coverage state."})
    if queue_id:
        record = await _run(service.repository.get, queue_id, "es_review_queue_snapshot")
        if record["project_id"] != project_id:
            raise HTTPException(404, detail={"code": "review_queue_not_found", "message": "Queue belongs to another project."})
        if file_ids is not None:
            raise HTTPException(422, detail={"code": "review_queue_scope_frozen", "message": "Do not change a frozen queue scope."})
        snapshot = await _run(service.artifacts.get, record["artifact_ref"])
    else:
        report = await _run(EndlessSkyReviewCoverage(service.agent, service.repository.path.parent).evaluate, project_id, file_ids)
        snapshot = {"project_id": project_id, "counts": report["counts"], "failed_files": report["failed_files"],
                    "units": [{key: value for key, value in unit.items() if key != "member_keys"} for unit in report["units"]]}
        reference = service.artifacts.put(snapshot)
        queue_id = "es_queue_" + fingerprint([project_id, reference])
        service.repository.put("es_review_queue_snapshot", {"id": queue_id, "project_id": project_id, "artifact_ref": reference})
    units = [unit for unit in snapshot["units"] if unit["status"] in selected]
    return {"queue_id": queue_id, "frozen": True, "project_id": project_id, "counts": snapshot["counts"],
            "failed_files": snapshot["failed_files"], "total": len(units), "offset": offset, "limit": limit,
            "units": units[offset:offset + limit]}


@router.get("/batches/{batch_id}")
async def get_batch(batch_id: str, project_id: str):
    return await _run(_service().batch, project_id, batch_id)


@router.get("/batches/{batch_id}/tasks")
async def list_tasks(batch_id: str, project_id: str, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    service = _service()
    batch = await _run(service.batch, project_id, batch_id)
    return {"batch": batch, "offset": offset, "limit": limit,
            "tasks": service.repository.tasks(batch_id, offset=offset, limit=limit)}


@router.post("/claim")
async def claim_task(request: ClaimReviewTask):
    return await _run(_service().claim, request.project_id, request.batch_id,
                      request.reviewer, request.session_id, request.lease_seconds)


@router.post("/heartbeat")
async def heartbeat(request: ReviewHeartbeat):
    service = _service()
    await _run(service.task, request.project_id, request.task_id)
    return await _run(service.repository.heartbeat, request.task_id, request.reviewer,
                      request.session_id, request.attempt, request.lease_seconds)


@router.get("/tasks/{task_id}/context")
async def task_context(task_id: str, project_id: str, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    service = await _context_io(_service)
    return await _run(service.context, project_id, task_id, offset, limit, run_sync=_context_io)


@router.get("/tasks/{task_id}/history")
async def task_history(task_id: str, project_id: str, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    service = _service()
    await _run(service.task, project_id, task_id)
    return await _run(service.repository.history, task_id, offset, limit)


@router.get("/results/{result_id}")
async def get_result(result_id: str, project_id: str):
    service = _service()
    result = await _run(service.repository.result, result_id)
    await _run(service.task, project_id, result["task_id"])
    return result


@router.get("/tasks/{task_id}/context/{digest}")
async def root_context(task_id: str, digest: str, project_id: str,
                       offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    service = _service()
    task = await _run(service.task, project_id, task_id)
    frozen = service.artifacts.get(task["artifact_ref"])
    return await _run(service.snapshots.root_context, frozen, digest, offset, limit)


@router.post("/submit")
async def submit_result(request: SubmitReviewResult):
    return await _run(_service().submit, request.project_id, request.task_id, request.reviewer,
                      request.session_id, request.attempt, request.action, request.member_patch,
                      request.reviewed_member_keys, request.reason, request.baseline, request.idempotency_key,
                      [page.model_dump() for page in request.reviewed_pages])


@router.get("/tasks/{task_id}/runtime/{digest}")
async def runtime_context(task_id: str, digest: str, project_id: str,
                          offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    return await _run(_service().runtime_context, project_id, task_id, digest, offset, limit)


@router.get("/tasks/{task_id}/dependencies")
async def dependency_index(task_id: str, project_id: str,
                           offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    return await _run(_service().dependencies, project_id, task_id, offset, limit)


@router.get("/tasks/{task_id}/terminology")
async def terminology_lookup(task_id: str, project_id: str, query: str = Query(min_length=1),
                             offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    return await _run(_service().terminology, project_id, task_id, query, offset, limit)


@router.post("/accept")
async def accept_results(request: ReviewBatchAdmin):
    return await _run(_service().accept, request.project_id, request.batch_id, request.idempotency_key,
                      request.actor, request.task_ids)


@router.post("/plans")
async def plan_application(request: ReviewBatchAdmin):
    return await _run(EndlessSkyReviewApplication(_service()).plan, request.project_id, request.batch_id,
                      request.idempotency_key, request.actor, request.task_ids)


@router.get("/plans/{plan_id}")
async def get_plan(plan_id: str, project_id: str):
    return await _run(EndlessSkyReviewApplication(_service()).get, project_id, plan_id)


@router.post("/apply")
async def apply_plan(request: ReviewApplyRequest):
    return await _run(EndlessSkyReviewApplication(_service()).apply, request.project_id, request.plan_id)


@router.post("/rollback")
async def rollback_plan(request: ReviewApplyRequest):
    return await _run(EndlessSkyReviewApplication(_service()).rollback, request.project_id, request.plan_id)


@router.post("/batches/{batch_id}/reclaim")
async def reclaim_leases(batch_id: str, request: ProjectRequest):
    service = _service()
    await _run(service.batch, request.project_id, batch_id)
    return {"reclaimed": await _run(service.repository.reclaim, batch_id)}


@router.post("/retract")
async def retract_result(request: ReviewTaskAdmin):
    return await _run(_service().retract, request.project_id, request.task_id, request.actor, request.reason)


@router.post("/outputs/observe")
async def observe_external_outputs(request: ExternalOutputObserveRequest):
    from scripts.core.services.endless_sky_external_output import EndlessSkyExternalOutputService
    service = _service()
    ext = EndlessSkyExternalOutputService(service.agent, service.repository.path.parent)
    return await _run(ext.observe, request.project_id, request.file_ids)


@router.get("/outputs/{observation_id}")
async def get_external_observation(observation_id: str, project_id: str):
    from scripts.core.services.endless_sky_external_output import EndlessSkyExternalOutputService
    service = _service()
    ext = EndlessSkyExternalOutputService(service.agent, service.repository.path.parent)
    return await _run(ext.get_observation, project_id, observation_id)


@router.post("/outputs/accept")
async def accept_external_outputs(request: ExternalOutputAcceptRequest):
    from scripts.core.services.endless_sky_external_output import EndlessSkyExternalOutputService
    service = _service()
    ext = EndlessSkyExternalOutputService(service.agent, service.repository.path.parent)
    return await _run(
        ext.accept, request.project_id, request.observation_id, request.actor,
        request.idempotency_key, request.approved, request.file_ids,
    )


@router.get("/audit")
async def deterministic_audit(project_id: str, file_ids: Optional[List[str]] = Query(None)):
    from scripts.core.services.endless_sky_external_output import EndlessSkyExternalOutputService
    service = _service()
    ext = EndlessSkyExternalOutputService(service.agent, service.repository.path.parent)
    return await _run(ext.audit, project_id, file_ids)


@router.post("/legacy-migration/inspect")
async def inspect_legacy_migration(request: LegacyMigrationInspectRequest):
    from scripts.core.services.endless_sky_legacy_migration import EndlessSkyLegacyMigrationService
    service = _service()
    mig = EndlessSkyLegacyMigrationService(service.agent, service.repository.path.parent)
    return await _run(mig.inspect_legacy_db, request.project_id, request.legacy_db_path, sample_limit=request.sample_limit)


@router.post("/legacy-migration/import")
async def import_legacy_migration(request: LegacyMigrationImportRequest):
    from scripts.core.services.endless_sky_legacy_migration import EndlessSkyLegacyMigrationService
    service = _service()
    mig = EndlessSkyLegacyMigrationService(service.agent, service.repository.path.parent)
    return await _run(
        mig.import_classified, request.project_id, request.legacy_db_path,
        request.actor, request.idempotency_key, request.approved, sample_limit=request.sample_limit,
    )


@router.get("/legacy-migration/{migration_id}")
async def get_legacy_migration(migration_id: str, project_id: str):
    from scripts.core.services.endless_sky_legacy_migration import EndlessSkyLegacyMigrationService
    service = _service()
    mig = EndlessSkyLegacyMigrationService(service.agent, service.repository.path.parent)
    return await _run(mig.get_migration, project_id, migration_id)
