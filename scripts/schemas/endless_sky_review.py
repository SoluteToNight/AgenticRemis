"""Local reviewer/Admin contracts; no model-provider dependency."""
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class ProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=1)


class CreateReviewBatch(ProjectRequest):
    idempotency_key: str = Field(min_length=1)
    actor: str = Field(min_length=1)
    approved: Literal[True]
    file_scope: Optional[List[str]] = None
    member_keys: Optional[List[str]] = None


class ReviewBatchAdmin(ProjectRequest):
    batch_id: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    actor: str = Field(min_length=1)
    task_ids: Optional[List[str]] = None
    approved: Literal[True]


class ClaimReviewTask(ProjectRequest):
    batch_id: str = Field(min_length=1)
    reviewer: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    lease_seconds: int = Field(default=900, ge=30, le=3600)


class ReviewLease(ProjectRequest):
    task_id: str = Field(min_length=1)
    reviewer: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    attempt: int = Field(ge=1)


class ReviewHeartbeat(ReviewLease):
    lease_seconds: int = Field(default=900, ge=30, le=3600)


class ReviewPageReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    offset: int = Field(ge=0)
    count: int = Field(ge=1, le=500)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class SubmitReviewResult(ReviewLease):
    action: Literal["accept_current", "set_translation", "defer", "flag_conflict"]
    member_patch: Dict[str, str] = Field(default_factory=dict)
    reviewed_member_keys: List[str] = Field(default_factory=list)
    reviewed_pages: List[ReviewPageReceipt] = Field(default_factory=list)
    reason: str = Field(min_length=1)
    baseline: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)


class ReviewTaskAdmin(ProjectRequest):
    task_id: str = Field(min_length=1)
    actor: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    approved: Literal[True]


class ReviewApplyRequest(ProjectRequest):
    plan_id: str = Field(min_length=1)
    approved: Literal[True]


class ExternalOutputObserveRequest(ProjectRequest):
    file_ids: Optional[List[str]] = None


class ExternalOutputAcceptRequest(ProjectRequest):
    observation_id: str = Field(min_length=1)
    actor: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    file_ids: Optional[List[str]] = None
    approved: bool = False


class LegacyMigrationInspectRequest(ProjectRequest):
    legacy_db_path: str = Field(min_length=1)
    sample_limit: int = Field(default=500, ge=1, le=5000)


class LegacyMigrationImportRequest(LegacyMigrationInspectRequest):
    actor: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    approved: bool = False
