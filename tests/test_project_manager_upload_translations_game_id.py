"""game_id passthrough from ProjectManager.upload_project_translations to the archive service.

Covers the passthrough at scripts/core/project_manager.py:1039: the project's stored
game_id must reach TranslationArchiveService.upload_project_translations verbatim so
structured games (project_zomboid, rimworld) are routed into the resource-adapter
scan instead of the paradox .yml/.yaml walk. The service layer is spied; the real
scan behavior is covered in tests/test_translation_archive_service.py.
"""
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from scripts.core.project_manager import ProjectManager


class _StubRecord:
    def __init__(self, data):
        self._data = data

    def model_dump(self):
        return dict(self._data)


class _StubRepository:
    """Minimal stand-in for ProjectRepository: only what the upload path touches."""

    def __init__(self, record):
        self._record = record
        self.history_entries = []

    async def get_project(self, project_id):
        return self._record

    async def add_history_entry(self, **kwargs):
        self.history_entries.append(kwargs)


def _manager(tmp_path: Path, stored_game_id) -> tuple[ProjectManager, MagicMock]:
    record = _StubRecord({
        "project_id": "proj-1",
        "name": "PZ Project",
        "game_id": stored_game_id,
        "source_path": str(tmp_path / "source"),
        "source_language": "en",
    })
    spy = MagicMock(name="archive_service")
    spy.upload_project_translations.return_value = {
        "status": "info", "message": "no matching translations", "match_count": 0,
    }
    manager = ProjectManager(
        project_repository=_StubRepository(record),
        archive_service=spy,
        db_path=str(tmp_path / "projects.sqlite"),
    )
    return manager, spy


async def test_structured_game_id_is_passed_through_to_archive_service(tmp_path):
    manager, spy = _manager(tmp_path, "project_zomboid")

    result = await manager.upload_project_translations("proj-1")

    spy.upload_project_translations.assert_called_once_with(
        project_id="proj-1",
        project_name="PZ Project",
        source_path=str(tmp_path / "source"),
        source_lang_code="en",
        game_id="project_zomboid",
    )
    assert result == {
        "status": "info", "message": "no matching translations", "match_count": 0,
    }


async def test_missing_game_id_is_normalized_to_empty_string(tmp_path):
    manager, spy = _manager(tmp_path, None)

    await manager.upload_project_translations("proj-1")

    assert spy.upload_project_translations.call_args.kwargs["game_id"] == ""


async def test_unknown_project_raises_before_reaching_archive_service(tmp_path):
    spy = MagicMock(name="archive_service")
    manager = ProjectManager(
        project_repository=_StubRepository(None),
        archive_service=spy,
        db_path=str(tmp_path / "projects.sqlite"),
    )

    with pytest.raises(ValueError, match="not found"):
        await manager.upload_project_translations("missing")
    spy.upload_project_translations.assert_not_called()
