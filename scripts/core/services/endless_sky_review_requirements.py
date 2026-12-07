"""Persist source re-review independently of translation provenance refreshes."""
from scripts.core.endless_sky_coverage_repository import EndlessSkyCoverageRepository
from scripts.core.services.endless_sky_save_operations import digest_bytes
from scripts.core.services.endless_sky_review_storage import review_storage_for


def changed_sources(document, expected):
    return {entry.key: digest_bytes(entry.value.encode("utf-8")) for entry in document.entries
            if entry.key in expected and entry.value != expected[entry.key]}


class EndlessSkyReviewRequirements:
    def __init__(self, manager, project_id):
        self.project_id = project_id
        self.repository = EndlessSkyCoverageRepository(review_storage_for(manager) / "batch.sqlite")
        self.current = {key: row["source_hash"] for key, row in self.repository.requirements(project_id).items()}

    def record(self, file_name, document, expected):
        changes = changed_sources(document, expected)
        if changes:
            self.repository.require(self.project_id, file_name, changes)
            self.current.update(changes)
        return self.current
