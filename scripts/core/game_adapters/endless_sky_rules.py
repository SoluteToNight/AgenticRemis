"""Endless Sky diagnostic rules (M2 step 1 of remis_migration_review.md).

The three rule classes and their handling contracts are fixed by review
§4.1 (remis_migration_review.md, the authoritative source for this module):

- structural errors (parse failure, non-unique binding, illegal multi-line
  token, placeholder missing or added, functional reference modified) are
  ``blocking`` and must prevent saving the affected entry;
- quality warnings (suspected missing translation, terminology deviation,
  unregistered English, punctuation/whitespace anomalies) enter the external
  agent review queue and never block unrelated changes on their own;
- informational items (declared retained English, source changed,
  insufficient context) are displayed; project policy may promote them later.

Scope of this batch: rules and their unit tests only. No persistence, no
scan service, no HTTP routes (later batches, review §4.3/§4.4 and §6 M2).

Design constraints carried over from the review:

- Original text and placeholders stay readable everywhere. No opaque masks
  are introduced (review §4.1 design ban); variable validation compares the
  raw variable-token multiset (``Counter(source) == Counter(target)``,
  order free) exactly like the M1 adapter (``endless_sky.variable_tokens``).
- Terminology and retained-English rules consume resolved project data.
  Unchanged English remains a quality warning when declarations are empty.
- Every finding is a :class:`ValidationResult` (existing consumers keep
  working) extended with the §4.2 business fields ``error_code``,
  ``severity``, ``blocking`` and ``ruleset_version``; ``details_params``
  always carries the ``classification`` / ``reviewQueue`` / ``repairQueue``
  projection required by §4.2 (``repairQueue`` is false for every ES rule so
  findings never enter the internal model repair path).
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from scripts.utils.validation_results import ValidationLevel, ValidationResult

from .contracts import Document, Entry
from .endless_sky import variable_tokens
from .endless_sky_lexer import LexerIssue, parse_text as lex_text

RULESET_VERSION = "es-v2"

# Rule classes, review §4.1. ``validation_failure`` matches the existing
# Remis classification vocabulary (validation_issue_identity._classification);
# quality findings are judged by the external agent, hence ``human_review``.
CLASSIFICATION_STRUCTURAL = "validation_failure"
CLASSIFICATION_QUALITY = "human_review"
CLASSIFICATION_INFORMATIONAL = "informational"

# review §4.2: repairQueue is false for every ES rule.
REPAIR_QUEUE = False

# Handling contract per rule class: blocking flag and queue projections.
QUEUE_POLICY: Dict[str, Dict[str, Any]] = {
    CLASSIFICATION_STRUCTURAL: {
        "severity": "error",
        "blocking": True,
        "reviewQueue": False,
        "repairQueue": REPAIR_QUEUE,
    },
    CLASSIFICATION_QUALITY: {
        "severity": "warning",
        "blocking": False,
        "reviewQueue": True,
        "repairQueue": REPAIR_QUEUE,
    },
    CLASSIFICATION_INFORMATIONAL: {
        "severity": "info",
        "blocking": False,
        "reviewQueue": False,
        "repairQueue": REPAIR_QUEUE,
    },
}

SEVERITY_LEVELS = {
    "error": ValidationLevel.ERROR,
    "warning": ValidationLevel.WARNING,
    "info": ValidationLevel.INFO,
}

STRUCTURAL_CODES = frozenset({
    "es.parse_failure",
    "es.binding_ambiguous",
    "es.binding_missing",
    "es.illegal_multiline_token",
    "es.quote_conflict",
    "es.placeholder_missing",
    "es.placeholder_added",
    "es.functional_reference_modified",
})
QUALITY_CODES = frozenset({
    "es.suspected_missing_translation",
    "es.term_deviation",
    "es.unregistered_english",
    "es.whitespace_anomaly",
    "es.mixed_indentation",
})
INFORMATIONAL_CODES = frozenset({
    "es.retained_english",
    "es.source_changed",
    "es.insufficient_context",
})


@dataclass
class EsValidationResult(ValidationResult):
    """A :class:`ValidationResult` plus the review §4.2 ES business fields.

    ``error_code`` mirrors ``code`` and ``severity`` mirrors ``level`` so a
    finding can be projected onto the §4.2 payload without re-interpreting
    the base fields.
    """

    error_code: str = ""
    severity: str = ""
    blocking: bool = False
    ruleset_version: str = RULESET_VERSION


def _finding(rule_class: str, code: str, message: str, *, key: Optional[str] = None,
             line_number: Optional[int] = None, details: Optional[str] = None,
             params: Optional[Dict[str, Any]] = None,
             text_sample: Optional[str] = None) -> EsValidationResult:
    policy = QUEUE_POLICY[rule_class]
    severity = policy["severity"]
    base_params: Dict[str, Any] = {
        "classification": rule_class,
        "reviewQueue": policy["reviewQueue"],
        "repairQueue": policy["repairQueue"],
        "blocking": policy["blocking"],
        "ruleset_version": RULESET_VERSION,
    }
    if params:
        base_params.update(params)
    return EsValidationResult(
        is_valid=rule_class == CLASSIFICATION_INFORMATIONAL,
        level=SEVERITY_LEVELS[severity],
        message=message,
        code=code,
        details=details,
        details_params=base_params,
        line_number=line_number,
        text_sample=text_sample,
        key=key,
        error_code=code,
        severity=severity,
        blocking=policy["blocking"],
    )


# ---------------------------------------------------------------------------
# Structural rules.
# ---------------------------------------------------------------------------
# ES functional references embedded inside translatable tokens: the ask names
# ``&[condition]`` and ``${phrase}``; the M1 variable pattern also knows
# ``&{...}``. Everything else the pattern matches (``<var>``, ``{var}``,
# ``%s``) is a display placeholder.
FUNCTIONAL_TOKEN_PREFIXES = ("${", "&{", "&[")


def _is_functional_token(token: str) -> bool:
    return token.startswith(FUNCTIONAL_TOKEN_PREFIXES)


def _expand(diff: Counter) -> List[str]:
    """Expand a Counter difference back into a readable token list."""
    return [token for token, count in sorted(diff.items()) for _ in range(count)]


def _variable_diff(source: str, target: str) -> tuple[Counter, Counter]:
    """Raw-text multiset comparison, order free, no opaque masking."""
    source_counts = Counter(variable_tokens(source))
    target_counts = Counter(variable_tokens(target))
    return source_counts - target_counts, target_counts - source_counts


def check_variables(source: str, target: str, *, key: Optional[str] = None,
                    line_number: Optional[int] = None) -> List[EsValidationResult]:
    """Placeholder missing/added and functional-reference modification.

    The comparison is the raw multiset required by review §4.1: reordering
    variables passes; any identity or count difference is a structural error.
    """
    missing, added = _variable_diff(source, target)
    findings: List[EsValidationResult] = []

    missing_references = _expand(Counter(
        {token: count for token, count in missing.items() if _is_functional_token(token)}))
    added_references = _expand(Counter(
        {token: count for token, count in added.items() if _is_functional_token(token)}))
    if missing_references or added_references:
        parts = []
        if missing_references:
            parts.append("missing " + ", ".join(missing_references))
        if added_references:
            parts.append("added " + ", ".join(added_references))
        findings.append(_finding(
            CLASSIFICATION_STRUCTURAL, "es.functional_reference_modified",
            "ES functional reference(s) were modified: " + "; ".join(parts),
            key=key, line_number=line_number,
            params={"missingReferences": missing_references,
                    "addedReferences": added_references},
            text_sample=source))

    missing_placeholders = _expand(Counter(
        {token: count for token, count in missing.items() if not _is_functional_token(token)}))
    added_placeholders = _expand(Counter(
        {token: count for token, count in added.items() if not _is_functional_token(token)}))
    if missing_placeholders:
        findings.append(_finding(
            CLASSIFICATION_STRUCTURAL, "es.placeholder_missing",
            "Translation is missing placeholder(s) present in the source: "
            + ", ".join(missing_placeholders),
            key=key, line_number=line_number,
            params={"missingTokens": missing_placeholders},
            text_sample=source))
    if added_placeholders:
        findings.append(_finding(
            CLASSIFICATION_STRUCTURAL, "es.placeholder_added",
            "Translation adds placeholder(s) absent from the source: "
            + ", ".join(added_placeholders),
            key=key, line_number=line_number,
            params={"addedTokens": added_placeholders},
            text_sample=source))
    return findings


def check_token_encoding(source: str, target: str, *, key: Optional[str] = None,
                         line_number: Optional[int] = None) -> List[EsValidationResult]:
    """The target must stay encodable as one ES data token (M1 render rules)."""
    findings: List[EsValidationResult] = []
    if "\n" in target or "\r" in target:
        findings.append(_finding(
            CLASSIFICATION_STRUCTURAL, "es.illegal_multiline_token",
            "An ES data token cannot contain a raw newline",
            key=key, line_number=line_number,
            params={"sourceText": source},
            text_sample=target))
    if '"' in target and "`" in target:
        findings.append(_finding(
            CLASSIFICATION_STRUCTURAL, "es.quote_conflict",
            "Translation contains both ES quote characters and cannot be one token",
            key=key, line_number=line_number,
            params={"sourceText": source},
            text_sample=target))
    return findings


def check_parse_issues(issues: Iterable[LexerIssue]) -> List[EsValidationResult]:
    """Map lexer issues onto rule classes.

    ``missing_closing_quote`` breaks token parsing → structural
    ``es.parse_failure``. ``mixed_indentation`` is a whitespace anomaly →
    quality warning. Unknown future issue codes are treated as parse
    failures (conservative: they may mean the file is not understood).
    """
    findings: List[EsValidationResult] = []
    for issue in issues:
        line = issue.line
        if issue.code == "mixed_indentation":
            findings.append(_finding(
                CLASSIFICATION_QUALITY, "es.mixed_indentation",
                "Line indentation mixes tabs and spaces",
                line_number=line, params={"lexerCode": issue.code}))
            continue
        findings.append(_finding(
            CLASSIFICATION_STRUCTURAL, "es.parse_failure",
            f"Line cannot be parsed as ES data: {issue.message}",
            line_number=line,
            params={"lexerCode": issue.code, "lexerMessage": issue.message}))
    return findings


def check_binding_uniqueness(entries: Iterable[Entry]) -> List[EsValidationResult]:
    """An entry key must bind to exactly one physical token.

    The M1 adapter dedupes by ``(node_path, value_index)`` so a single parsed
    document cannot produce duplicate keys; merged in-memory documents (the
    §4.4 candidate flow) can, and a non-unique binding would make a save
    ambiguous, hence structural.
    """
    counts: Counter[str] = Counter(entry.key for entry in entries)
    first_line: Dict[str, Optional[int]] = {}
    for entry in entries:
        first_line.setdefault(entry.key, entry.line_number)
    findings: List[EsValidationResult] = []
    for key in sorted(counts):
        count = counts[key]
        if count > 1:
            findings.append(_finding(
                CLASSIFICATION_STRUCTURAL, "es.binding_ambiguous",
                f"Entry key binds to {count} entries; the translation target is ambiguous",
                key=key, line_number=first_line.get(key),
                params={"occurrences": count}))
    return findings


def check_candidate_binding(entries: Iterable[Entry], key: str) -> Optional[EsValidationResult]:
    """Precheck one candidate key against the entry list (review §4.4 step 3).

    Returns the blocking finding when the key binds to zero or multiple
    entries, or ``None`` when exactly one entry carries the key.
    """
    matches = [entry for entry in entries if entry.key == key]
    if not matches:
        return _finding(
            CLASSIFICATION_STRUCTURAL, "es.binding_missing",
            "Candidate key does not bind to any entry in the current document",
            key=key, params={"occurrences": 0})
    if len(matches) > 1:
        return _finding(
            CLASSIFICATION_STRUCTURAL, "es.binding_ambiguous",
            f"Candidate key binds to {len(matches)} entries; the translation target is ambiguous",
            key=key, line_number=matches[0].line_number,
            params={"occurrences": len(matches)})
    return None


# ---------------------------------------------------------------------------
# Quality rules (review queue; never blocking on their own).
# ---------------------------------------------------------------------------
def check_missing_translation(entry: Entry, target: str) -> List[EsValidationResult]:
    """Empty target on an entry that does not declare a legal empty slot."""
    if target != "" or entry.value == "" or entry.metadata.get("allow_empty", False):
        return []
    return [_finding(
        CLASSIFICATION_QUALITY, "es.suspected_missing_translation",
        "Entry has no translation and is not declared as a legal empty slot",
        key=entry.key, line_number=entry.line_number,
        params={"sourceText": entry.value, "allowEmpty": False},
        text_sample=entry.value)]


def check_english_status(source: str, target: str, declared_retained: Iterable[str] = (),
                         *, key: Optional[str] = None,
                         line_number: Optional[int] = None) -> List[EsValidationResult]:
    """Untranslated English: declared → informational, undeclared → warning.

    ``declared_retained`` is the set of source texts the project declares as
    intentionally kept in English. An empty declaration set still checks
    for unchanged English; these findings are non-blocking review warnings.
    """
    declared = frozenset(declared_retained)
    if not target or target != source:
        return []
    visible = source
    for token in variable_tokens(source):
        visible = visible.replace(token, "")
    if not any("a" <= character <= "z" or "A" <= character <= "Z" for character in visible):
        return []
    if source in declared:
        return [_finding(
            CLASSIFICATION_INFORMATIONAL, "es.retained_english",
            "Untranslated English matches a declared retained-English entry",
            key=key, line_number=line_number,
            params={"sourceText": source},
            text_sample=source)]
    return [_finding(
        CLASSIFICATION_QUALITY, "es.unregistered_english",
        "Translation is identical untranslated English and is not declared as retained",
        key=key, line_number=line_number,
        params={"sourceText": source},
        text_sample=source)]


@lru_cache(maxsize=16384)
def _term_pattern(term: str) -> "re.Pattern[str]":
    """Whole-word matcher for one glossary term (compiled once, reused).

    A term only matches between non-alphanumeric boundaries, so ``Hai`` no
    longer fires inside ``Hail`` and ``Luna`` no longer fires inside
    ``Lunarium`` (review §10.3). The cache keeps the per-entry cost at one
    substring probe per term: the pattern is only built once a term is known
    to occur in the text.
    """
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])")


def _term_spans(source: str, term: str) -> List[Tuple[int, int]]:
    return [match.span() for match in _term_pattern(term).finditer(source)]


def _consumed_by_longer(term: str, spans: List[Tuple[int, int]],
                        hits: Mapping[str, List[Tuple[int, int]]]) -> bool:
    """True when every occurrence of ``term`` sits inside a longer matched term.

    Review §10.3: the glossary deliberately holds both ``The Deep`` → 星渊 and
    ``Deep`` → 幽海星 (also ``the Shroud`` / ``Shroud``, ``Lunarium`` / ``Luna``).
    Longest-match priority is the pattern the legacy tooling settled on
    (``术语库别名匹配问题.md``); a shorter term is only suppressed when all of
    its occurrences are covered, so ``"Deep Security and Deep"`` still reports
    the standalone ``Deep``.
    """
    longer_spans = [span
                    for other, other_spans in hits.items()
                    if len(other) > len(term) and term in other
                    for span in other_spans]
    if not longer_spans:
        return False
    return all(any(start >= outer_start and end <= outer_end
                   for outer_start, outer_end in longer_spans)
               for start, end in spans)


def matched_glossary_terms(source: str,
                           glossary: Optional[Mapping[str, str]] = ()) -> List[str]:
    """Glossary terms that occur in ``source`` as whole words, longest match winning.

    Returns terms in sorted order so findings stay deterministic. The scan
    service keeps its own (wider) dependency digest on purpose: narrowing that
    digest would change every frozen observation fingerprint.
    """
    if not source or not glossary:
        return []
    hits: Dict[str, List[Tuple[int, int]]] = {}
    for term in sorted(glossary):
        if not term or not glossary[term]:
            continue
        if term not in source:
            continue
        spans = _term_spans(source, term)
        if spans:
            hits[term] = spans
    return [term for term in sorted(hits)
            if not _consumed_by_longer(term, hits[term], hits)]


_STAR_COMPOUND_NEXT = frozenset("系球域区际港图舰群团云座门轨环体盗霸海航")


def _suffix_candidates_for_term(meta: Mapping[str, Any]) -> Tuple[str, ...]:
    """Return redundant CJK suffixes to watch based on term entity_type / origin."""
    entity_type = str(meta.get("entity_type") or "").lower()
    origin = str(meta.get("origin") or "").lower()
    if entity_type in {"planet", "system"} or "planet" in origin or "system" in origin:
        return ("星",)
    if entity_type == "ship" or "ship" in origin:
        return ("号", "级")
    return ()


def _detect_suffix_residue(
    term: str, expected: str, source: str, target: str, meta: Mapping[str, Any],
    *, forbidden: Iterable[str] = (), is_plural_slot: bool = False,
) -> List[str]:
    """Detect residual old suffixes (XX星 / XX号 / XX级) when expected is a substring."""
    expected_clean = expected.strip()
    if len(expected_clean) < 2 or expected_clean not in target:
        return []
    suffixes = _suffix_candidates_for_term(meta)
    if not suffixes:
        return []
    forbidden_set = set(forbidden)
    normalized_target = " ".join(target.strip().split())
    residues: List[str] = []
    for suf in suffixes:
        if expected_clean.endswith(suf):
            continue
        form = f"{expected_clean}{suf}"
        if form in forbidden_set or form not in target:
            continue
        if suf == "级":
            if is_plural_slot and normalized_target == form:
                continue
            if re.search(
                r"(?<![A-Za-z0-9_])" + re.escape(term) + r"[\s-]+class\b",
                source,
                re.IGNORECASE,
            ):
                continue
        for match in re.finditer(re.escape(form), target):
            if suf == "星":
                next_idx = match.end()
                if next_idx < len(target) and target[next_idx] in _STAR_COMPOUND_NEXT:
                    continue
            residues.append(form)
            break
    return residues


def check_terminology(source: str, target: str, glossary: Optional[Mapping[str, str]] = (),
                      *, key: Optional[str] = None,
                      line_number: Optional[int] = None,
                      term_metadata: Optional[Mapping[str, Mapping[str, Any]]] = None,
                      is_plural_slot: bool = False) -> List[EsValidationResult]:
    """Glossary deviation: source contains the term, target lacks its rendering
    or retains a forbidden / superseded / residual-suffix form.

    ``glossary`` maps an English term to its required translation. With an
    empty mapping the check skips quietly (storage comes in a later batch).
    Matching is whole-word with longest-match priority
    (``matched_glossary_terms``), never raw substring containment.

    When ``expected`` *is* present in ``target`` (for example, after dropping
    a redundant suffix such as ``兰德星 -> 兰德`` or ``巨兽级 -> 巨兽`` where
    the new target is a substring of the old one), ``term_metadata`` lets the
    rule still catch:
    - explicit ``forbidden_forms`` (including superseded shortened translations);
    - standalone residual suffixes (``星`` for planet/system, ``号``/``级`` for
      ship) while exempting CJK compounds (``星系``/``星球``/``星域``/...) and
      explicit English ``-class`` / ship plural slots.
    """
    if not glossary:
        return []
    findings: List[EsValidationResult] = []
    meta_map = term_metadata or {}
    for term in matched_glossary_terms(source, glossary):
        expected = glossary[term]
        meta = meta_map.get(term) or {}
        if expected in target:
            forbidden = [str(item) for item in (meta.get("forbidden_forms") or ()) if str(item)]
            reported_forbidden: List[str] = []
            for banned in forbidden:
                banned_present = (
                    banned in target.replace(expected, "")
                    if banned in expected
                    else banned in target
                )
                if banned_present:
                    reported_forbidden.append(banned)
                    findings.append(_finding(
                        CLASSIFICATION_QUALITY, "es.term_deviation",
                        f"Glossary term {term!r} uses forbidden/superseded form {banned!r} "
                        f"instead of {expected!r}",
                        key=key, line_number=line_number,
                        params={
                            "term": term,
                            "expectedTranslation": expected,
                            "reason": "forbidden_form",
                            "forbiddenForm": banned,
                        },
                        text_sample=source))
            for residue in _detect_suffix_residue(
                term, expected, source, target, meta,
                forbidden=reported_forbidden, is_plural_slot=is_plural_slot,
            ):
                findings.append(_finding(
                    CLASSIFICATION_QUALITY, "es.term_deviation",
                    f"Glossary term {term!r} appears with residual suffix form {residue!r} "
                    f"instead of {expected!r}",
                    key=key, line_number=line_number,
                    params={
                        "term": term,
                        "expectedTranslation": expected,
                        "reason": "suffix_residue",
                        "residueForm": residue,
                    },
                    text_sample=source))
            continue
        findings.append(_finding(
            CLASSIFICATION_QUALITY, "es.term_deviation",
            f"Glossary term {term!r} appears in the source but its rendering "
            f"{expected!r} is absent from the translation",
            key=key, line_number=line_number,
            params={"term": term, "expectedTranslation": expected},
            text_sample=source))
    return findings


def check_whitespace_anomalies(source: str, target: str, *, key: Optional[str] = None,
                               line_number: Optional[int] = None) -> List[EsValidationResult]:
    """Punctuation/whitespace anomalies against the source shape.

    Edge whitespace is compared as presence, never position: phrase word
    choices legitimately carry trailing spaces (``"We're "``), so a dropped
    or added edge space is the anomaly, not trailing whitespace itself.
    Skips quietly for empty targets (covered by the missing-translation
    warning) and when source and target are identical.
    """
    if not target or target == source:
        return []
    kinds: List[str] = []
    params: Dict[str, Any] = {}
    source_edges = (source != source.lstrip(), source != source.rstrip())
    target_edges = (target != target.lstrip(), target != target.rstrip())
    if source_edges != target_edges:
        kinds.append("edge_whitespace")
        params.update({
            "sourceLeading": source_edges[0], "sourceTrailing": source_edges[1],
            "targetLeading": target_edges[0], "targetTrailing": target_edges[1],
        })
    if "  " in target and "  " not in source:
        kinds.append("double_space")
    if "\t" in target and "\t" not in source:
        kinds.append("tab")
    if not kinds:
        return []
    params["kinds"] = kinds
    return [_finding(
        CLASSIFICATION_QUALITY, "es.whitespace_anomaly",
        "Whitespace differs from the source shape: " + ", ".join(kinds),
        key=key, line_number=line_number,
        params=params, text_sample=target)]


# ---------------------------------------------------------------------------
# Informational rules (display; project policy decides queue promotion).
# ---------------------------------------------------------------------------
def check_source_changed(source_now: str, expected_source: Optional[str],
                         *, key: Optional[str] = None,
                         line_number: Optional[int] = None) -> List[EsValidationResult]:
    """The source text changed since the caller last recorded it.

    ``expected_source`` comes from persisted state (later batch); ``None``
    skips quietly.
    """
    if expected_source is None or source_now == expected_source:
        return []
    return [_finding(
        CLASSIFICATION_INFORMATIONAL, "es.source_changed",
        "Source text changed since it was last recorded",
        key=key, line_number=line_number,
        params={"previousSource": expected_source, "currentSource": source_now, "reviewQueue": True},
        text_sample=source_now)]


def check_insufficient_context(entry: Entry) -> List[EsValidationResult]:
    """No bounded sibling context is attached to the entry (review §4.1)."""
    context = entry.metadata.get("block_context")
    if context:
        return []
    return [_finding(
        CLASSIFICATION_INFORMATIONAL, "es.insufficient_context",
        "No sibling context is attached for this entry",
        key=entry.key, line_number=entry.line_number,
        params={"contextItems": 0})]


# ---------------------------------------------------------------------------
# Aggregation entry points.
# ---------------------------------------------------------------------------
def validate_entry(entry: Entry, target: str, *, glossary: Optional[Mapping[str, str]] = None,
                   declared_retained: Iterable[str] = (),
                   expected_source: Optional[str] = None,
                   term_metadata: Optional[Mapping[str, Mapping[str, Any]]] = None) -> List[EsValidationResult]:
    """Run every entry-level rule for one candidate translation.

    Structural checks are skipped for an empty target: an empty translation
    is reported by the quality rule only, so importing existing trees with
    empty word slots never produces blocking findings (review §6 M3 keeps
    empty translations).
    """
    source = entry.value
    key = entry.key
    line_number = entry.line_number
    is_plural_slot = str((entry.metadata or {}).get("keyword") or "").lower() == "plural"
    findings: List[EsValidationResult] = []
    if target:
        findings.extend(check_token_encoding(source, target, key=key, line_number=line_number))
        findings.extend(check_variables(source, target, key=key, line_number=line_number))
    findings.extend(check_missing_translation(entry, target))
    findings.extend(check_english_status(source, target, declared_retained,
                                         key=key, line_number=line_number))
    findings.extend(check_terminology(source, target, glossary,
                                      key=key, line_number=line_number,
                                      term_metadata=term_metadata,
                                      is_plural_slot=is_plural_slot))
    findings.extend(check_whitespace_anomalies(source, target,
                                               key=key, line_number=line_number))
    findings.extend(check_source_changed(source, expected_source,
                                         key=key, line_number=line_number))
    return findings


def check_candidate(entries: Iterable[Entry], key: str, target: str, *,
                    glossary: Optional[Mapping[str, str]] = None,
                    declared_retained: Iterable[str] = (),
                    expected_source: Optional[str] = None,
                    term_metadata: Optional[Mapping[str, Mapping[str, Any]]] = None) -> List[EsValidationResult]:
    """Validate a candidate save against the entry list (review §4.4 step 3).

    A candidate that does not bind to exactly one entry is rejected before
    any text rule runs; otherwise the single bound entry is validated.
    """
    entry_list = list(entries)
    binding = check_candidate_binding(entry_list, key)
    if binding is not None:
        return [binding]
    entry = next(entry for entry in entry_list if entry.key == key)
    return validate_entry(entry, target, glossary=glossary,
                          declared_retained=declared_retained,
                          expected_source=expected_source,
                          term_metadata=term_metadata)


def validate_document(document: Document, targets: Optional[Mapping[str, str]] = None, *,
                      glossary: Optional[Mapping[str, str]] = None,
                      declared_retained: Iterable[str] = (),
                      expected_sources: Optional[Mapping[str, str]] = None,
                      term_metadata: Optional[Mapping[str, Mapping[str, Any]]] = None
                      ) -> List[EsValidationResult]:
    """Scan a whole document.

    ``targets=None`` treats the document itself as the current translation
    (each entry's value is scanned); a mapping restricts the scan to the
    given keys and supplies their target text. Parse findings use the
    document's own lexer issues; binding uniqueness is checked over all
    entries; informational context findings are attached here because the
    bounded context lives on parsed entries.
    """
    _, issues = lex_text(document.source_text)
    findings: List[EsValidationResult] = []
    findings.extend(check_parse_issues(issues))
    findings.extend(check_binding_uniqueness(document.entries))
    for entry in document.entries:
        if targets is not None:
            if entry.key not in targets:
                continue
            target = targets[entry.key]
        else:
            target = entry.value
        expected_source = None
        if expected_sources is not None:
            expected_source = expected_sources.get(entry.key)
        findings.extend(validate_entry(entry, target, glossary=glossary,
                                       declared_retained=declared_retained,
                                       expected_source=expected_source,
                                       term_metadata=term_metadata))
        findings.extend(check_insufficient_context(entry))
    return findings


__all__ = [
    "RULESET_VERSION",
    "CLASSIFICATION_STRUCTURAL",
    "CLASSIFICATION_QUALITY",
    "CLASSIFICATION_INFORMATIONAL",
    "QUEUE_POLICY",
    "STRUCTURAL_CODES",
    "QUALITY_CODES",
    "INFORMATIONAL_CODES",
    "EsValidationResult",
    "check_variables",
    "check_token_encoding",
    "check_parse_issues",
    "check_binding_uniqueness",
    "check_candidate_binding",
    "check_missing_translation",
    "check_english_status",
    "check_terminology",
    "matched_glossary_terms",
    "check_whitespace_anomalies",
    "check_source_changed",
    "check_insufficient_context",
    "validate_entry",
    "check_candidate",
    "validate_document",
]
