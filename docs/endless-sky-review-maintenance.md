# Endless Sky review coverage and source-bound maintenance

This document describes the implemented part of replacement milestone M3.
External-output observe/accept, additional audit parity and legacy-state migration
are separate unfinished gates. Do not treat this document as production cutover
approval.

## English source versions and archive writes

ES source versions use an `es-source-v1:` marker derived from an immutable source
snapshot. The snapshot includes every supported source resource's relative path,
raw byte hash, exact entry keys/English values and a content-addressed copy of its
original text. A nontext change to conditions or weights therefore has a different
source identity even when all displayed English strings remain the same.

Planning freezes this evidence without updating translated archive rows. Applying
creates a source version transactionally, preserving historical versions. Only
previously accepted archive values with exactly matching path, key, English and
language are carried into the new version. Current target files are not read as
authority for this carry-over. This prevents source initialization from silently
accepting unrelated external edits.

Each controlled save records its explicit archive version and selected English
values. Archive updates verify source identity and compare the archived before
values in the same transaction. They no longer infer a version from translation
timestamps. Empty strings are values; absence is distinct and rollback deletes a
new translation row when the before-image was absent. Source-version creation and
seeding are one transaction, so a failed seed leaves no half-populated version.

Import initializes the canonical source version and reports both its version ID
and the original upload version ID. The source snapshot reference is retained in
the import report. The initial upload's history is not overwritten.

Save journals now use schema version 2. Older journals remain readable for
inspection, but recovery does not guess an omitted archive source binding.

## Current review coverage

The review ledger's schema version 3 adds active receipt, requirement and example
indexes alongside the existing batch ledger. Full evidence remains in immutable
artifacts; these indexes do not replace source/target files as authority.

`GET /api/agent/endless-sky/reviews/coverage?project_id=...` returns current unit
and member counts, per-file completion and failed files. Optional `file_ids`
restrict evaluation to known translation files. Unit states are:

- `reviewed`: a complete application and its origin operation remain verified;
  current unit contents, English revision, project configuration, dependencies
  and archived member values still match its receipt.
- `required`: a source change still needs an explicit complete review result.
- `stale`: a prior receipt exists but no longer proves the current state.
- `unreviewed`: no applicable receipt exists.

One save does not complete a file. File completion is derived from all applicable
units. Scans of previously reviewed files refresh their status after an external
edit or verification failure. Ordinary target edits invalidate affected root
contexts; independent unchanged roots in the same file retain their receipts.
English file and project configuration revisions are conservatively checked as
whole revisions.

Receipt publication occurs after every selected file is verified. A failed or
interrupted application does not count as a completed review. Rollback restores
the prior receipt pointers and source-review requirements. A newer review of the
same unit prevents rollback of the older review, even if its text is unchanged.

## Work queue versus diagnostics

`GET /api/agent/endless-sky/reviews/queue` returns pending units by default. It
includes `selector_key` for creating a complete-group review batch without sending
all member keys. `states` can select reviewed/unreviewed/stale/required units.

The first response returns an immutable `queue_id`; use it with offset/limit for
stable pagination. It is explicitly an as-observed snapshot, not a claim that the
same work is still current. Batch creation and result submission recheck current
facts. Failed files are retained in the response and do not disappear into an
apparently empty completed queue.

Diagnostics remain a separate view of structural and quality findings. A source
change enters the review queue without becoming a structural blocker. Its review
requirement is persisted independently of translation provenance: a model-style
direct save cannot make the human-review requirement disappear. Complete external
review and Admin application clear only matching source requirements. Diagnostic
ignore/accept decisions cannot waive this workflow requirement.

Issue decisions now require `observation_fingerprint`. Before saving an assessment,
Remis checks the actual registered target, current source binding, live entry or
line values and relevant current rendering. Editing a file without rescanning
does not make its old sidecar observation safe to accept. An unreadable issue file
is an error, not an empty issue list.

## Current reviewed examples

`GET /api/agent/endless-sky/reviews/examples?project_id=...&source=...&field_role=...`
returns exact, field-compatible examples from still-valid review receipts.
Examples include result ID, reviewer, owner identity and `reference_only: true`.
Rolled-back, changed, unaccepted or unverifiable values are excluded.

The same examples appear in entry context, reviewer evidence and the built-in
translation prompt alongside the read-only legacy TM references. They remain
reference material; neither source overrides nor automatic archive reuse are
introduced. Missing historical stores are not initialized by a lookup.

## Verification boundaries

The isolated regressions cover current-English source binding, preservation of
old versions, code-only source changes, seed failure, legal empty/absent values,
source re-review across direct saves, completion/rollback and old issue decisions.
Technical fixtures and existing reviewed translations are used without provider
calls. The active checkpoint records the current test gate and remaining work.
