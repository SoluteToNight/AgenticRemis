"""Agent facade over the shared, restartable ES save business operation."""
from __future__ import annotations

from scripts.core.services.endless_sky_durable_save import EndlessSkyDurableSave
from scripts.core.services.proofreading_service import ProofreadingDataError


class EndlessSkyRevisionSaver:
    def __init__(self, service):
        self.service = service

    async def save_revision(self, project_id, file_id, entries, base_revision, *,
                            structure_patches=None, glossary=None, declared_retained=None,
                            policy_fingerprint="", config_revision="", source_revision="",
                            idempotency_key=""):
        if list(structure_patches or []):
            raise ProofreadingDataError(
                "structure_patches_rejected",
                "Endless Sky resource structure is protected; edit translation values only.", status_code=422)
        project, record = await self.service._translation_file(project_id, file_id)
        normalized = [{"key": str(entry["key"]), "translation": str(entry.get("translation") or "")}
                      for entry in entries]
        return await EndlessSkyDurableSave(self.service.proofreading, project).save(
            file_id, record["file_path"], normalized, base_revision, source_revision,
            config_revision=config_revision, idempotency_key=idempotency_key,
            glossary=glossary, declared_retained=declared_retained)
