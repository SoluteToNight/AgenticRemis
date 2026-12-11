# Endless Sky external review workflow

This workflow runs entirely in Remis's local business API. It never creates a
provider transport. An external reviewer submits language decisions; an Admin
accepts results and separately applies a validated plan. `accept_current` is a
real review result even when a unit has no diagnostic issue.

Call `/api/agent/preflight` before an operator workflow. Provider configuration
is not a prerequisite for the local operations below. `approved: true` records
existing authorization for the concrete Admin operation, not a model charge.

## Frozen units and evidence

The task unit is a complete physical description, spaceport, conversation,
Phrase, News definition or substitutions collection, or an ordinary text field.
Selecting any member of a description selects the full group. Frozen artifacts
contain source and target members, original lines, ordered functional structure,
host identity, reviewed term policy and reference material. Root contexts are
content-addressed and shared across small tasks rather than copied repeatedly.

Phrase references, duplicate definitions, weights, replacement rules, News
activation/extension structure and reachable cross-file definitions remain
readable. Runtime definitions and candidate related entity descriptions are
available as separate paginated artifacts. Missing references and cycles are
reported, not guessed away. These references are contextual evidence, not
mandatory terminology decisions. A source inventory dependency detects newly
added definitions as well as modifications to known files.

Changes to consumed source, members, host context, runtime/reference dependencies,
reviewed term policy or review protocol invalidate the frozen task. Current
project configuration is conservatively versioned as a whole. Matching text with
changed terminology guidance does not silently retain the old review baseline.

## Reviewer and Admin sequence

All routes below are under `/api/agent/endless-sky/reviews`.

| Route | Purpose |
| --- | --- |
| `POST /batches` | Freeze a scope using project ID, actor, idempotency key and `approved: true`. Optional file scope/member keys select complete units. |
| `GET /batches/{id}` and `/batches/{id}/tasks` | Read persistent task counts and paginated task identities. |
| `POST /claim` | Reviewer/session atomically claims one task or resumes its current lease. |
| `POST /heartbeat` | Renew the exact task/session/attempt lease. |
| `GET /tasks/{id}/context` | Read frozen members and term/reference evidence, with offset/limit and explicit truncation. |
| `GET /tasks/{id}/context/{digest}` | Read a bound root context artifact page. |
| `GET /tasks/{id}/runtime/{digest}` | Read a bound runtime or related entity artifact page. |
| `GET /tasks/{id}/dependencies` | Page through the complete dependency/definition index when the context summary is truncated. |
| `GET /tasks/{id}/terminology?query=...` | Look up frozen reviewed terms, aliases and policies by source or target text. |
| `POST /submit` | Record an immutable reviewer decision, without editing translations. |
| `GET /results/{id}` and `/tasks/{id}/history` | Read a preserved result and the task's result/retraction history. |
| `POST /accept` | Admin accepts submitted results, optionally an explicit task selection. |
| `POST /plans` | Validate accepted results and create one application plan grouped by file. |
| `GET /plans/{id}` | Read durable plan stage, per-file outputs and any error. |
| `POST /apply` | Apply or recover the plan through the shared durable save operation. |
| `POST /rollback` | Restore the plan's scoped before-images, in reverse file order. |
| `POST /batches/{id}/reclaim` | Reclaim expired leases. |
| `POST /retract` | Admin returns an unapplied result to pending, preserving its immutable history. |

Every read identifies the project as well as the batch/task/plan; identities from
another project are rejected. Explicit empty selection lists select nothing;
omitted selection lists use the documented default scope.

The reviewer supplies `task_id`, `reviewer`, `session_id`, `attempt`, the returned
`baseline`, a reason and a result `idempotency_key`. Actions are:

- `accept_current`: preserve all frozen target values, with no patch.
- `set_translation`: submit only changed members in `member_patch`.
- `defer`: record why evidence is insufficient; no translation patch.
- `flag_conflict`: record a conflict; no translation patch.

For accept/set, `reviewed_member_keys` must identify every frozen member exactly
once, including unchanged members. Read additional pages when `truncated` is
true. The server fills unchanged values from the frozen baseline only after this
explicit complete-group confirmation. Variables, literal escapes and token
encoding are structurally validated before a candidate is accepted.

For large groups, use `reviewed_pages` instead of enumerating all member keys.
Each nonempty context page returns a `member_page_receipt` containing offset,
count and a digest bound to that frozen page's complete contents. Submit all
receipts after reviewing the pages; the server verifies their digests and full
member coverage. Partial coverage and mixed key/receipt confirmation are rejected.
This keeps a large group's submission small without dropping unchanged members
or letting a truncated page stand for the whole task.

Results preserve reviewer, attempt, reason, frozen snapshot and proposed complete
values. Identical retries return the original result, including after the lease
ends. Reusing a key for another payload fails. A valid proposal whose live baseline
became stale is retained with conflict disposition; it is not silently discarded
or accepted. A stale group needs a new batch; retraction does not relabel an old
snapshot as current.

## Application and recovery

Admin acceptance does not change a target file or archive. Planning merges only
accepted results, checks current evidence and prechecks the candidate file.
Application serializes project metadata and writes each file once, preserving
unselected current values. Changes to dependency files made by that same plan
are recognized by their recorded candidate hashes; unrelated changes are refused.

Accepted results are reserved to a single active application. Retraction cannot
detach a result from an interrupted application. Recover or roll back that plan
first. A hard exit after a file save but before its batch receipt is recoverable:
the stable per-file operation key reuses the verified save instead of applying
it twice. Plan state and operation state are separately queryable.

Rollback restores only the selected file's member provenance, issue records and
archive values; unrelated files retain their current metadata. Once rollback
starts, retrying application continues rollback rather than reversing that intent.
Do not overwrite external edits to force recovery. A verified per-file save is
not proof that the whole project has been reviewed; coverage and external-edit
acceptance are separate replacement milestones.

## Storage and compatibility

The workflow extends Remis's existing `agent_batch/batch.sqlite` with typed
task/result indexes (version 2) and coverage/requirement/example indexes (version 3).
The storage follows the bound project database directory. Existing batch records, native Batch jobs and
conversion jobs are retained. Content-addressed evidence uses the existing
`agent_batch/artifacts` store. Future unsupported database versions are refused.
No old TM state-machine tables are copied into Remis.

Runtime definition lists, dependency lists, terminology catalogs and root evidence
are independently content-addressed. A large common News collection is stored once
and referenced by tasks rather than copied into every frozen task. Context replies
bound their member/definition pages explicitly; `related_terms_scope` describes
whether the terms shown belong to the returned member page and host entity.

The implementation checkpoint and test evidence are recorded in
`archive/developer-history/pre-cleanup-2026-12-11/docs/endless-sky-tm-replacement-progress.md`. Production cutover and automatic corpus
rewriting are not authorized by development of this workflow.

Current coverage, source-bound archiving, issue decisions and reviewed examples
are described in `endless-sky-review-maintenance.md`. External-output
observe/accept and legacy-state migration remain unfinished replacement gates.
