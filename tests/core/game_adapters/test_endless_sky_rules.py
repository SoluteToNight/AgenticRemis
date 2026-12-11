"""Endless Sky diagnostic rule tests (M2 step 1 of remis_migration_review.md).

Covers the review §4.1 rule classes and their handling contracts:

- every rule has at least one positive and one negative case,
- variable reordering passes (raw multiset comparison, no opaque masks),
- placeholder addition/removal reports a blocking structural error,
- blocking vs non-blocking grading and the reviewQueue/repairQueue
  projection of §4.2,
- quality rules skip quietly when glossary / declared-English data is empty.

Document-level fixtures are transcribed (CRLF and all) from real files of
the read-only reference tree ``es_translation/data``; the origin path is
noted at each constant. Nothing under ``es_translation/`` is imported.
"""
from pathlib import Path

from scripts.core.game_adapters.contracts import Document, Entry
from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.endless_sky_lexer import LexerIssue
from scripts.core.game_adapters.endless_sky_rules import (
    CLASSIFICATION_INFORMATIONAL,
    CLASSIFICATION_QUALITY,
    CLASSIFICATION_STRUCTURAL,
    INFORMATIONAL_CODES,
    QUALITY_CODES,
    RULESET_VERSION,
    STRUCTURAL_CODES,
    check_binding_uniqueness,
    check_candidate,
    check_candidate_binding,
    check_english_status,
    check_insufficient_context,
    check_missing_translation,
    check_parse_issues,
    check_source_changed,
    check_terminology,
    check_token_encoding,
    check_variables,
    check_whitespace_anomalies,
    matched_glossary_terms,
    validate_document,
    validate_entry,
)


def make_entry(value: str, line: int = 3, key: str = "human/hails.txt::/0::name:1",
               **metadata) -> Entry:
    """A minimal translatable entry; metadata mirrors _make_entry defaults."""
    base = {"allow_empty": False, "classification": "translatable"}
    base.update(metadata)
    return Entry(key, value, line, base)


def codes(findings) -> list:
    return [finding.error_code for finding in findings]


def write(path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    return path


# Transcribed from es_translation/data/human/intro missions.txt:893 and
# 831-833 (mission dialog with ES variables and a phrase reference); the
# name/blocked lines are abbreviated from lines 15-16.
MISSION_BLOCK = (
    'mission "Intro [0]"\r\n'
    '\tname "Intro"\r\n'
    '\tblocked "You cannot take this job yet."\r\n'
    '\tdialog `You\'ve reached <destination> with <commodity> aboard.`\r\n'
    '\tdialog phrase "generic arrived-without-npc dialog"\r\n'
)


# ---------------------------------------------------------------------------
# Structural: placeholders and functional references (multiset, order free).
# ---------------------------------------------------------------------------
def test_variable_reordering_passes_multiset_is_order_free():
    source = "You've reached <destination> with <commodity> aboard."
    reordered = "你带着<commodity>抵达了<destination>。"
    assert check_variables(source, reordered) == []
    assert validate_entry(make_entry(source), reordered) == []


def test_placeholder_missing_is_blocking_structural_error():
    source = "You've reached <destination> with <commodity> aboard."
    findings = check_variables(source, "你带着<destination>抵达了。")
    assert codes(findings) == ["es.placeholder_missing"]
    finding = findings[0]
    assert finding.code == "es.placeholder_missing"
    assert finding.error_code == "es.placeholder_missing"
    assert finding.severity == "error"
    assert finding.blocking is True
    assert finding.level.value == "error"
    assert finding.is_valid is False
    assert finding.details_params["classification"] == CLASSIFICATION_STRUCTURAL
    assert finding.details_params["reviewQueue"] is False
    assert finding.details_params["repairQueue"] is False
    assert finding.details_params["ruleset_version"] == RULESET_VERSION == "es-v2"
    assert finding.details_params["missingTokens"] == ["<commodity>"]
    # Original text and placeholders stay readable, never masked.
    assert "<commodity>" in finding.message


def test_placeholder_added_is_blocking_structural_error():
    source = "You've reached <destination>."
    findings = check_variables(source, "抵达了<destination>。<commodity> <extra>")
    assert codes(findings) == ["es.placeholder_added"]
    assert findings[0].blocking is True
    assert findings[0].details_params["addedTokens"] == ["<commodity>", "<extra>"]
    # Negative: identical multiset passes.
    assert check_variables(source, "抵达了<destination>。") == []


def test_functional_reference_modified_is_structural():
    source = 'Hail, ${phrase "friendly hail"} pilot. Ready &[fuel: 50] to go.'
    findings = check_variables(
        source, '你好，${phrase "warm hail"}飞行员。&[fuel: 45] 准备好了。')
    assert codes(findings) == ["es.functional_reference_modified"]
    params = findings[0].details_params
    assert params["missingReferences"] == ['${phrase "friendly hail"}', "&[fuel: 50]"]
    assert params["addedReferences"] == ['${phrase "warm hail"}', "&[fuel: 45]"]
    assert findings[0].blocking is True
    # Negative: identical functional references pass.
    assert check_variables(
        source, '你好，${phrase "friendly hail"}飞行员。&[fuel: 50] 准备好了。') == []


def test_placeholder_missing_and_added_reported_together():
    source = "Escort <ship> to <planet>."
    findings = check_variables(source, "护送<ship>到 &<extra>。")
    assert codes(findings) == ["es.placeholder_missing", "es.placeholder_added"]


def test_illegal_multiline_token_is_blocking():
    findings = check_token_encoding("line", "line one\nline two")
    assert codes(findings) == ["es.illegal_multiline_token"]
    assert findings[0].blocking is True
    assert findings[0].details_params["classification"] == CLASSIFICATION_STRUCTURAL
    assert check_token_encoding("line", "同一行") == []


def test_quote_conflict_is_blocking_single_quote_kind_passes():
    findings = check_token_encoding("x", 'has "both" `quotes`')
    assert codes(findings) == ["es.quote_conflict"]
    assert findings[0].blocking is True
    assert check_token_encoding("a <b>", "`a` <b>") == []


def test_parse_failure_is_structural_and_mixed_indentation_is_quality():
    findings = check_parse_issues([
        LexerIssue("missing_closing_quote", "warning", 'closing " is missing', 12),
        LexerIssue("mixed_indentation", "warning",
                   "line indentation mixes tabs and spaces", 5),
    ])
    assert codes(findings) == ["es.parse_failure", "es.mixed_indentation"]
    assert findings[0].blocking is True
    assert findings[0].line_number == 12
    assert findings[0].details_params["lexerCode"] == "missing_closing_quote"
    assert findings[1].blocking is False
    assert findings[1].severity == "warning"
    assert findings[1].details_params["reviewQueue"] is True
    assert codes(check_parse_issues([])) == []


def test_binding_rules_block_ambiguous_and_missing_keys():
    duplicate = make_entry("first", line=4)
    twin = Entry(duplicate.key, "second", 9, {})
    findings = check_binding_uniqueness([duplicate, twin])
    assert codes(findings) == ["es.binding_ambiguous"]
    assert findings[0].blocking is True
    assert findings[0].details_params["occurrences"] == 2
    assert check_binding_uniqueness([duplicate]) == []

    missing = check_candidate_binding([duplicate], "other/file.txt::/0::name:1")
    assert missing is not None and missing.error_code == "es.binding_missing"
    assert missing.blocking is True
    assert check_candidate_binding([duplicate], duplicate.key) is None


# ---------------------------------------------------------------------------
# Quality rules (review queue, never blocking).
# ---------------------------------------------------------------------------
def test_suspected_missing_translation_warning_not_blocking():
    entry = make_entry("You cannot take this job yet.")
    findings = check_missing_translation(entry, "")
    assert codes(findings) == ["es.suspected_missing_translation"]
    finding = findings[0]
    assert finding.severity == "warning"
    assert finding.blocking is False
    assert finding.details_params["classification"] == CLASSIFICATION_QUALITY
    assert finding.details_params["reviewQueue"] is True
    assert finding.details_params["repairQueue"] is False
    assert finding.details_params["sourceText"] == entry.value
    # Negatives: translated text, empty source, declared empty slot.
    assert check_missing_translation(entry, "你还不能接这个任务。") == []
    assert check_missing_translation(make_entry(""), "") == []
    assert check_missing_translation(make_entry("", allow_empty=True), "") == []


def test_unregistered_english_warning_and_declared_retained_info():
    source = "Human"
    assert codes(check_english_status(source, "Human", [])) == ["es.unregistered_english"]
    assert codes(validate_entry(make_entry(source), "Human")) == ["es.unregistered_english"]
    assert check_english_status("<player>", "<player>", []) == []
    # Undeclared untranslated English -> quality warning.
    findings = check_english_status(source, "Human", ["Interference"])
    assert codes(findings) == ["es.unregistered_english"]
    assert findings[0].severity == "warning"
    assert findings[0].blocking is False
    assert findings[0].details_params["reviewQueue"] is True
    # Declared retained English -> informational only.
    declared = check_english_status(source, "Human", ["Human"])
    assert codes(declared) == ["es.retained_english"]
    assert declared[0].severity == "info"
    assert declared[0].is_valid is True
    assert declared[0].blocking is False
    assert declared[0].details_params["classification"] == CLASSIFICATION_INFORMATIONAL
    # Negative: a translated value is neither of the two.
    assert check_english_status(source, "人类", ["Human"]) == []
    # Pure-CJK sources are never flagged.
    assert check_english_status("人类", "人类", []) == []


def test_literal_escape_identity_and_multiplicity_are_protected():
    source = r"First\nSecond\tThird\n"
    assert any(finding.blocking for finding in validate_entry(make_entry(source), "第一第二第三"))
    assert any(finding.blocking for finding in validate_entry(make_entry(source), r"第一\n第二\t第三"))
    assert not any(finding.blocking for finding in validate_entry(make_entry(source), r"第一\n第二\t第三\n"))


def test_terminology_deviation_with_glossary_and_empty_glossary_skips():
    source = "You installed a Jump Drive and a Solar Core."
    glossary = {"Jump Drive": "跳跃引擎", "Solar Core": "太阳核心"}
    findings = check_terminology(source, "你安装了跳跃引擎。", glossary)
    assert codes(findings) == ["es.term_deviation"]
    assert findings[0].severity == "warning"
    assert findings[0].blocking is False
    assert findings[0].details_params["term"] == "Solar Core"
    assert findings[0].details_params["expectedTranslation"] == "太阳核心"
    # Negative: every glossary rendering present -> quiet.
    assert check_terminology(source, "你安装了跳跃引擎和太阳核心。", glossary) == []
    # Empty glossary data skips quietly, including through validate_entry.
    assert check_terminology(source, "你安装了跳跃引擎。", {}) == []
    assert validate_entry(make_entry(source), "任何译文。", glossary={}) == []


def test_terminology_never_matches_inside_a_longer_word():
    """Review §10.3: the shipped corpus was already correct; the rule was not.

    These are the exact false positives the real project produced after M6.
    """
    assert check_terminology("Hail, captain!", "致意，船长！", {"Hai": "亥族"}) == []
    assert check_terminology("Vijaat Ojniis Sieasej",
                             "维贾特·奥尼伊斯·西阿塞吉", {"Vi": "维族"}) == []
    assert check_terminology("Lunarium", "月影社", {"Luna": "月球"}) == []
    assert check_terminology("before", "之前", {"ore": "矿石"}) == []
    assert check_terminology("getting", "得到", {"tin": "锡"}) == []
    # Hyphen and digit edges are boundaries; the term still matches there.
    assert codes(check_terminology("Hai-Hai", "亥族-亥族", {"Hai": "亥族"})) == []
    assert codes(check_terminology("(Hai)", "（海族）", {"Hai": "亥族"})) == ["es.term_deviation"]
    assert codes(check_terminology("Hai2", "亥族", {"Hai": "亥族"})) == []


def test_terminology_prefers_the_longest_glossary_match():
    """``The Deep`` → 星渊 and ``Deep`` → 幽海星 coexist on purpose."""
    glossary = {"The Deep": "星渊", "the Deep": "星渊", "Deep": "幽海星",
                "Deep Security": "星渊安保"}
    assert check_terminology("Take us to the Deep.", "带我们去星渊。", glossary) == []
    assert check_terminology("A Deep Security captain.", "一名星渊安保舰长。",
                             glossary) == []
    # The standalone planet name is still checked.
    findings = check_terminology("We reached Deep.", "我们抵达了星渊。", glossary)
    assert [item.details_params["term"] for item in findings] == ["Deep"]
    # A standalone mention next to a longer one is not swallowed.
    both = check_terminology("Deep Security and Deep are different.",
                             "星渊安保和星渊是两回事。", glossary)
    assert [item.details_params["term"] for item in both] == ["Deep"]
    # Longest-match priority only suppresses terms without their own occurrence.
    assert matched_glossary_terms("the Deep", glossary) == ["the Deep"]
    assert matched_glossary_terms("Deep", glossary) == ["Deep"]


def test_whitespace_anomaly_kinds_and_negatives():
    source = "Deliver the goods."
    findings = check_whitespace_anomalies(source, " 送达货物。 ")
    assert codes(findings) == ["es.whitespace_anomaly"]
    assert findings[0].severity == "warning"
    assert findings[0].blocking is False
    assert findings[0].details_params["kinds"] == ["edge_whitespace"]
    assert findings[0].details_params["targetLeading"] is True
    # A dropped joining space in a phrase word is flagged (source has edge
    # whitespace, target does not).
    dropped = check_whitespace_anomalies("We're ", "We're")
    assert codes(dropped) == ["es.whitespace_anomaly"]
    doubled = check_whitespace_anomalies(source, "送达  货物。")
    assert doubled[0].details_params["kinds"] == ["double_space"]
    tabbed = check_whitespace_anomalies(source, "送达\t货物。")
    assert tabbed[0].details_params["kinds"] == ["tab"]
    # Negatives: identical shape, phrase-style trailing space kept.
    assert check_whitespace_anomalies(source, "送达货物。") == []
    assert check_whitespace_anomalies("We're ", "我们 ") == []
    # Empty target is left to the missing-translation rule.
    assert check_whitespace_anomalies(source, "") == []


# ---------------------------------------------------------------------------
# Informational rules.
# ---------------------------------------------------------------------------
def test_source_changed_info_only_when_expected_source_given():
    entry = make_entry("Old source text.")
    findings = check_source_changed("New source text.", "Old source text.",
                                    key=entry.key, line_number=entry.line_number)
    assert codes(findings) == ["es.source_changed"]
    assert findings[0].severity == "info"
    assert findings[0].is_valid is True
    assert findings[0].blocking is False
    assert findings[0].details_params["reviewQueue"] is True
    assert findings[0].details_params["previousSource"] == "Old source text."
    assert check_source_changed("Same.", "Same.") == []
    # No recorded state -> quiet skip.
    assert check_source_changed("Anything.", None) == []


def test_insufficient_context_info_when_no_block_context():
    findings = check_insufficient_context(make_entry("lonely"))
    assert codes(findings) == ["es.insufficient_context"]
    assert findings[0].severity == "info"
    assert findings[0].blocking is False
    assert findings[0].details_params["reviewQueue"] is False
    with_context = make_entry("social", block_context=({"role": "name", "text": "x"},))
    assert check_insufficient_context(with_context) == []


# ---------------------------------------------------------------------------
# Aggregation and grading.
# ---------------------------------------------------------------------------
def test_validate_entry_skips_structural_checks_for_empty_target():
    entry = make_entry("You've reached <destination>.")
    findings = validate_entry(entry, "")
    # An empty translation is a quality warning only, never blocking (M3
    # keeps empty translations importable).
    assert codes(findings) == ["es.suspected_missing_translation"]
    assert all(not finding.blocking for finding in findings)
    # allow_empty entries are entirely clean.
    assert validate_entry(make_entry("", allow_empty=True), "") == []


def test_validate_entry_orders_structural_quality_informational():
    entry = make_entry('Install the Jump Drive "<extra>" aboard.')
    # Newline -> illegal multiline; ASCII quote + backtick -> quote conflict;
    # <extra> kept, <ship> added -> placeholder_added; the glossary rendering
    # is absent -> term deviation; the trailing newline + double space ->
    # whitespace anomaly; the recorded source differs -> source changed.
    target = '货舱 "<extra>" `<ship>` 装有  Jump Drive。\n'
    findings = validate_entry(
        entry, target,
        glossary={"Jump Drive": "跳跃引擎"},
        expected_source="Old source.")
    assert codes(findings) == [
        "es.illegal_multiline_token",
        "es.quote_conflict",
        "es.placeholder_added",
        "es.term_deviation",
        "es.whitespace_anomaly",
        "es.source_changed",
    ]
    assert [finding.blocking for finding in findings] == [
        True, True, True, False, False, False]
    assert [finding.severity for finding in findings] == [
        "error", "error", "error", "warning", "warning", "info"]
    assert findings[0].key == entry.key
    assert findings[0].line_number == entry.line_number


def test_check_candidate_rejects_unbindable_keys_then_validates_entry():
    adapter = EndlessSkyAdapter()
    document = adapter.parse_text(MISSION_BLOCK, Path("zh_cn/human/intro missions.txt"),
                                  {"relative_path": "human/intro missions.txt"})
    dialog = next(e for e in document.entries if e.metadata["field_role"] == "dialog_text")

    missing = check_candidate(document.entries, "human/intro missions.txt::/9::name:1", "x")
    assert codes(missing) == ["es.binding_missing"]
    assert missing[0].blocking is True

    good = check_candidate(document.entries, dialog.key,
                           "你带着<commodity>抵达了<destination>。")
    assert good == []

    broken = check_candidate(document.entries, dialog.key, "你抵达了。")
    # Both source variables are gone: one finding listing both tokens.
    assert codes(broken) == ["es.placeholder_missing"]
    assert broken[0].details_params["missingTokens"] == ["<commodity>", "<destination>"]
    assert all(f.blocking for f in broken)


def test_validate_document_reports_parse_and_entry_findings():
    adapter = EndlessSkyAdapter()
    unclosed = MISSION_BLOCK + '\tname "Broken\r\n'
    document = adapter.parse_text(unclosed, Path("zh_cn/human/intro missions.txt"),
                                  {"relative_path": "human/intro missions.txt"})
    dialog = next(e for e in document.entries if e.metadata["field_role"] == "dialog_text")
    findings = validate_document(document, {dialog.key: "你抵达了。"})
    # The unclosed quote on the last line is a structural parse failure;
    # the dropped variables in the candidate are structural too.
    assert "es.parse_failure" in codes(findings)
    assert "es.placeholder_missing" in codes(findings)
    parse_finding = next(f for f in findings if f.error_code == "es.parse_failure")
    assert parse_finding.line_number == 6
    assert parse_finding.blocking is True

    # Negative: a clean document with valid candidates has no structural
    # findings and no quality findings.
    clean = adapter.parse_text(MISSION_BLOCK, Path("zh_cn/human/intro missions.txt"),
                               {"relative_path": "human/intro missions.txt"})
    targets = {e.key: e.value for e in clean.entries}
    targets[dialog.key] = "你带着<commodity>抵达了<destination>。"
    assert [f for f in validate_document(clean, targets) if f.blocking] == []
    assert codes(validate_document(clean, targets)) == ["es.unregistered_english"] * 2


def test_validate_document_binding_and_info_paths():
    adapter = EndlessSkyAdapter()
    document = adapter.parse_text(MISSION_BLOCK, Path("zh_cn/human/intro missions.txt"),
                                  {"relative_path": "human/intro missions.txt"})
    assert codes(validate_document(document)) == ["es.unregistered_english"] * len(document.entries)
    # Declared retained English turns untranslated entries into info items.
    findings = validate_document(document, declared_retained=[
        e.value for e in document.entries])
    assert codes(findings) == ["es.retained_english"] * len(document.entries)
    assert all(f.severity == "info" and not f.blocking for f in findings)
    # Source-change reporting via recorded state.
    stale = {e.key: e.value + " (old)" for e in document.entries}
    findings = validate_document(document, expected_sources=stale)
    assert codes(findings) == ["es.unregistered_english", "es.source_changed"] * len(document.entries)
    # Every parsed entry carries bounded context, so no insufficient-context
    # info fires on a real adapter document.
    assert "es.insufficient_context" not in codes(findings)
    contextless = Entry("other.txt::/0::name:1", "text", 1, {})
    assert codes(validate_document(
        Document(document.path, document.source_text, (contextless,),
                 document.metadata))) == ["es.unregistered_english", "es.insufficient_context"]


def test_blocking_vs_non_blocking_grading():
    structural = check_variables("a <b>", "a") + check_token_encoding("x", "n\nl")
    quality = (check_missing_translation(make_entry("src"), "")
               + check_terminology("a Jump Drive", "x", {"Jump Drive": "跳跃引擎"})
               + check_whitespace_anomalies("src", " tgt ")
               + check_parse_issues([LexerIssue("mixed_indentation", "warning",
                                                "mixed", 2)]))
    informational = (check_source_changed("new", "old")
                     + check_insufficient_context(make_entry("s"))
                     + check_english_status("Human", "Human", ["Human"]))
    for finding in structural:
        assert finding.blocking is True
        assert finding.severity == "error"
        assert finding.error_code in STRUCTURAL_CODES
        assert finding.details_params["classification"] == CLASSIFICATION_STRUCTURAL
        assert finding.details_params["reviewQueue"] is False
    for finding in quality:
        assert finding.blocking is False
        assert finding.severity == "warning"
        assert finding.error_code in QUALITY_CODES
        assert finding.details_params["classification"] == CLASSIFICATION_QUALITY
        assert finding.details_params["reviewQueue"] is True
        assert finding.details_params["repairQueue"] is False
    for finding in informational:
        assert finding.blocking is False
        assert finding.severity == "info"
        assert finding.error_code in INFORMATIONAL_CODES
        assert finding.details_params["classification"] == CLASSIFICATION_INFORMATIONAL
        assert finding.details_params["reviewQueue"] is (finding.error_code == "es.source_changed")
    # Every ES finding carries the es-v1 ruleset version in its projection.
    for finding in structural + quality + informational:
        assert finding.ruleset_version == "es-v2"
        assert finding.details_params["ruleset_version"] == "es-v2"
        assert finding.details_params["repairQueue"] is False


def test_terminology_catches_forbidden_forms_and_suffix_residue():
    glossary = {
        "Tangled Shroud": "纠缠帷幕",
        "Rand": "兰德",
        "Kornephoros": "河中",
        "Behemoth": "巨兽",
        "Star Queen": "星后",
        "Polari": "波拉里",
    }
    term_metadata = {
        "Tangled Shroud": {"forbidden_forms": ["纠缠帷幕星"]},
        "Rand": {"entity_type": "planet", "origin": "Republic/Planet.json"},
        "Kornephoros": {"entity_type": "system", "origin": "Republic/System.json"},
        "Behemoth": {"entity_type": "ship", "origin": "Human/Human ships.json"},
        "Star Queen": {"entity_type": "ship", "origin": "Human/Human ships.json"},
        "Polari": {"entity_type": "ship", "origin": "General/Alien ships.json"},
    }
    findings = check_terminology(
        "Crossing the Tangled Shroud toward Rand in Kornephoros with a Behemoth, a Polari-class scout, and the Star Queen.",
        "穿越纠缠帷幕星前往河中星系的兰德星，同行有一艘巨兽级、一艘波拉里级侦察船和星后号。",
        glossary,
        term_metadata=term_metadata,
    )
    by_term = {f.details_params["term"]: f for f in findings}
    assert sorted(by_term) == ["Behemoth", "Rand", "Star Queen", "Tangled Shroud"]
    assert by_term["Tangled Shroud"].details_params["reason"] == "forbidden_form"
    assert by_term["Tangled Shroud"].details_params["forbiddenForm"] == "纠缠帷幕星"
    assert by_term["Rand"].details_params["reason"] == "suffix_residue"
    assert by_term["Rand"].details_params["residueForm"] == "兰德星"
    assert by_term["Behemoth"].details_params["residueForm"] == "巨兽级"
    assert by_term["Star Queen"].details_params["residueForm"] == "星后号"
    # Ship plural slot `<name>级` is exempted
    plural_findings = check_terminology(
        "Behemoth", "巨兽级", {"Behemoth": "巨兽"},
        term_metadata={"Behemoth": {"entity_type": "ship"}},
        is_plural_slot=True,
    )
    assert plural_findings == []
