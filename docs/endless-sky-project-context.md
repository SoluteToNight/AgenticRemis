# Endless Sky project context

ES scan, entry context, candidate precheck, controlled save, post-save rescan,
alignment rescan and translation jobs share `EndlessSkyProjectContextService`.
No provider is required for local review operations.

## Terminology and policy

Project glossary bindings are read from the same Remis database as the project.
Only `reviewed` and `approved` terms with a still-valid review basis and alias
review basis become mandatory renderings. Candidate, pending, rejected and
edited-but-not-reviewed terms are excluded. Aliases are included. Conflicting
renderings for the same source surface are reported in `term_conflicts` and
are omitted from the flat mandatory map; semantic arbitration remains a review
responsibility. Unbound commodity glossaries are not loaded automatically.

Request `glossary` values override individual resolved renderings. Request
`declared_retained` values extend the project declarations. Sending `{}` or `[]`
does not disable the project defaults. A translation job may additionally load
`glossary_id`; the same reviewed-only eligibility applies.

Persist project policy through the existing project configuration route:

```http
POST /api/project/{project_id}/config
Content-Type: application/json

{
  "endless_sky": {
    "declared_retained": ["An intentionally retained complete source value"],
    "reference_root": "E:/project/reference-documents"
  }
}
```

`endless_sky` replaces that policy section; omitted fields take their documented
empty defaults. GET on the same route returns the saved section. Declarations
are exact complete source values, not patterns or global substring exemptions.
Unchanged English is a non-blocking quality warning even with no declarations.
Values consisting only of engine variables are not English residuals.
Declarations classify exact retained values as informational; they do not
change terminology's semantic interpretation or exempt structural errors.

Scan and context responses include `project_context`, with the loaded glossary
IDs, effective term count, conflicts, declarations, rule version and
`config_revision`. Context also exposes `config_revision` at the top level.
Send that revision with `base_revision` and the context's `source_revision`
when saving. A changed source, project policy or bound terminology rejects a
stale submission with HTTP 409 before saving. All three ES save routes require
the source and configuration revisions; old clients receive HTTP 428 and must
reload context. Translation jobs carry these checks automatically from preparation
to save. Existing GUI loads, saved drafts and revision checks carry the same
source/configuration fields; a draft from different or unknown ES evidence is
presented as a conflict rather than restored against a new baseline.
When using request-level glossary or declaration additions, pass the same
additions to context and save. A context-only reference directory override
does not change the save revision; persisted project policy changes do.

## Evidence for agents and models

Entry context and translation prompts use the same read-only evidence service:

- The current translation is included in the model prompt, with an instruction
  to preserve an already accurate, fluent value and make only justified changes.
- The distilled legacy TM provides up to three active, exact-source precedents,
  preferring the same field role and allowing records with no recorded role.
  Superseded, conflict and incompatible-role records are excluded. Each result
  carries its legacy ID, provenance, status and `reference_only=true`.
- Reference paths default to the project's terminology import report. A saved
  `reference_root` or explicit context request root overrides that directory.
  The file namespace, general and universal documents are considered, with
  explicit availability information. Relevant paragraphs are selected by
  source and terminology overlap, capped at 2,000 characters per document and
  6,000 characters total, with truncation indicated and full paths retained.

History lookups open SQLite in read-only mode. A missing reference database is
not initialized. Unavailable history or documents do not block structural
validation or saving. Evidence is never automatically copied into the archive
or saved as a candidate, and does not override source facts or reviewed terms.
There is no fuzzy/FTS retrieval or automatic terminology adjudication here.

## Verification

`tests/test_agent_endless_sky_project_context.py` covers bound defaults without
request term maps, reviewed-only eligibility, policy persistence, context/save
revision conflicts, candidate and rescan consistency, prompt evidence and
read-only/missing history. Fixtures use temporary project trees and databases;
model transport is a stub. No production translations are changed by tests.

## Restartable save operations

ES Agent saves and the existing proofreading save routes share a durable save
service. `idempotency_key` is optional; without it, the exact request fingerprint
identifies the operation. Same-key/different-payload requests are rejected.

Each operation records a before-image, candidate hash, submitted keys, reviewed
source/configuration, archive and scoped metadata evidence under the project's
hidden `.remis_es_operations/` directory. The versioned journal advances through
`prepared`, `file_committed`, `archive_committed`, `metadata_committed`, `verified`.
The OS project lock is released by process exit. An unfinished save blocks new
project saves and alignment until recovery completes.

- `GET /api/agent/endless-sky/operations/{operation_id}?project_id=...` reads state.
- `GET /api/agent/endless-sky/operations/{operation_id}/verify?project_id=...`
  rechecks file/source/configuration, archive, acknowledgement and source provenance.
- `POST /api/agent/endless-sky/operations/recover` resumes the recorded operation.
- `POST /api/agent/endless-sky/operations/rollback` restores a verified operation's
  scoped before-images. Recovery and rollback accept project ID, operation ID and
  `approved: true`; neither invokes a model.

A recoverable failure returns HTTP 409 `es_save_recovery_required`, operation ID
and last durable stage, rather than a generic failure suggesting nothing changed.
Recovery validates current content and refuses unrelated edits. A rollback first
checks its before/after evidence; `rolling_back` is itself restartable. Restoring
one file's issue/provenance/member state preserves unrelated files' metadata.
One saved entry leaves its file in `proofreading`; it does not establish complete
review coverage. The replacement milestone adds a separate coverage ledger.

Ruleset `es-v2` also protects literal backslash escape identity and multiplicity.
Test evidence is tracked in `archive/developer-history/pre-cleanup-2026-12-11/docs/endless-sky-tm-replacement-progress.md`.
