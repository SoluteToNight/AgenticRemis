"""Local Agent API for dispatching and resuming translations done by workers."""
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Depends, Path as RoutePath, Query
from starlette.concurrency import run_in_threadpool

from scripts.core.batch_artifacts import BatchArtifacts
from scripts.core.batch_project_guard import BatchProjectGuard
from scripts.core.services.translation_run_repository import TranslationRunRepository
from scripts.core.services.translation_run_service import TranslationRunService
from scripts.schemas.agent_batch import BatchApplyRequest
from scripts.schemas.agent_translation_runs import (
    TranslationClaimRequest, TranslationLeaseRequest, TranslationResolveRequest,
    TranslationRunRequest, TranslationSubmitRequest,
)

from .agent_batch import get_batch_service, operation

router = APIRouter(prefix="/api/agent/translation-runs", tags=["Agent translation runs"])


@lru_cache(maxsize=1)
def get_translation_run_service():
    from scripts.app_settings import DEST_DIR, REMIS_DB_PATH, get_app_data_dir
    from scripts.core.repositories.task_repository import TaskRepository
    from scripts.shared.services import archive_manager, project_manager

    storage = Path(get_app_data_dir()) / "agent_translation_runs"
    return TranslationRunService(
        TranslationRunRepository(storage / "runs.sqlite"), BatchArtifacts(storage / "artifacts"),
        project_manager, archive_manager, Path(DEST_DIR) / "agent_translation_runs", get_batch_service().terms,
        BatchProjectGuard(TaskRepository(REMIS_DB_PATH)),
        db_path=REMIS_DB_PATH,
    )


@router.post("")
async def create(request: TranslationRunRequest, service=Depends(get_translation_run_service)):
    return await operation(service.create, request)


@router.get("")
async def list_runs(project_id: str | None = None, limit: int = Query(25, ge=1, le=100),
                    offset: int = Query(0, ge=0), service=Depends(get_translation_run_service)):
    return await operation(run_in_threadpool, service.list, project_id, limit, offset)


@router.get("/{run_id}")
async def status(run_id: str, service=Depends(get_translation_run_service)):
    return await operation(service.status, run_id)


@router.get("/{run_id}/terminology")
async def terminology(run_id: str, query: str = "", limit: int = Query(50, ge=1, le=200),
                      service=Depends(get_translation_run_service)):
    return await operation(run_in_threadpool, service.terminology, run_id, query, limit)


@router.post("/{run_id}/claim")
async def claim(run_id: str, request: TranslationClaimRequest, service=Depends(get_translation_run_service)):
    return await operation(run_in_threadpool, service.claim, run_id, request)


@router.post("/{run_id}/batches/{batch_id}/read")
async def read_batch(run_id: str, request: TranslationLeaseRequest, batch_id: int = RoutePath(ge=1),
                     service=Depends(get_translation_run_service)):
    return await operation(run_in_threadpool, service.read_batch, run_id, batch_id, request)


@router.post("/{run_id}/batches/{batch_id}/submit")
async def submit(run_id: str, request: TranslationSubmitRequest, batch_id: int = RoutePath(ge=1),
                 service=Depends(get_translation_run_service)):
    run = await operation(service.get, run_id)
    return await operation(run_in_threadpool, service.workers.submit, run, batch_id, request)


@router.post("/{run_id}/batches/{batch_id}/release")
async def release(run_id: str, request: TranslationLeaseRequest, batch_id: int = RoutePath(ge=1),
                  service=Depends(get_translation_run_service)):
    return await operation(run_in_threadpool, service.workers.release, run_id, batch_id, request.lease_token)


@router.get("/{run_id}/problems")
async def problems(run_id: str, limit: int = Query(10, ge=1, le=100), offset: int = Query(0, ge=0),
                   service=Depends(get_translation_run_service)):
    return await operation(run_in_threadpool, service.problems, run_id, limit, offset)


@router.get("/{run_id}/batches/{batch_id}/problems")
async def inspect_problems(run_id: str, batch_id: int = RoutePath(ge=1), service=Depends(get_translation_run_service)):
    return await operation(run_in_threadpool, service.workers.inspect, run_id, batch_id)


@router.post("/{run_id}/batches/{batch_id}/resolve")
async def resolve(run_id: str, request: TranslationResolveRequest, batch_id: int = RoutePath(ge=1),
                  service=Depends(get_translation_run_service)):
    run = await operation(service.get, run_id)
    return await operation(run_in_threadpool, service.workers.resolve, run, batch_id, request)


@router.post("/{run_id}/apply/plan")
async def plan_apply(run_id: str, service=Depends(get_translation_run_service)):
    return await operation(service.plan_apply, run_id)


@router.post("/{run_id}/apply")
async def apply(run_id: str, request: BatchApplyRequest, service=Depends(get_translation_run_service)):
    return await operation(service.apply, run_id, request)
