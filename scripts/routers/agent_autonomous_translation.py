"""Local Agent API for translating project resources without a provider."""
from functools import lru_cache
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Query

from scripts.core.agent_autonomous_translation_repository import AutonomousTranslationRepository
from scripts.core.agent_autonomous_translation_service import AutonomousTranslationService
from scripts.core.batch_artifacts import BatchArtifacts
from scripts.core.batch_project_guard import BatchProjectGuard
from scripts.schemas.agent_autonomous_translation import (
    AcceptTranslations, ApplyTranslations, ClaimTranslation, CreateTranslationBatch, SubmitTranslation,
)

from .agent_batch import operation

router = APIRouter(prefix="/api/agent/autonomous-translation", tags=["Agent Autonomous Translation"])


@lru_cache(maxsize=1)
def get_service():
    from scripts.app_settings import DEST_DIR, REMIS_DB_PATH, get_app_data_dir
    from scripts.core.repositories.task_repository import TaskRepository
    from scripts.shared.services import archive_manager, project_manager

    storage = Path(get_app_data_dir()) / "autonomous_translation"
    return AutonomousTranslationService(
        AutonomousTranslationRepository(storage / "queue.sqlite"),
        BatchArtifacts(storage / "artifacts"), project_manager, archive_manager,
        Path(DEST_DIR) / "autonomous_translation", BatchProjectGuard(TaskRepository(REMIS_DB_PATH)),
    )


@router.get("/projects/{project_id}/files")
async def files(project_id: str, offset: int = Query(0, ge=0),
                limit: int = Query(50, ge=1, le=200), service=Depends(get_service)):
    return await operation(service.files, project_id, offset, limit)


@router.post("/batches")
async def create(request: CreateTranslationBatch, service=Depends(get_service)):
    return await operation(service.create, request)


@router.get("/batches/{batch_id}")
async def status(batch_id: str, service=Depends(get_service)):
    return await operation(service.status, batch_id)


@router.post("/batches/{batch_id}/claim")
async def claim(batch_id: str, request: ClaimTranslation, service=Depends(get_service)):
    return await operation(service.claim, batch_id, request)


@router.get("/batches/{batch_id}/files/{file_id}/context")
async def context(batch_id: str, file_id: str, view: Literal["entries", "source"] = "entries",
                  offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200), service=Depends(get_service)):
    return await operation(service.context, batch_id, file_id, offset, limit, view)


@router.post("/batches/{batch_id}/files/{file_id}/submit")
async def submit(batch_id: str, file_id: str, request: SubmitTranslation, service=Depends(get_service)):
    return await operation(service.submit, batch_id, file_id, request)


@router.get("/batches/{batch_id}/files/{file_id}/result")
async def result(batch_id: str, file_id: str, offset: int = Query(0, ge=0),
                 limit: int = Query(50, ge=1, le=200), service=Depends(get_service)):
    return await operation(service.result, batch_id, file_id, offset, limit)


@router.post("/batches/{batch_id}/accept")
async def accept(batch_id: str, request: AcceptTranslations, service=Depends(get_service)):
    return await operation(service.accept, batch_id, request)


@router.post("/batches/{batch_id}/apply-plan")
async def apply_plan(batch_id: str, service=Depends(get_service)):
    return await operation(service.plan_apply, batch_id)


@router.post("/batches/{batch_id}/apply")
async def apply(batch_id: str, request: ApplyTranslations, service=Depends(get_service)):
    return await operation(service.apply, batch_id, request)
