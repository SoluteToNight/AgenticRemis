# Registering a game for Agent translation runs

Implement the existing `GameAdapter` contract in `scripts/core/game_adapters`.
Register the factory in `game_adapters/registry.py` and provide a game profile
under `data/config`. Discovery identifies resources. Parse and render preserve
stable resource-relative paths, entry keys, and the rest of the source syntax.
The default translation run uses the adapter's normal render and validation
methods and creates new output after approval.

Add a `translation_run_policy()` factory to your adapter only when the game
needs specialized behavior. Return a stateless `TranslationRunPolicy`:

- `entry_metadata` adds JSON-safe parser metadata to the frozen entry.
  `entry_keys` selects which fields workers receive.
- `prepare` can enrich the frozen snapshot, filter selected entries and
  return project terminology and an immutable policy state. Declare the
  supported `modes` explicitly. `group_entries` and `batch_evidence` can
  preserve game-specific semantic units and provide reference evidence.
- `visible_text`, `validate_entry`, `allows_empty` and `retains_source`
  customize validation. Worker requests still carry the original source.
- If the game needs a custom writeback target, declare its `apply_modes`,
  implement a read-only `plan_apply` and `preview_apply`, then implement
  retry-safe `apply` with source/target revision checks and durable receipts.
  Remis owns the run, lease, approval and journal. Keep persisted policy
  keys, plans and receipts compatible across updates.

Use an isolated AppData with a small game fixture. Register resources, create
a run, claim and read a batch, submit a rejected and a corrected translation,
then plan, approve, apply, and inspect the rendered resource. For custom
writeback, also test a stale target and a replay of the same approved plan.
Use the [Agent translation-runs contract](../../../.agents/skills/remis-agent/references/translation-runs.md)
for the HTTP workflow and `tests/test_agent_translation_runs.py` for a
minimal policy example.
