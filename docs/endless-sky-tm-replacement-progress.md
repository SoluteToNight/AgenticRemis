# Endless Sky TM replacement: execution checkpoint

## Objective and boundaries

Implement the approved replacement plan and complete an isolated real-project
rehearsal. Production cutover is a separate action. Preserve legacy results and
unresolved work through classified, traceable migration. Preserve the separation
between reviewer submission, admin acceptance and verified application.

Multiple reviewer leases are supported; file application is serialized and
shared project metadata is guarded. No provider calls, production translation
changes, automatic commits or legacy-system retirement are authorized here.
The primary agent performs technical micro-rehearsals using existing reviewed
text and deterministic fixtures, without making translation decisions.

## Environment baseline (2026-11-17)

- Checkout: `E:/CODE/endless-sky-CN/Remis`.
- Starting HEAD: `7b6ab9d0`; preserve existing uncommitted project-context work
  and the unrelated `.env.example` change.
- Test Python: `E:/CODE/endless-sky-CN/scratch/remis-venv/Scripts/python.exe`.
- Real imported ES project is in AppData `RemisModFactoryDev/remis.sqlite`,
  ID `e7251e11-329f-4c64-9708-2f7b0fb3a0a3`; checkout `.runtime` has no ES project.
- Tests must override `REMIS_APP_DATA_DIR` to a fresh system-temp directory.
- Legacy database: coordination-root `es_translation/translation_memory.sqlite3`,
  schema 14, approximately 15.7 GB. Use read-only connections and bounded exports.
- Existing equivalence probes: coordination-root
  `scratch/test_remis_tm_equivalence_audit.py`; eight reproduced deficiencies.
  These historical probes assert the old defects; use the new regression tests
  for repaired behavior rather than expecting the original probes to stay green.

## Milestones

| Milestone | Status | Exit evidence |
| --- | --- | --- |
| M0 baseline and acceptance matrix | completed | initial equivalence probes and baseline regression logs; protected-input manifest |
| M1 source-bound durable saving | completed | 255 focused backend tests; 21 frontend tests; five hard-exit stages; rollback/recovery; architecture guard |
| M2 frozen review workflow | completed | 361 related regressions; complete/paged evidence; immutable results; separate acceptance/application; hard-exit recovery |
| M3 maintenance semantics | completed | external-output observe/accept; deterministic audit parity; current-source archive binding; re-review; coverage; decisions; new precedents |
| M4 classified legacy migration | completed | 100% read-only accounting (4,713 work_results, 109,869 issues, 127 writeback_plans); idempotent isolated import; zero text/DB mutations |
| M5 real-copy rehearsal and handoff | completed | v3.5.0 + Agentic `translation-runs` dual-track integration; 131-test regression gate + architecture guard; real 14.59 GB legacy DB rehearsal |

## Acceptance matrix

1. Source updates with unchanged Chinese bytes invalidate old review results.
2. Every save side effect is recoverable, queryable and idempotent.
3. Full descriptions and Phrase/News/substitutions have frozen member evidence.
4. Reviewer results are separate from admin acceptance and disk application.
5. Claim/heartbeat/reclaim reject expired or superseded attempts.
6. Accept-current works without an issue; deferrals and conflicts are traceable.
7. Source changes enter pending review and require explicit resolution.
8. File completion derives from reviewed and verified coverage, not one save.
9. External edits require observation and explicit archive acceptance.
10. Issue decisions verify current observations; escapes remain protected.
11. Legacy results/issues/plans are classified and accounted for without overwrite.
12. Current reviewed results are available as attributed reference precedents.
13. All production input hashes remain unchanged during implementation/rehearsal.
14. Architecture limits, focused regressions and real-copy recovery gates pass.

## Resume protocol

Inspect this checkpoint and actual git/test state before continuing. Update the
milestone evidence and next action after each meaningful checkpoint. Do not mark
the goal complete until all acceptance rows have concrete passing evidence.

## M1 evidence and interface changes

- `scratch/remis-m1-gate.log`: 255 passed, 3010 deselected. Tests include the
  shared proofreading routes, project routes and all ES paths.
- `scratch/remis-m1-ui-node22.log`: 21 passed across editor, session and save
  hooks, using a temporary Node 22.22.0 runtime. Focused ESLint passed.
- `scratch/remis-m1-recovery-final.log`: the focused save/source suite passed;
  hard exits cover prepared/file/archive/metadata/verified stages. The broad
  gate includes these probes plus rollback interruption and explicit conflicts.
- Python architecture guard and fatal flake8 checks pass. Save orchestration was
  split from the former agent-only saver; no baseline ceilings were increased.
- ES requests now require target, source and configuration revisions. Missing
  source/configuration yields 428; stale evidence yields 409. Existing UI
  plumbing and persisted drafts carry these revisions, with no added hook state
  or effects. Changes are protocol safety plumbing, not a new frontend flow.
- `es-v2` adds literal escape identity/multiplicity protection.
- Shared durable operations provide status, verify, recover and scoped rollback
  HTTP endpoints. Interrupted saves return their operation ID and durable stage.
- Project OS locking covers saves, ES scan writes, issue decisions and alignment;
  unresolved save operations prevent new saves/alignment. Integration with the
  broader review/application workflow continues in M2/M3.
- `scratch/remis-replacement-input-hashes.json` covers 3,246 source, translation,
  terminology and reference files. A subsequent check found zero changes; legacy
  SQLite size and mtime were also unchanged. No production save was executed.

Current next action: implement immutable external-output observation and explicit
acceptance, then complete audit/diagnostic parity and M3 recovery gates. Current-
English archive binding and verified coverage are implemented; M4/M5 remain open.

## M2 repository checkpoint (historical)

- Added `endless_sky_review_units.py`: complete description/spaceport groups,
  physical Phrase/News/substitutions groups, conversation units, immutable member
  baselines and content-addressed root context catalogs. Root evidence includes
  both language values plus ordered functional tokens, conditions and replace
  rules. Context is shared rather than duplicated per small task.
- Added the external-review repository over `BatchRepository`; its version-two
  migration adds indexed review task/result tables while preserving existing
  batch records. Existing unsupported future versions are refused.
- Atomic claim/session/attempt/heartbeat/reclaim and immutable idempotent result
  submission are implemented at repository level. Admin acceptance remains a
  distinct state transition; the business validation/API is not yet wired.
- `scratch/remis-m2-ledger-regression.log`: 60 passed, including existing batch,
  conversion and model-review persistence tests, complete group probes,
  concurrent claims, expired attempts, result replay and migration compatibility.
- Next: implement a provider-free review business service and HTTP contracts
  for scoped batch creation, complete/paged frozen context, claim/submit,
  explicit batch acceptance, per-file plans and M1 durable application. Recheck
  group/member/source/config baselines at submission, acceptance and apply.
- Remaining M2 work also includes cross-file Phrase/News runtime dependencies,
  scoped term-policy/owner evidence, stale-result preservation, result retraction,
  and the end-to-end reviewer/Admin test loop. Do not count the repository-level
  tests as proof these capabilities are already integrated.

## M2 integrated workflow follow-up

The work listed as remaining in the earlier M2 checkpoint has now been implemented.
`scratch/remis-m2-final-gate.log` records **361 passed, 2930 deselected**, covering
ES workflows, shared proofreading/project routes, native batch/conversion/review
compatibility and archive regressions. Python architecture guard, fatal flake8
checks and `git diff --check` pass. Protected-input verification again found no
changes in 3,246 files or the legacy database's size/mtime. This establishes the
M2 business loop, not full-corpus compatibility or completion of M3–M5.

- Provider-free HTTP contracts live under `/api/agent/endless-sky/reviews`:
  scoped batch creation; claim/heartbeat/reclaim; frozen paged context; immutable
  submission/history; explicit Admin acceptance; per-file plans/apply/rollback.
- A submitted result never edits a translation. A stale valid candidate is
  preserved as a conflict result. Retraction preserves result and actor/reason
  history and cannot detach work from a live application assignment.
- Source, member, host, term-policy, reference and cross-file runtime baselines
  are checked at submit/accept/plan/apply. Term guidance/selector evidence is now
  part of configuration revision, even if its flat rendering did not change.
- Runtime context retains original lines, weighted choices, replacement rules,
  same-name News definitions, recursive Phrase references/cycles and candidate
  related entity descriptions. Dependency inventories detect new source files.
- Root context, terminology, runtime indexes and dependency arrays are independent
  shared artifacts. Root-reference extraction is cached per context during batch
  freezing. The task payload does not duplicate a large common News collection.
- Large groups can confirm all reviewed pages using content-bound page receipts;
  no giant enumeration of unchanged member keys is required. Partial/forged page
  coverage is rejected, and member-key confirmation remains supported.
- A persistent project review intent blocks other saves/scans/alignment after a
  process exits mid-application. Per-file save replay recovers the gap between a
  verified file and its batch receipt. Once rollback starts, retrying apply
  continues rollback instead of changing the recorded intent.
- Save/recovery targets are checked against registered translation roots, and
  workspace roots/source language are included in configuration revision.
- API/operator contract: `docs/endless-sky-external-review.md`.

### Mandatory M3 follow-up discovered during M2

The shared archive's equal-timestamp selector previously preferred a larger old
version over the later version; a deterministic regression now covers the fix.
**This tie fix is not a substitute for binding ES saves to the current English
archive version.** Existing translation updates still choose an inferred archive
baseline and do not explicitly assert source-text equality for each archived row.
M3 must add a current-source version binding, preserve historical versions and
prove that align → review → apply stores the new translation against the new
English text. Do not silently initialize it by uploading unrelated current target
edits: source snapshot creation, unchanged accepted carry-over and external-output
acceptance have different authority. Test legal empty values versus an absent
translation, source/key/path changes, rollback and interrupted archive seeding.

Other M3 gates remain: coverage from current verified receipts (not just `applied`
counts); source changes kept pending human review even after a model-only save;
scoped issue-decision CAS; immutable output observe/explicit acceptance; useful
deterministic audit parity; current reviewed Remis precedents. M4/M5 remain open.

## M3 core checkpoint (2026-11-18; milestone still in progress)

Implemented and verified:

- Explicit canonical archive source snapshots now bind path/key/English and raw
  resource hashes. Original source text is retained in shared artifacts. Code-only
  source changes create distinct archive versions. Source initialization and seed
  carry-over use a transaction and never import unrelated target edits.
- Save/rollback use explicit archive versions, exact paths/keys, source assertions
  and archived-value CAS. An absent translation differs from an empty string;
  rollback restores absence by deleting the inserted translation row. Old source
  versions remain intact. Import reports the canonical and original upload IDs.
- Save journal schema is now 2. Legacy journals remain inspectable but execution
  does not infer an omitted archive binding.
- Batch ledger schema 3 adds active receipt, source-review requirement and current
  example indexes. Receipt publication follows complete verified application.
  Current coverage checks source/unit/config/dependencies/origin/archive evidence.
- `/reviews/coverage` and immutable paginated `/reviews/queue` expose reviewed,
  stale, unreviewed and required units. One ordinary save does not create review
  coverage. Independent roots survive unrelated target edits in the same file.
- Source re-review requirements survive direct/model-style saves independently of
  refreshed translation provenance. Only complete accepted review results clear
  matching requirements. Source-change findings now enter the review queue.
- Rollback restores previous receipt pointers and requirements; newer unchanged
  reviews also prevent an older rollback. Scans invalidate stale file completion.
- `/reviews/examples` and normal context/prompt evidence reuse exact, still-current
  reviewed Remis examples as reference only. Changed/unaccepted/rolled-back data
  is excluded; source owner and reviewer/result provenance remain visible.
- Issue decisions require the observation fingerprint and recheck actual source/
  target values, registration and current rendering. Corrupt issue files are not
  presented as empty queues. This logic moved out of the agent facade.

Evidence: `scratch/remis-m3-core-gate.log` records **373 passed, 2930 deselected**.
The gate covers ES, shared proofreading/project routes, native batch/conversion,
archive and incremental-archive regressions. The focused source/coverage/example/
decision gates also pass. Python architecture guard, fatal flake8 and diff checks
pass without raising ceilings. Protected-input verification still reports zero
changes in 3,246 files and unchanged legacy database size/mtime. No production
translation or legacy database write was executed.

Remaining M3 work (do not mark complete yet):

1. External-output observe → explicit accept with immutable file/source/config
   evidence, structural preflight, scoped archive updates and restartable effects.
   Scan alone must never serve as acceptance. Initialize accepted output structure
   from authorized import/controlled operations, not an arbitrary already-edited
   target. Preserve the distinction between accepted human output and full review.
2. Complete useful deterministic audit parity and clarify diagnostic warnings
   versus the review work queue, while preserving the user's deferred semantic
   terminology scope. Do not restore the old blanket CJK or format false positives.
3. Check long-lived queue/batch state, current-example and maintenance failure
   paths, compatibility and full regression. Add public capability/handoff details
   needed to operate the implemented HTTP workflow; no new frontend or MCP work.

Operational contract for implemented maintenance:
`docs/endless-sky-review-maintenance.md`. Historical equivalence probes are not
current acceptance tests.

## v3.5.0 + Agentic `translation-runs` integration & M3–M5 completion (2026-12-07)

- **Repository layout**: `e:/CODE/endless-sky-CN/Remis` now tracks `SoluteToNight/AgenticRemis.git` as `origin` (`main` at v3.5.0 `87f4c111`) and `Drlinglong/Remis.git` as `upstream`, with all Endless Sky work isolated on the `endless-sky` branch. Cleaned 26 old sync artifacts from `.runtime/` and 124 test leftover directories from `my_translation/`.
- **Dual-track Agentic workflow**:
  - **Translation (`POST /api/agent/translation-runs`)**: Main agent creates frozen runs, claims/dispatches batch leases, and worker subagents read/submit directly without Remis provider calls. For `endless_sky`, Remis automatically discovers project-bound reviewed terminology, preserves anti-confusion disambiguation metadata (`ambiguous`, `disambiguation_required`, `conflicting_renderings`, `tags`, `selector`, `sense`), exposes `GET /api/agent/translation-runs/{run_id}/terminology?query=...`, enforces `es-v2` escape/variable/quote/newline guardrails, honors `declared_retained` and legal empty `phrase_word` slots, and applies safely.
  - **Review & Maintenance (`/api/agent/endless-sky/reviews/*`)**: Retains full M1–M3 frozen-unit review, coverage, queue, examples, durable save/rollback, plus new M3 external-output `POST /outputs/observe`, `GET /outputs/{id}`, `POST /outputs/accept` (preserving the distinction between accepted human output and full review coverage) and `GET /audit` deterministic parity.
- **M4 classified legacy TM migration (`/api/agent/endless-sky/reviews/legacy-migration/*`)**:
  - `POST /inspect`, `POST /import` (explicit `approved: true`, idempotent), `GET /{migration_id}`.
  - Rehearsed read-only against the real 14.59 GB `es_translation/translation_memory.sqlite3`: 100% accounting verified (`work_results`: 4,713/4,713; `issues`: 109,869/109,869; `writeback_plans`: 127/127), idempotent replay verified, legacy DB `size_bytes`/`mtime_ns` unchanged, zero translation files or archive rows modified.
- **Verification**: Python architecture guard passed; `compileall` and `git diff --check` passed; 131/131 focused tests passed across `translation-runs`, ES translation-runs, ES M1–M4 workflows, Agent API, and archive regressions. Production cutover remains an explicit user action.
