"""End-to-end external translation using local HTTP and an isolated archive."""
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp.client import Client

from scripts.core.agent_autonomous_translation_repository import AutonomousTranslationRepository
from scripts.core.agent_autonomous_translation_service import AutonomousTranslationService
from scripts.mcp_adapter.client import AgentApiClient
from scripts.mcp_adapter.server import create_server
from scripts.routers import agent_autonomous_translation
from tests.test_agent_batch_workflow import batch_environment  # noqa: F401

BASE = "/api/agent/autonomous-translation"


@pytest.fixture
def local_translation(batch_environment):
    env = batch_environment
    repo = AutonomousTranslationRepository(env["tmp_path"] / "autonomous.sqlite")
    service = AutonomousTranslationService(
        repo, env["artifacts"], env["manager"], env["archive"], env["tmp_path"] / "output", None,
    )
    app = FastAPI()
    app.include_router(agent_autonomous_translation.router)
    app.dependency_overrides[agent_autonomous_translation.get_service] = lambda: service

    @app.get("/api/agent/preflight")
    def preflight():
        return {"status": "ready"}

    return app, env


def test_autonomous_translation_claim_context_submit_accept_and_apply(local_translation):
    app, env = local_translation
    with TestClient(app) as client:
        project = "project-mars"
        assert client.get(f"{BASE}/projects/{project}/files").json()["items"][0]["file_id"] == "source-1"
        create_request = {
            "project_id": project, "file_ids": ["source-1"], "target_locale": "zh-CN", "instructions": "Game terminology",
            "idempotency_key": "test-batch",
        }
        created = client.post(f"{BASE}/batches", json=create_request)
        assert created.status_code == 200, created.text
        assert client.post(f"{BASE}/batches", json=create_request).json() == created.json()
        assert client.post(f"{BASE}/batches", json={**create_request, "instructions": "Changed"}).status_code == 409
        batch = f"{BASE}/batches/{created.json()['id']}"
        claim = client.post(f"{batch}/claim", json={"worker_id": "reviewer"}).json()["task"]
        assert client.post(f"{batch}/claim", json={"worker_id": "other"}).json()["task"] is None
        assert client.post(f"{batch}/claim", json={"worker_id": "reviewer"}).json()["task"]["lease_id"] == claim["lease_id"]

        file = f"{batch}/files/source-1"
        page = client.get(f"{file}/context", params={"limit": 1}).json()
        assert page["next_offset"] == 1
        assert page["items"][0]["source"] == "Concrete source"
        assert page["items"][0]["context"].endswith("context-a")
        assert page["instructions"] == "Game terminology"
        assert client.get(f"{file}/context", params={"view": "source"}).json()["items"][0].startswith("ID,Text")
        entries = client.get(f"{file}/context").json()["items"]
        result_body = {"lease_id": claim["lease_id"], "translations": {e["id"]: "译文" + e["key"] for e in entries}}
        assert client.post(f"{file}/submit", json={**result_body, "lease_id": "stale"}).status_code == 409
        assert client.post(f"{file}/submit", json={**result_body, "translations": {"other": "译文"}}).status_code == 422
        submission = client.post(f"{file}/submit", json=result_body)
        assert submission.status_code == 200, submission.text
        assert client.post(f"{file}/submit", json=result_body).json() == submission.json()
        assert client.get(f"{file}/result").json()["entries"][0]["translation"] == "译文1001"
        assert not env["manager"].registered_paths

        approval = {"result_ids": [submission.json()["result_id"]]}
        assert client.post(f"{batch}/accept", json=approval).status_code == 409
        accepted = client.post(f"{batch}/accept", json={**approval, "approved": True})
        assert accepted.status_code == 200, accepted.text
        plan = client.post(f"{batch}/apply-plan")
        assert plan.status_code == 200, plan.text
        output = {"apply_plan_id": plan.json()["id"]}
        assert client.post(f"{batch}/apply", json=output).status_code == 409
        applied = client.post(f"{batch}/apply", json={**output, "approved": True})
        assert applied.status_code == 200, applied.text
        assert applied.json()["apply_status"] == "applied"
        assert applied.json()["provider_calls"] == 0
        translated = Path(applied.json()["output_paths"][0]) / "Game.csv"
        assert "1001,Concrete source,译文1001,voice-a,context-a" in translated.read_text(encoding="utf-8-sig")
        assert "译文" not in env["source_file"].read_text(encoding="utf-8")
        assert client.post(f"{batch}/apply", json={**output, "approved": True}).json()["output_paths"] == applied.json()["output_paths"]
        assert len(env["manager"].registered_paths) == 1

        followup = client.post(f"{BASE}/batches", json={**create_request, "idempotency_key": "followup-batch"}).json()
        next_endpoint = f"{BASE}/batches/{followup['id']}"
        next_claim = client.post(f"{next_endpoint}/claim", json={"worker_id": "reviewer"}).json()["task"]
        next_file = f"{next_endpoint}/files/source-1"
        followup_entries = client.get(f"{next_file}/context").json()["items"]
        assert [entry["current_target"] for entry in followup_entries] == ["译文1001", "译文1002"]
        revised = client.post(f"{next_file}/submit", json={
            "lease_id": next_claim["lease_id"], "member_patch": {followup_entries[0]["id"]: "修订"},
        })
        assert revised.status_code == 200, revised.text
        assert [entry["translation"] for entry in client.get(f"{next_file}/result").json()["entries"]] == ["修订", "译文1002"]


def test_autonomous_translation_rejects_stale_source_and_reclaims_task(local_translation, monkeypatch):
    from scripts.core import agent_autonomous_translation_repository

    app, env = local_translation
    with TestClient(app) as client:
        created = client.post(f"{BASE}/batches", json={
            "project_id": "project-mars", "file_ids": ["source-1"],
            "target_locale": "zh-CN", "idempotency_key": "stale-source",
        }).json()
        batch = f"{BASE}/batches/{created['id']}"
        first = client.post(f"{batch}/claim", json={"worker_id": "first"}).json()["task"]
        clock = type("Clock", (), {"time": staticmethod(lambda: first["lease_expires_at"] + 1)})
        monkeypatch.setattr(agent_autonomous_translation_repository, "time", clock)
        next_task = client.post(f"{batch}/claim", json={"worker_id": "other"}).json()["task"]
        assert next_task["lease_id"] != first["lease_id"]

        file = f"{batch}/files/source-1"
        frozen = client.get(f"{file}/context").json()["items"]
        env["source_file"].write_text("ID,Text,Translation,VoiceActor,Context\n1001,Changed,,voice-a,context-a\n",
                                      encoding="utf-8", newline="")
        assert client.get(f"{file}/context").json()["items"] == frozen
        response = client.post(f"{file}/submit", json={
            "lease_id": next_task["lease_id"],
            "translations": {entry["id"]: "新译文" for entry in frozen},
        })
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "conflict"
        assert response.json()["conflict_code"] == "source_revision_conflict"
        assert client.get(f"{file}/result").json()["entries"][0]["translation"] == "新译文"
        assert client.post(f"{batch}/apply-plan").status_code == 409


@pytest.mark.asyncio
async def test_autonomous_translation_mcp_reads_frozen_source(local_translation):
    app, _ = local_translation
    api = AgentApiClient(transport=httpx.ASGITransport(app=app))
    async with Client(create_server(api)) as mcp:
        batch = await mcp.call_tool("remis_translation_batch", {"request": {
            "project_id": "project-mars", "file_ids": ["source-1"], "target_locale": "zh-CN",
            "idempotency_key": "mcp-batch",
        }})
        assert not batch.is_error, batch.content
        context = await mcp.call_tool("remis_translation_context", {
            "batch_id": batch.structured_content["data"]["id"], "file_id": "source-1",
        })
        assert not context.is_error, context.content
        assert context.structured_content["data"]["items"][0]["source"] == "Concrete source"
