"""Inputs for Remis-managed translation performed by external workers."""
from typing import Literal

from pydantic import Field

from .agent_batch import StrictInput


class TranslationRunRequest(StrictInput):
    project_id: str = Field(min_length=1, max_length=200)
    source_version: str = Field(min_length=1, max_length=200)
    file_ids: list[str] | None = Field(default=None, min_length=1, max_length=2000)
    source_column: Literal["Text", "Translation"] = "Text"
    target_locale: str = Field(pattern=r"^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
    game_language_slot: str | None = Field(default=None, max_length=100)
    term_release_id: str | None = Field(default=None, max_length=100)
    allow_provisional_terms: bool = False
    style_guide: str = Field(default="", max_length=20000)
    group_size: int = Field(default=30, ge=1, le=100)
    max_group_chars: int = Field(default=12000, ge=1000, le=60000)
    max_entry_attempts: int = Field(default=3, ge=1, le=10)
    mode: str = Field(default="full", pattern=r"^[a-z][a-z0-9_]{0,63}$")
    apply_mode: str = Field(default="new_output", pattern=r"^[a-z][a-z0-9_]{0,63}$")


class TranslationClaimRequest(StrictInput):
    lease_seconds: int = Field(default=900, ge=30, le=3600)


class TranslationLeaseRequest(StrictInput):
    lease_token: str = Field(pattern=r"^[a-f0-9]{32}$")


class TranslationEntryResult(StrictInput):
    entry_id: str = Field(min_length=1, max_length=64)
    translation: str | None = Field(default=None, max_length=180000)
    review_note: str | None = Field(default=None, min_length=1, max_length=4000)


class TranslationSubmitRequest(TranslationLeaseRequest):
    entries: list[TranslationEntryResult] = Field(min_length=1, max_length=100)


class TranslationResolveRequest(StrictInput):
    entries: list[TranslationEntryResult] = Field(min_length=1, max_length=100)
    approved: bool = False
