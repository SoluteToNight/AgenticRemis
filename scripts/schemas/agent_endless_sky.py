"""Request schemas for the Endless Sky Agent operations (review §5).

The five capabilities of the minimal external-Agent contract accept plain
data (registered project id, file scope, candidate entries) and never a
provider configuration: no schema field here references a model provider,
because the local scan / read / validate / save / decide loop must complete
without one (review §5, 末段: provider 未配置不应成为前置条件).
"""
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from scripts.schemas.proofreading import AgentSaveProofreadingRequest, ProofreadingEntry


class AgentEndlessSkyScanRequest(BaseModel):
    """Scan a registered project over an optional file scope.

    ``file_scope=None`` scans every discovered Endless Sky resource;
    entries may be registered ``file_id``s, tree-relative file names or
    absolute translation file paths. Reviewed project-bound terminology and
    retained-English policy are loaded by default. ``glossary`` overrides
    individual renderings; ``declared_retained`` adds declarations for this
    request. Empty request collections do not disable project defaults.
    """

    project_id: str
    file_scope: Optional[List[str]] = None
    glossary: Dict[str, str] = Field(default_factory=dict)
    declared_retained: List[str] = Field(default_factory=list)
    policy_fingerprint: str = ""


class AgentEndlessSkyContextRequest(BaseModel):
    """Bounded entry view for one明确 key (review §5: 取上下文)."""

    project_id: str
    file_id: str
    key: str = Field(min_length=1)
    glossary: Dict[str, str] = Field(default_factory=dict)
    declared_retained: List[str] = Field(default_factory=list)
    reference_root: str = ""


class AgentEndlessSkySaveRequest(AgentSaveProofreadingRequest):
    """Agent revision submission with the same approval contract as
    ``/api/agent/proofread/save`` (``approved: true`` + nonblank
    ``base_revision``) plus the ES rule dependencies for the precheck.

    ``structure_patches`` is inherited from ``SaveProofreadingRequest`` for
    payload compatibility only, and is **rejected on the Endless Sky path**:
    ES resource structure is protected and only translation values may be
    edited. A non-empty ``structure_patches`` is forwarded to the service and
    answered with HTTP 422 ``structure_patches_rejected`` — it is never
    silently dropped (same contract as the GUI save path in
    ``game_adapters/proofreading.py``)."""

    glossary: Dict[str, str] = Field(default_factory=dict)
    declared_retained: List[str] = Field(default_factory=list)
    policy_fingerprint: str = ""
    config_revision: str = ""


class AgentEndlessSkyDecisionRequest(BaseModel):
    """Record a review decision on one persisted issue (review §5: 记录决定).

    ``accepted`` = 当前译文 (``accepted_reasonable``), ``deferred`` = 暂缓
    (structured assessment, status unchanged), ``ignored`` = 忽略质量误报.
    ``observation_fingerprint`` guards against deciding on a stale
    observation; structural errors cannot be exempted by any decision.
    """

    project_id: str
    issue_id: str = Field(min_length=1)
    decision: Literal["accepted", "deferred", "ignored"]
    reason: str = Field(min_length=1)
    observation_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class AgentEndlessSkyRecoverRequest(BaseModel):
    project_id: str
    operation_id: str = Field(min_length=1)
    approved: Literal[True]


class AgentEndlessSkyAlignRequest(BaseModel):
    """Align a registered project's zh tree with a new upstream source tree
    (M5 step ③: 对齐).

    Provider-free and zero-model: ``source_root`` is a plain filesystem path
    (must exist and be shaped like an ES data tree — the discover root probe
    rejects arbitrary directories), ``report_path`` optionally names where
    the full alignment report JSON is written (default: the project data
    directory, beside ``.remis_errors.json`` and the source state file).
    ``glossary`` / ``declared_retained`` / ``policy_fingerprint`` are the
    plain-data rule dependencies of the post-alignment rescan, exactly as in
    :class:`AgentEndlessSkyScanRequest`.
    """

    project_id: str
    source_root: str = Field(min_length=1)
    report_path: Optional[str] = None
    glossary: Dict[str, str] = Field(default_factory=dict)
    declared_retained: List[str] = Field(default_factory=list)
    policy_fingerprint: str = ""


class AgentEndlessSkyTranslateJobRequest(BaseModel):
    """M6 step ②: translation job for the project's untranslated entries.

    Unlike the other Endless Sky operations this one *does* involve a model:
    the transport (model call function) is built per request from the existing
    Remis provider system (``api_provider`` + optional ``model``) and injected
    into the service, which itself never reads a key.  ``file_scope`` /
    ``glossary`` / ``declared_retained`` / ``policy_fingerprint`` keep the
    plain-data semantics of :class:`AgentEndlessSkyScanRequest`; ``glossary_id``
    optionally resolves a stored glossary through the existing terminology
    model (explicit ``glossary`` entries win on term collisions).  ``limit``
    caps how many candidates the job processes (empty word slots first, then
    quality-warning entries).
    """

    project_id: str
    file_scope: Optional[List[str]] = None
    limit: int = Field(default=20, ge=1, le=500)
    glossary: Dict[str, str] = Field(default_factory=dict)
    glossary_id: Optional[int] = Field(default=None, ge=1)
    glossary_locale: str = "zh-CN"
    declared_retained: List[str] = Field(default_factory=list)
    policy_fingerprint: str = ""
    api_provider: str = Field(min_length=1)
    model: str = ""


class AgentEndlessSkyPackageReleaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=1)
    git_repo_path: str = Field(min_length=1)
    release_tag: str = Field(min_length=1)
    output_dir: str = Field(min_length=1)
    language: str = "zh-CN"
    create_zip: bool = True
    create_source_zip: bool = False
    expected_commit_sha: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
    snapshot_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    approved: bool = False


__all__ = [
    "AgentEndlessSkyScanRequest",
    "AgentEndlessSkyContextRequest",
    "AgentEndlessSkySaveRequest",
    "AgentEndlessSkyDecisionRequest",
    "AgentEndlessSkyAlignRequest",
    "AgentEndlessSkyTranslateJobRequest",
    "AgentEndlessSkyPackageReleaseRequest",
    "ProofreadingEntry",
]
