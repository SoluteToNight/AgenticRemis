# AgenticRemis source separation

This branch tracks official Remis `main` at `87f4c111`, including v3.5.0
and its subsequent dependency fixes. The original separation used `83a06751`,
before the experimental Endless Sky integration. The original working directory
and its unfinished changes are preserved separately. The destination
repository's existing `main` branch is not replaced or downgraded.

## Included Remis capabilities

- Localhost Agent API: preflight, capabilities, project inspection/import,
  translation plans, persisted jobs, validation, repair, and approved export.
- Incremental localization, proofreading, glossary and terminology APIs,
  Chinese conversion, workshop assets, and Surviving Mars preparation.
- The shipped MCP adapter under `scripts/mcp_adapter` and operator Skills
  under `.agents/skills`, including their approval and provider-secret rules.
- The existing Remis frontend, website, supported game adapters and WHU provider.
- Independent manifest/discovery caching, Windows atomic-write retry, and
  structured proofreading errors retained from the integration work.
- Structured-game archive routing and deterministic archive selection when
  versions share the same timestamp, with their regression tests.

## Excluded integration and local state

- Endless Sky adapters, lexer, rules, prompts, profile, Agent routes/schemas,
  import, alignment, terminology, translation, scanning and version services.
- Uncommitted Endless Sky review/coverage ledgers, durable saves, project
  context, examples, evidence, review routes, tests and migration notes.
- The legacy translation-memory reference store and its Agent routes: these
  were introduced for the Endless Sky migration and are not required by
  Remis's ordinary translation archive or glossary workflows.
- Endless Sky hooks in shared discovery, packaging, proofreading, persistence,
  project configuration and frontend revision tracking.
- Local source mods, translations, databases, credentials, virtual environments,
  semantic caches, and machine-specific Codex/Serena server configuration.

The tracked default runtime configuration is reset to empty provider settings
and an empty credential map. Configure providers through Remis Settings.

LSP symbol outlines and references were used to trace Agent routing, service
dependencies and frontend revision fields. Generic discovery-cache tests use
RimWorld resources so that they no longer import the removed adapter.

See the existing [Agent quickstart](en/developer/agent-api-quickstart.md) and
[operator Skill](../.agents/skills/remis-agent/SKILL.md) for setup and operation.

## Initial separation verification

- Backend Agent/MCP, proofreading, adapters, archives and provider routing:
  351 passed, 5 skipped; the final archive/routing regression run passed 30
  tests, including one new timestamp regression and 18 additional routing/archive tests.
- Python compilation and the production architecture guard passed.
- Frontend proofreading-session, editor, workflow and encoding tests:
  4 files, 17 tests passed. ESLint passed with 13 pre-existing warnings;
  the production Vite build passed. The verification host used Node 26.13.1;
  the repository declares Node 22.22.x as its supported toolchain.
- Online health, preflight, capabilities and OpenAPI checks succeeded against
  the isolated snapshot on `127.0.0.1:1453`: 77 Agent paths, nine supported
  games, no Endless Sky or legacy-TM Agent paths, localhost-only transport.
  No paid translation, repair, export or deployment was performed.
- Preflight reported local version 3.4.0 and official release v3.5.0,
  published November 25, 2026. The subsequent upstream synchronization below
  updates this branch to that release and the following official fixes.
- LSP diagnostics were clean for the retained manifest and discovery cache
  modules. Existing Optional-type findings remain in unmodified workflow
  functions and the proofreading revision argument; the isolated language
  server also lacks the runtime FastAPI environment. Runtime tests use the
  verified existing Python 3.12 virtual environment.

## Frontend responsibility review

The three affected production hooks shrink relative to the input directory:
`proofreadingSession.js` 80 to 72 lines, `useEditorContent.js` 218 to 210,
and `useProofreadingState.js` 348 to 346. No state or effects are added.
Session restoration, editor/API coordination and save workflow remain in
their existing focused modules, separate from presentation. The focused
17-test run covers these boundaries and text encoding integrity.

## Official upstream synchronization (December 1, 2026)

Merged official `main` at `87f4c111b3cfa41a36f31c2f3258418aa0fa2e90`,
including the November 25 v3.5.0 release and subsequent dependency fixes.
The merge preserves both parent histories and the existing AgenticRemis
customizations. Both the structured-game archive test and the upstream
custom shell-language isolation test are retained in the resolved test file.

Verification against the merged source:

- Backend: 393 passed, five skipped across two focused runs, covering Agent
  API/MCP, batch, incremental localization, shell archives, bundled glossaries,
  structured adapters, proofreading, project management and provider routing.
- Python production architecture guard and compilation passed; no architecture
  baseline or ESLint file-size ceiling was increased.
- Node 22.22.0 with clean lockfile installations: desktop frontend eight test
  files / 40 tests passed, ESLint passed with 13 existing warnings, production
  build passed. Website nine files / 64 tests, lint and build all passed.
- Locale encoding checks passed as part of the desktop frontend test run.
- In-process FastAPI lifespan/preflight/capabilities/OpenAPI checks passed:
  version 3.5.0, 77 Agent paths, nine games, zero Endless Sky/legacy-TM paths,
  localhost-only transport. The official release check succeeded and reported
  `update_available: false` with latest release v3.5.0.
- Live HTTP verification remains limited by Windows socket permission error
  10013 when binding `127.0.0.1:1453`. The normal development launcher was
  attempted; its two isolated launcher trees were stopped after diagnosis.
  No online health success is claimed for this synchronization.

Upstream frontend responsibility changes were reviewed: `ModelArenaPage.jsx`
shrinks from 690 to 639 lines and `ProjectTrackingPage.jsx` from 609 to 596.
The extracted export hook has 67 lines and one state value; run-refresh has
42 lines and one effect plus one layout effect; request-scope has 17 lines
and uses refs/callbacks. Export and refresh workflow stay separate from page
presentation. The Model Arena, archive A/B and tracking regression tests are
included in the 40-test run. This merge introduces no additional frontend
behavior beyond upstream and retains the existing size ceilings. The Model
Arena function still has the upstream length warning (543 lines); further
extraction is outside this synchronization's scope.
