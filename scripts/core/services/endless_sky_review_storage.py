"""Use the storage adjacent to the explicitly bound Remis project database."""
from pathlib import Path


def review_storage_for(manager):
    return Path(manager.db_path).resolve().parent / "agent_batch"
