"""Inputs for the provider-free Agent translation workflow."""
from typing import Literal

from pydantic import Field, StringConstraints, model_validator
from typing_extensions import Annotated

from scripts.schemas.agent_batch import StrictInput

Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")]
TranslationValues = dict[Identifier, Annotated[str, StringConstraints(min_length=1, max_length=200000)]]


class CreateTranslationBatch(StrictInput):
    project_id: Identifier
    idempotency_key: Identifier
    file_ids: list[Identifier] = Field(min_length=1, max_length=100)
    target_locale: str = Field(pattern=r"^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
    game_language_slot: str | None = Field(default=None, max_length=100)
    source_column: Literal["Text", "Translation"] = "Text"
    instructions: str = Field(default="", max_length=20000)


class ClaimTranslation(StrictInput):
    worker_id: Identifier


class SubmitTranslation(StrictInput):
    lease_id: Identifier
    translations: TranslationValues = Field(default_factory=dict, max_length=20000)
    member_patch: TranslationValues = Field(default_factory=dict, max_length=20000)
    defer_reason: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def check_outcome(self):
        if sum(bool(value) for value in (self.translations, self.member_patch, self.defer_reason.strip())) != 1:
            raise ValueError("Submit complete translations, a member patch, or a reason to defer.")
        return self


class AcceptTranslations(StrictInput):
    result_ids: list[Identifier] = Field(min_length=1, max_length=100)
    approved: bool = False


class ApplyTranslations(StrictInput):
    apply_plan_id: Identifier
    approved: bool = False
