"""Endless Sky scan service: rules + sidecar persistence (M2 step 2).

Implements the file-level update semantics of remis_migration_review.md
§4.3 for the diagnostic rules of ``endless_sky_rules`` (M2 step 1):

- a scan takes a registered project (``project_id`` / ``source_path`` /
  ``translation_dirs``) and an optional file scope, parses each target file
  with the Endless Sky adapter, pairs its entries with the frozen source
  tree by entry key, and runs the deterministic rules of
  ``endless_sky_rules``.  No model or provider is imported or called
  anywhere in the chain (review §4.1: language quality is judged by the
  external agent, not by Remis).
- every finding is projected onto the §4.2 payload (``error_code``,
  ``severity``, ``key``, ``status``, ``source_hash``, ``target_hash``,
  ``issue_id``, plus ``blocking``, ``ruleset_version`` and a
  ``details_params`` projection whose ``repairQueue`` is false for every
  ES rule) and persisted in the project ``.remis_errors.json`` sidecar.
- identity follows §4.3: ``issue_id`` is derived from project, language,
  file, entry key, rule and — for glossary findings — the term; the line
  number is display-only and never part of the identity.  Keyless lexer
  findings (parse failures) have no entry binding, so their identity is
  the observed line content instead: the same broken text keeps its id
  when it moves to another line, and two different broken lines stay two
  observations.
- ``observation_fingerprint`` covers the source/target hashes plus the
  ``ruleset_version`` and exactly the dependency entries the emitting rule
  consulted for this observation: for ``es.term_deviation`` the glossary
  pairs whose term occurs in the entry's source text, for
  ``es.unregistered_english`` / ``es.retained_english`` the declared
  entries matching the source text.  ``policy_fingerprint`` is accepted
  for API stability but currently feeds no ES rule, so it is part of no
  fingerprint (attach it per rule when a rule starts consuming policy
  data).  A dependency change therefore reopens only the findings it
  actually affects.
- file-level update: recomputing one file reconciles its findings with
  the previous sidecar records via ``validation_issue_identity`` — the
  same observation keeps its recorded decision (status / assessment /
  attempts), a changed text or dependency reopens the issue, and an
  issue that no longer appears in a *successful* scan of its file exits
  the current set.  A failed file keeps its previous records untouched,
  and files outside the scan scope are never settled.
- the sidecar is replaced atomically (same-directory temporary file +
  ``os.replace`` via ``workflow_bridge.atomic_write``); when a scan
  produces byte-identical records the write is skipped entirely.

Scope of this batch: service + tests only.  No HTTP routes, no agent
decision endpoints, no glossary storage (review §4.4/§5, batch ③).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from scripts.core.game_adapters.contracts import Document, Entry
from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter, resolve_root
from scripts.core.game_adapters.endless_sky_lexer import parse_text as lex_text
from scripts.core.game_adapters.endless_sky_rules import (
    CLASSIFICATION_STRUCTURAL,
    RULESET_VERSION,
    check_binding_uniqueness,
    check_insufficient_context,
    check_parse_issues,
    validate_entry,
)
from scripts.core.game_adapters.workflow_bridge import MANIFEST, atomic_write
from scripts.core.services.endless_sky_align_service import load_source_state
from scripts.utils.validation_issue_identity import (
    reconcile_issues,
    sha256_text,
)
from scripts.utils.validation_logger import ValidationLogger

# Rule codes whose observation depends on caller-supplied rule data.  Policy
# currently feeds no rule (``QUEUE_POLICY`` in ``endless_sky_rules`` is a
# static projection, not an input), so there is no policy dep code yet; add
# one here when a rule starts consuming policy data.
_GLOSSARY_DEPENDENT_CODES = frozenset({"es.term_deviation"})
_DECLARED_DEPENDENT_CODES = frozenset({"es.unregistered_english", "es.retained_english"})


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _glossary_dep(source_text: str, glossary: Mapping[str, str],
                  term_metadata: Optional[Mapping[str, Mapping[str, Any]]] = None) -> str:
    """Digest of the glossary entries ``check_terminology`` consulted here.

    The dependency is the ``{term: rendering}`` subset whose term occurs
    anywhere in the source text — a deliberate superset of what the rule can
    now report (whole-word matching plus longest-match priority,
    ``endless_sky_rules.matched_glossary_terms``).  Keeping the superset means
    narrowing the rule never rewrites a frozen observation fingerprint, and a
    new unrelated glossary term still cannot reopen the finding.  Empty
    term/rendering pairs are skipped exactly like the rule does.  Deterministic
    (sorted); ``""`` when nothing matches, which keeps the dep key out of the
    fingerprint.
    """
    subset = {term: rendering
              for term, rendering in sorted(glossary.items())
              if term and rendering and term in source_text}
    if not subset:
        return ""
    if term_metadata:
        meta_subset = {
            term: term_metadata[term]
            for term in subset
            if term in term_metadata and term_metadata[term]
        }
        if meta_subset:
            return _digest({"terms": subset, "metadata": meta_subset})
    return _digest(subset)


def _declared_dep(source_text: str, declared_retained: Sequence[str]) -> str:
    """Digest of the declared-retained entries consulted for this source.

    ``check_english_status`` consults exactly one thing about the declared
    set: whether the source text is a member.  The dependency subset is
    therefore the declared entries equal to this observation's source —
    adding an unrelated declared entry must not reopen the finding.
    Deterministic (sorted); ``""`` when the source is not declared (then a
    declared-list change can only swap the rule code, which is a new
    observation, never a reopen).
    """
    subset = sorted({item for item in declared_retained if item == source_text})
    return _digest(subset) if subset else ""


def _field(container: Any, key: str, default: Any = None) -> Any:
    """Read a field from a mapping (registered project) or an attribute object."""
    if isinstance(container, Mapping):
        return container.get(key, default)
    return getattr(container, key, default)


@dataclass
class FileScanOutcome:
    """Per-file result of one scan (review §5: completed scope, counts, failures)."""

    file_name: str
    file_id: str = ""
    file_path: str = ""
    status: str = "ok"  # "ok" | "failed"
    reason: str = ""
    active_issues: int = 0  # records persisted for this file after the scan
    new_issues: int = 0
    reopened_issues: int = 0
    resolved_issues: int = 0
    preserved_decisions: int = 0  # same-observation records that kept their status
    unpaired_target_entries: int = 0
    error_code_counts: Dict[str, int] = field(default_factory=dict)


@dataclass
class ScanReport:
    """Result of one scan run over a registered project."""

    project_id: str
    target_lang: str
    ruleset_version: str
    target_root: str
    sidecar_path: str
    sidecar_updated: bool
    outcomes: List[FileScanOutcome] = field(default_factory=list)

    @property
    def scanned_files(self) -> List[FileScanOutcome]:
        return [outcome for outcome in self.outcomes if outcome.status == "ok"]

    @property
    def failed_files(self) -> List[FileScanOutcome]:
        return [outcome for outcome in self.outcomes if outcome.status != "ok"]

    @property
    def total_active_issues(self) -> int:
        return sum(outcome.active_issues for outcome in self.outcomes)

    def counts(self) -> Dict[str, int]:
        aggregated: Dict[str, int] = {}
        for outcome in self.outcomes:
            for code, count in outcome.error_code_counts.items():
                aggregated[code] = aggregated.get(code, 0) + count
        return dict(sorted(aggregated.items()))


def _es_issue_id(*, project_id: str, target_lang: str, file_name: str, key: str,
                 error_code: str, term: str = "", target_hash: str = "") -> str:
    """Stable §4.3 identity: project + language + file + entry key + rule (+ term).

    The line number is deliberately excluded (display-only).  Keyless
    observations fold the observed target content into the identity so a line
    that moves keeps its id while different broken lines stay distinct.
    """
    payload = {
        "project_id": str(project_id or ""),
        "target_lang": str(target_lang or ""),
        "file_name": str(file_name or "").replace("\\", "/").casefold(),
        "key": str(key or ""),
        "error_code": str(error_code or ""),
        "term": str(term or ""),
    }
    if not payload["key"]:
        payload["target_hash"] = str(target_hash or "")
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _observation_fingerprint(*, source_hash: str, target_hash: str, error_code: str,
                             classification: str, deps: Mapping[str, str]) -> str:
    """§4.3 fingerprint: observation hashes + ruleset version + rule deps."""
    payload = {
        "source_hash": source_hash,
        "target_hash": target_hash,
        "error_code": error_code,
        "classification": classification,
        "ruleset_version": RULESET_VERSION,
        "deps": dict(sorted(deps.items())),
    }
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


class EndlessSkyScanService:
    """Deterministic ES diagnostic scan with sidecar persistence.

    Zero model / zero provider: the constructor takes nothing but an optional
    adapter; every input (project record, registered files, glossary,
    declared-English set, policy fingerprint) is plain data supplied by the
    caller.  The policy fingerprint is currently inert: no ES rule consumes
    policy data, so it is not part of any observation fingerprint.
    """

    def __init__(self, adapter: Optional[EndlessSkyAdapter] = None):
        self.adapter = adapter or EndlessSkyAdapter()

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------
    def scan(
        self,
        project: Any,
        *,
        file_scope: Optional[Sequence[Any]] = None,
        project_files: Optional[Iterable[Mapping[str, Any]]] = None,
        target_lang: str = "zh-CN",
        glossary: Optional[Mapping[str, str]] = None,
        declared_retained: Iterable[str] = (),
        policy_fingerprint: str = "", on_source=None,
        term_metadata: Optional[Mapping[str, Mapping[str, Any]]] = None,
    ) -> ScanReport:
        """Scan ``project`` (registered project record) over ``file_scope``.

        ``file_scope=None`` scans every Endless Sky ``.txt`` resource the
        adapter discovers under the project's first translation directory.
        Scope items may be file names (tree-relative), absolute paths, or
        ``{"file_name" | "file_path" | "file_id"}`` dicts.  Unresolvable
        scope items are reported as failed files, never skipped silently.

        ``policy_fingerprint`` is accepted for API stability, but no ES
        rule consumes policy data yet, so it never enters an observation
        fingerprint (hook it per rule when one does).
        """
        project_id = str(_field(project, "project_id", "") or "")
        if not project_id:
            raise ValueError("project record has no project_id")
        source_root = Path(str(_field(project, "source_path", "") or ""))
        if not source_root.is_dir():
            raise ValueError(f"project source path is missing or not a directory: {source_root}")
        translation_dirs = list(_field(project, "translation_dirs", ()) or ())
        if not translation_dirs:
            raise ValueError("project has no translation_dirs registered")
        target_root = Path(str(translation_dirs[0]))
        if not target_root.is_dir():
            raise ValueError(f"translation directory is missing or not a directory: {target_root}")

        glossary_map = {str(term): str(rendering)
                        for term, rendering in dict(glossary or {}).items()}
        declared_list = sorted({str(item) for item in (declared_retained or ())})

        manifest = self._load_manifest(target_root)
        # Persisted source provenance (written by the M5 alignment, refreshed
        # by agent saves): feeds ``es.source_changed`` via ``expected_source``.
        # Absent file → empty map, so scans of never-aligned projects are
        # unchanged.
        source_state = load_source_state(source_root)
        targets = self._enumerate_targets(target_root)
        scoped, outcomes = self._apply_scope(targets, file_scope, project_files, target_root)

        sidecar_path = source_root / ValidationLogger.FILENAME
        previous_records = self._load_sidecar(sidecar_path)
        scanned_names = {item.file_name.replace("\\", "/").casefold()
                         for item in scoped}
        preserved = [
            record for record in previous_records
            if not isinstance(record, dict)
            or str(record.get("file_name") or "").replace("\\", "/").casefold() not in scanned_names
        ]

        records_by_file: Dict[str, List[Dict[str, Any]]] = {}
        previous_by_file: Dict[str, List[Dict[str, Any]]] = {}
        for record in previous_records:
            if not isinstance(record, dict):
                continue
            name = str(record.get("file_name") or "").replace("\\", "/").casefold()
            previous_by_file.setdefault(name, []).append(record)

        for item in scoped:
            outcome, records = self._scan_one_file(
                project_id=project_id,
                target_lang=target_lang,
                file_name=item.file_name,
                target_path=item.path,
                file_id=item.file_id,
                source_root=source_root,
                manifest=manifest,
                glossary=glossary_map,
                declared_retained=declared_list,
                expected_sources=source_state.get("files", {}).get(item.file_name, {}),
                previous_records=previous_by_file.get(
                    item.file_name.replace("\\", "/").casefold(), []),
                on_source=on_source,
                term_metadata=term_metadata,
            )
            outcomes.append(outcome)
            records_by_file[item.file_name.replace("\\", "/").casefold()] = records

        merged = list(preserved)
        for records in records_by_file.values():
            merged.extend(records)
        merged.sort(key=self._record_sort_key)

        sidecar_updated = self._save_sidecar(sidecar_path, merged, previous_records)
        return ScanReport(
            project_id=project_id,
            target_lang=target_lang,
            ruleset_version=RULESET_VERSION,
            target_root=str(target_root),
            sidecar_path=str(sidecar_path),
            sidecar_updated=sidecar_updated,
            outcomes=outcomes,
        )

    # ------------------------------------------------------------------
    # Project/target resolution
    # ------------------------------------------------------------------
    @staticmethod
    def _load_manifest(target_root: Path) -> Dict[str, Any]:
        path = target_root / MANIFEST
        if not path.is_file():
            return {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise ValueError(f"unreadable localization manifest {path}: {exc}") from exc
        return payload if isinstance(payload, dict) else {}

    def _enumerate_targets(self, target_root: Path) -> List[Tuple[str, Path]]:
        """Adapter-discovered ES ``.txt`` resources under the target tree.

        Discovery is the authority for ES-ness (review §3.2: arbitrary ``.txt``
        content is never claimed).  A file that became *unreadable* (bad bytes
        or denied access) cannot pass discovery and would silently drop out of
        scope, so ES-shaped-but-unreadable files (lenient first-root check) are
        added as targets and surface as failed files with their real read
        error, keeping the "scan failure must not clear old findings" contract
        observable.
        """
        discovery = self.adapter.discover(target_root, {})
        discovered: Dict[str, Path] = {}
        for resource in discovery.resources:
            try:
                relative = resource.path.relative_to(target_root).as_posix()
            except ValueError:
                continue
            discovered[relative] = resource.path
        targets = sorted(discovered.items())

        try:
            candidates = sorted(target_root.rglob("*.txt"))
        except OSError:
            candidates = []
        for path in candidates:
            try:
                relative = path.relative_to(target_root).as_posix()
            except ValueError:
                continue
            if relative in discovered or any(
                    part.startswith(".") for part in path.relative_to(target_root).parts):
                continue
            if self._unreadable_endless_sky_candidate(path):
                targets.append((relative, path))
        targets.sort()
        return targets

    @staticmethod
    def _unreadable_endless_sky_candidate(path: Path) -> bool:
        """True when the file should enter the scan and fail there.

        Mirrors ``EndlessSkyAdapter._is_endless_sky_file`` but decodes
        leniently: only files whose first content line starts a registered ES
        root (or files that cannot be read at all) are returned as targets.
        """
        try:
            raw = path.read_bytes()
        except OSError:
            return True
        text = raw.decode("utf-8", errors="replace")
        for line in text.splitlines():
            line = line.lstrip("\ufeff\t ").rstrip("\r\n")
            if not line or line.startswith("#"):
                continue
            nodes, _ = lex_text(line)
            if not nodes or not nodes[0].tokens:
                return False
            return resolve_root(nodes[0]) is not None
        return False

    @staticmethod
    def _resolve_source_path(source_root: Path, manifest: Mapping[str, Any],
                             file_name: str) -> Optional[Path]:
        """Locate the frozen source file for a translation file.

        The localization manifest (review §3.3) is authoritative when present;
        the conventional ``data/`` mirror layout is the fallback.
        """
        candidates: List[Path] = []
        record = (manifest.get("files") or {}).get(file_name)
        if isinstance(record, Mapping) and record.get("source_path"):
            candidates.append(source_root / str(record["source_path"]))
        candidates.append(source_root / "data" / file_name)
        candidates.append(source_root / file_name)
        seen: set[str] = set()
        for candidate in candidates:
            key = str(candidate)
            if key in seen:
                continue
            seen.add(key)
            if candidate.is_file():
                return candidate
        return None

    def _apply_scope(
        self,
        targets: Sequence[Tuple[str, Path]],
        file_scope: Optional[Sequence[Any]],
        project_files: Optional[Iterable[Mapping[str, Any]]],
        target_root: Path,
    ) -> Tuple[List["ScopedFile"], List[FileScanOutcome]]:
        index: Dict[str, Tuple[str, Path]] = {}
        for relative, path in targets:
            index[relative.casefold()] = (relative, path)
            index[str(path).casefold()] = (relative, path)

        file_id_by_path: Dict[str, str] = {}
        file_id_by_id: Dict[str, Tuple[str, Path]] = {}
        for registered in project_files or []:
            file_id = str(_field(registered, "file_id", "") or "")
            file_path = str(_field(registered, "file_path", "") or "")
            if not file_id:
                continue
            if file_path:
                normalized = str(Path(file_path)).casefold()
                file_id_by_path[normalized] = file_id
                matched = index.get(normalized)
                if matched:
                    file_id_by_id[file_id] = matched

        scoped: List[ScopedFile] = []
        outcomes: List[FileScanOutcome] = []

        def attach(file_id: str, relative: str, path: Path) -> None:
            scoped.append(ScopedFile(relative, path,
                                     file_id or file_id_by_path.get(str(path).casefold(), "")))

        if file_scope is None:
            for relative, path in targets:
                attach("", relative, path)
            return scoped, outcomes

        for item in file_scope:
            matched: Optional[Tuple[str, Path]] = None
            file_id = ""
            if isinstance(item, Mapping):
                file_id = str(_field(item, "file_id", "") or "")
                if file_id and file_id in file_id_by_id:
                    matched = file_id_by_id[file_id]
                for key in ("file_path", "file_name"):
                    if matched is None:
                        matched = index.get(str(_field(item, key, "") or "").casefold())
            else:
                matched = index.get(str(item).casefold())
            if matched is None:
                outcomes.append(FileScanOutcome(
                    file_name=str(_field(item, "file_name", str(item)))
                    if isinstance(item, Mapping) else str(item),
                    file_id=file_id,
                    status="failed",
                    reason="file not found under the target tree",
                ))
                continue
            attach(file_id, matched[0], matched[1])
        return scoped, outcomes

    # ------------------------------------------------------------------
    # Sidecar I/O
    # ------------------------------------------------------------------
    @staticmethod
    def _load_sidecar(sidecar_path: Path) -> List[Dict[str, Any]]:
        if not sidecar_path.exists():
            return []
        try:
            payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            # Never destroy decisions by silently rebuilding an unreadable
            # sidecar: abort the scan and let the caller investigate.
            raise ValueError(f"existing validation sidecar is unreadable: {sidecar_path}: {exc}") from exc
        if isinstance(payload, list):
            return [record for record in payload if isinstance(record, dict)]
        if isinstance(payload, dict):
            issues = payload.get("issues", [])
            return [record for record in issues if isinstance(record, dict)]
        return []

    @staticmethod
    def _save_sidecar(sidecar_path: Path, records: List[Dict[str, Any]],
                      previous_records: List[Dict[str, Any]]) -> bool:
        """Same-directory temporary file + atomic replace (review §4.3).

        Byte-identical results skip the write so repeated scans do not touch
        the file; an empty result never creates a sidecar that does not exist.
        """
        if _canonical(records) == _canonical(previous_records):
            return False
        if not records and not sidecar_path.exists():
            return False
        atomic_write(sidecar_path, json.dumps(records, ensure_ascii=False, indent=2))
        return True

    @staticmethod
    def _record_sort_key(record: Mapping[str, Any]) -> Tuple[str, int, str, str, str]:
        return (
            str(record.get("file_name") or "").replace("\\", "/").casefold(),
            int(record.get("line_number") or 0),
            str(record.get("key") or ""),
            str(record.get("error_code") or ""),
            str(record.get("issue_id") or ""),
        )

    # ------------------------------------------------------------------
    # Per-file scan
    # ------------------------------------------------------------------
    def _scan_one_file(
        self,
        *,
        project_id: str,
        target_lang: str,
        file_name: str,
        target_path: Path,
        file_id: str,
        source_root: Path,
        manifest: Mapping[str, Any],
        glossary: Mapping[str, str],
        declared_retained: Sequence[str],
        expected_sources: Mapping[str, str] | None = None,
        previous_records: List[Dict[str, Any]],
        on_source=None,
        term_metadata: Optional[Mapping[str, Mapping[str, Any]]] = None,
    ) -> Tuple[FileScanOutcome, List[Dict[str, Any]]]:
        base = FileScanOutcome(file_name=file_name, file_id=file_id,
                               file_path=str(target_path))
        try:
            target_text = target_path.read_text(encoding="utf-8")
            target_doc = self.adapter.parse_text(
                target_text, Path(file_name), {"relative_path": file_name})
            source_path = self._resolve_source_path(source_root, manifest, file_name)
            if source_path is None:
                raise FileNotFoundError(
                    f"no source file bound to translation file {file_name}")
            source_text = source_path.read_text(encoding="utf-8")
            source_doc = self.adapter.parse_text(
                source_text, Path(file_name), {"relative_path": file_name})
        except (OSError, UnicodeError, ValueError) as exc:
            # Scan failure: keep the previous records for this file untouched.
            base.status = "failed"
            base.reason = f"{type(exc).__name__}: {exc}"
            base.active_issues = len(previous_records)
            return base, list(previous_records)

        required = on_source(file_name, source_doc, expected_sources or {}) if on_source else {}
        findings = self._file_findings(source_doc, target_doc, target_text,
                                       glossary, declared_retained,
                                       expected_sources=expected_sources or {}, required_reviews=required,
                                       term_metadata=term_metadata)
        source_by_key = {entry.key: entry for entry in source_doc.entries}
        target_by_key = {entry.key: entry for entry in target_doc.entries}
        payloads = self._dedupe_by_issue_id([
            self._finding_payload(finding,
                                  project_id=project_id,
                                  target_lang=target_lang,
                                  file_id=file_id,
                                  file_name=file_name,
                                  file_path=target_path,
                                  source_by_key=source_by_key,
                                  target_by_key=target_by_key,
                                  target_text=target_text,
                                  glossary=glossary,
                                  declared_retained=declared_retained,
                                  term_metadata=term_metadata)
            for finding in findings
        ])

        previous_by_id = {
            str(record.get("issue_id")): record
            for record in previous_records if record.get("issue_id")
        }
        current_ids = {payload["issue_id"] for payload in payloads}
        base.new_issues = sum(1 for payload in payloads if payload["issue_id"] not in previous_by_id)
        base.reopened_issues = sum(
            1 for payload in payloads
            if payload["issue_id"] in previous_by_id
            and str(previous_by_id[payload["issue_id"]].get("observation_fingerprint") or "")
            != payload["observation_fingerprint"]
        )
        base.preserved_decisions = sum(
            1 for payload in payloads
            if payload["issue_id"] in previous_by_id
            and str(previous_by_id[payload["issue_id"]].get("observation_fingerprint") or "")
            == payload["observation_fingerprint"]
        )
        base.resolved_issues = sum(1 for key in previous_by_id if key not in current_ids)
        base.unpaired_target_entries = sum(
            1 for key in target_by_key if key not in source_by_key
        )
        counts: Dict[str, int] = {}
        for payload in payloads:
            counts[payload["error_code"]] = counts.get(payload["error_code"], 0) + 1
        base.error_code_counts = dict(sorted(counts.items()))

        reconciled = reconcile_issues(payloads, previous_records)
        base.active_issues = len(reconciled)
        return base, reconciled

    def _file_findings(self, source_doc: Document, target_doc: Document,
                       target_text: str, glossary: Mapping[str, str],
                       declared_retained: Sequence[str],
                       expected_sources: Mapping[str, str] | None = None, required_reviews=None,
                       term_metadata: Optional[Mapping[str, Mapping[str, Any]]] = None) -> List[Any]:
        """Run the batch-① rules over one source/target pair of documents.

        ``expected_sources`` maps entry keys to the source text the current
        translation was last bound against (persisted by the M5 alignment);
        a mismatch emits the informational ``es.source_changed`` finding via
        ``endless_sky_rules.check_source_changed``.  ``None``/absent keys skip
        the check quietly.
        """
        findings: List[Any] = []
        _, lexer_issues = lex_text(target_text)
        findings.extend(check_parse_issues(lexer_issues))
        findings.extend(check_binding_uniqueness(target_doc.entries))
        target_by_key = {entry.key: entry for entry in target_doc.entries}
        expected_map = expected_sources or {}
        for entry in source_doc.entries:
            target_entry = target_by_key.get(entry.key)
            target_value = target_entry.value if target_entry is not None else ""
            findings.extend(validate_entry(entry, target_value,
                                           glossary=glossary,
                                           declared_retained=declared_retained,
                                           expected_source=expected_map.get(entry.key),
                                           term_metadata=term_metadata))
            findings.extend(check_insufficient_context(entry))
            if ((required_reviews or {}).get(entry.key) == sha256_text(entry.value)
                    and expected_map.get(entry.key, entry.value) == entry.value):
                from scripts.core.game_adapters.endless_sky_rules import _finding, CLASSIFICATION_INFORMATIONAL
                findings.append(_finding(CLASSIFICATION_INFORMATIONAL, "es.review_required",
                                         "This source revision still requires a complete human review result.",
                                         key=entry.key, line_number=entry.line_number,
                                         params={"reviewQueue": True, "reason": "source_changed"}))
        return findings

    def _finding_payload(
        self,
        finding: Any,
        *,
        project_id: str,
        target_lang: str,
        file_id: str,
        file_name: str,
        file_path: Path,
        source_by_key: Mapping[str, Entry],
        target_by_key: Mapping[str, Entry],
        target_text: str,
        glossary: Mapping[str, str],
        declared_retained: Sequence[str],
        term_metadata: Optional[Mapping[str, Mapping[str, Any]]] = None,
    ) -> Dict[str, Any]:
        params = dict(finding.details_params or {})
        classification = str(params.get("classification") or CLASSIFICATION_STRUCTURAL)
        error_code = str(finding.error_code or finding.code or "")
        key = str(finding.key or "")

        if key:
            source_str = source_by_key[key].value if key in source_by_key else ""
            target_str = target_by_key[key].value if key in target_by_key else ""
        else:
            # Lexer-level observation: the target line itself is the observed
            # text; the source has no bound entry to quote.
            source_str = ""
            target_str = self._raw_line(target_text, finding.line_number)

        source_hash = sha256_text(source_str)
        target_hash = sha256_text(target_str)
        deps: Dict[str, str] = {}
        # No "policy" dep yet: no ES rule consumes policy data (the review
        # §4.1 queue projection is static), so a policy change must never
        # reopen any observation.  Attach it here, per consuming rule, when
        # one exists.
        if error_code in _GLOSSARY_DEPENDENT_CODES:
            glossary_dep = _glossary_dep(source_str, glossary, term_metadata=term_metadata)
            if glossary_dep:
                deps["glossary"] = glossary_dep
        if error_code in _DECLARED_DEPENDENT_CODES:
            declared_dep = _declared_dep(source_str, declared_retained)
            if declared_dep:
                deps["declared_retained"] = declared_dep

        term = str(params.get("term") or "") if error_code in _GLOSSARY_DEPENDENT_CODES else ""
        # Display-only (review §4.3): prefer the line in the translation file
        # the agent will edit; fall back to the rule's own line reference.
        line_number = int(finding.line_number or 0)
        if key and key in target_by_key:
            line_number = int(target_by_key[key].line_number or line_number)
        return {
            "project_id": project_id,
            "target_lang": target_lang,
            "file_id": file_id,
            "file_name": file_name,
            "file_path": str(file_path),
            "key": key,
            "line_number": line_number,
            "error_code": error_code,
            "severity": str(finding.severity or getattr(finding.level, "value", "warning")),
            "blocking": bool(finding.blocking),
            "source_str": source_str,
            "target_str": target_str,
            "source_hash": source_hash,
            "target_hash": target_hash,
            "ruleset_version": RULESET_VERSION,
            "status": "detected",
            "message": str(finding.message or ""),
            "details": finding.details,
            "details_params": params,
            "issue_id": _es_issue_id(
                project_id=project_id, target_lang=target_lang, file_name=file_name,
                key=key, error_code=error_code, term=term, target_hash=target_hash),
            "observation_fingerprint": _observation_fingerprint(
                source_hash=source_hash, target_hash=target_hash,
                error_code=error_code, classification=classification, deps=deps),
        }

    @staticmethod
    def _raw_line(target_text: str, line_number: Optional[int]) -> str:
        if not line_number or line_number < 1:
            return ""
        lines = target_text.splitlines()
        if line_number > len(lines):
            return ""
        return lines[line_number - 1]

    @staticmethod
    def _dedupe_by_issue_id(payloads: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """One record per stable identity.

        Two findings can share an identity only when they are the same
        observation twice (identical broken lines at different offsets); the
        first occurrence wins and the line number shown is its display line.
        """
        seen: Dict[str, Dict[str, Any]] = {}
        for payload in payloads:
            seen.setdefault(payload["issue_id"], payload)
        return list(seen.values())


@dataclass(frozen=True)
class ScopedFile:
    """One file selected for scanning."""

    file_name: str
    path: Path
    file_id: str = ""


__all__ = [
    "EndlessSkyScanService",
    "FileScanOutcome",
    "ScanReport",
    "RULESET_VERSION",
]
