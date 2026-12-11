"""Optional extension of GameAdapter for provider-independent runs.

Use a fresh, stateless policy for each operation. Only JSON data in
RunPreparation.state and batch evidence survives worker or backend restarts.
"""
from dataclasses import dataclass, field
from typing import Any


@dataclass
class RunPreparation:
    terms: list[dict[str, Any]] = field(default_factory=list)
    state: dict[str, Any] | None = None
    project: dict[str, Any] | None = None


class TranslationRunPolicy:
    state_key = "adapter_policy"
    apply_modes = frozenset({"new_output"})
    modes = frozenset({"full"})
    entry_keys = ("id", "key", "source", "context")

    def entry_metadata(self, entry):
        return {}

    def entry_context(self, relative, entry, context):
        return f"{relative}:{entry.line_number} {context}"

    def visible_text(self, source):
        return source

    def validate_entry(self, entry, translation):
        return []

    def allows_empty(self, entry):
        return False

    def retains_source(self, entry, state):
        return False

    async def prepare(self, manager, db_path, snapshot, settings):
        return RunPreparation()

    def group_entries(self, entries, settings):
        from scripts.core.batch_prompts import group_entries
        return group_entries(entries, settings)

    def batch_evidence(self, snapshot, state, project):
        """Optionally return a builder called once for each frozen batch."""
        return None

    def identity_parts(self, settings, release, state):
        """Keep old default-run IDs valid when adding optional request fields."""
        defaults = {"mode": "full", "apply_mode": "new_output"}
        identity_settings = {key: value for key, value in settings.items()
                             if key not in defaults or value != defaults[key]}
        parts = [identity_settings, release]
        if state is not None:
            parts.append(state)
        return parts

    async def plan_apply(self, run, snapshot, translations, manager, db_path):
        raise NotImplementedError

    def preview_apply(self, journal):
        raise NotImplementedError

    async def apply(self, journal, manager, archive):
        """Apply a previously approved plan, allowing idempotent retries."""
        raise NotImplementedError


def run_policy_for(adapter):
    factory = getattr(adapter, "translation_run_policy", None)
    return factory() if factory else TranslationRunPolicy()


def run_policy_for_game(game_id):
    from .registry import resource_adapter
    return run_policy_for(resource_adapter(game_id))
