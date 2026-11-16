"""Endless Sky agent service save-entry contract (fix batch regression).

The ES save path protects resource structure: a non-empty
``structure_patches`` payload is a request-shape error at the
``save_revision`` entry — a typed ``ProofreadingDataError`` with
``structure_patches_rejected`` / HTTP 422 — never a silently dropped field
(the GUI path raises the same contract in
``game_adapters/proofreading.py:save_proofread_data``). The route maps the
typed error exactly like ``routers/proofreading.py`` does, and the request
schema documents the ES-path rejection on the inherited field.
"""
from __future__ import annotations

import asyncio

import pytest

from scripts.core.services.endless_sky_agent_service import EndlessSkyAgentService
from scripts.core.services.proofreading_service import ProofreadingDataError
from scripts.schemas.agent_endless_sky import AgentEndlessSkySaveRequest

PATCH = {"entry_id": "entry-1", "line_start": 1, "line_end": 2, "content": "x"}


def _service() -> EndlessSkyAgentService:
    # The entry rejection fires before any project/file resolution, so the
    # proofreading dependency is never touched on this path (None is safe).
    return EndlessSkyAgentService(proofreading_service=None)


def test_save_revision_rejects_nonempty_structure_patches():
    with pytest.raises(ProofreadingDataError) as excinfo:
        asyncio.run(_service().save_revision(
            "project", "file", [{"key": "k", "translation": "v"}], "rev",
            structure_patches=[PATCH]))
    assert excinfo.value.code == "structure_patches_rejected"
    assert excinfo.value.status_code == 422
    # message 说明 ES 资源结构受保护，只能改译文值。
    assert "structure" in excinfo.value.message.lower()
    assert "translation values" in excinfo.value.message.lower()


def test_save_revision_entry_check_passes_empty_and_omitted_patches():
    # Empty / omitted patches must pass the entry check: the call proceeds to
    # project resolution, which fails on this bare stack with a plain
    # exception that is NOT the typed structure rejection.
    with pytest.raises(Exception) as empty:
        asyncio.run(_service().save_revision(
            "project", "file", [{"key": "k", "translation": "v"}], "rev",
            structure_patches=[]))
    assert not isinstance(empty.value, ProofreadingDataError)
    with pytest.raises(Exception) as omitted:
        asyncio.run(_service().save_revision(
            "project", "file", [{"key": "k", "translation": "v"}], "rev"))
    assert not isinstance(omitted.value, ProofreadingDataError)


def test_schema_parses_inherited_structure_patches_and_documents_rejection():
    """schema 层：字段仅为载荷兼容而继承；ES 路径拒绝在 docstring 显式声明。"""
    request = AgentEndlessSkySaveRequest(
        project_id="p", file_id="f", approved=True, base_revision="rev",
        entries=[{"key": "k", "translation": "v"}],
        structure_patches=[PATCH])
    # The inherited field still parses, so a client payload reaches the
    # service and gets the typed rejection there (schema does not drop it).
    assert [patch.model_dump() for patch in request.structure_patches] == [PATCH]
    doc = AgentEndlessSkySaveRequest.__doc__ or ""
    assert "structure_patches" in doc
    assert "structure_patches_rejected" in doc
    assert "422" in doc
