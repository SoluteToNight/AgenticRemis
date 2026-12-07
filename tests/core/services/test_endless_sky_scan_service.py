"""Endless Sky scan service tests (M2 step 2 of remis_migration_review.md).

Covers the review §4.2/§4.3 file-level scan contract on the deterministic
rules of ``endless_sky_rules`` (no HTTP routes, no model/provider, no
database — the service takes plain project records and paths):

- the §4.2 payload lands in the project ``.remis_errors.json`` sidecar with
  blocking vs quality vs informational grading and the
  ``reviewQueue``/``repairQueue`` projection,
- repeated scans are idempotent (byte-identical sidecar, no new records),
- a recorded decision survives rescans of the same observation while a
  changed target text (or a changed glossary dependency) reopens the issue,
- the fingerprint deps are sliced to the entries the emitting rule actually
  consulted: an unrelated glossary term, an unrelated declared entry, or a
  policy change never resets a recorded decision,
- resolved issues exit the current set only within a successful scan of
  their own file; a partial scan never settles other files,
- a failed scan (unreadable target, missing source binding) keeps the
  previous records and reports the failure,
- the line number is display-only: a broken line that moves keeps its
  ``issue_id`` and updates its displayed line.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from scripts.core.services.endless_sky_scan_service import EndlessSkyScanService
from scripts.utils.validation_issue_identity import sha256_text

FILE_NAME = "human/hails.txt"
KEY_NAME = "human/hails.txt::/0/0::name:1"
KEY_BLOCKED = "human/hails.txt::/0/1::blocked_message:1"
KEY_DIALOG = "human/hails.txt::/0/2::dialog_text:1"
KEY_SECOND_NAME = "human/hails.txt::/1/0::name:1"

SOURCE_TEXT = (
    'mission "Intro"\r\n'
    '\tname "Intro"\r\n'
    '\tblocked "You cannot take this job yet."\r\n'
    '\tdialog `You\'ve reached <destination> with <commodity> aboard.`\r\n'
    '\r\n'
    'mission "Second"\r\n'
    '\tname "Second"\r\n'
)

# 半成品译文：name 带连续空格（whitespace anomaly），blocked 为空（suspected
# missing translation），dialog 丢了 <commodity>（placeholder_missing）。
TARGET_TEXT_DIRTY = (
    'mission "Intro"\r\n'
    '\tname "入  门"\r\n'
    '\tblocked ""\r\n'
    '\tdialog `你带着<destination>抵达了。`\r\n'
    '\r\n'
    'mission "Second"\r\n'
    '\tname "第二段任务"\r\n'
)

TARGET_TEXT_CLEAN = (
    'mission "Intro"\r\n'
    '\tname "入门"\r\n'
    '\tblocked "你还不能接这个任务。"\r\n'
    '\tdialog `你带着<commodity>抵达了<destination>`\r\n'
    '\r\n'
    'mission "Second"\r\n'
    '\tname "第二段任务"\r\n'
)

PORTS_SOURCE_TEXT = (
    'planet "Earth"\r\n'
    '\tname "Earth"\r\n'
    '\tdescription "A quiet blue planet."\r\n'
    '\tspaceport ""\r\n'
)
# zh 侧加入一个不存在的占位符（placeholder_added，blocking）。
PORTS_TARGET_DIRTY = (
    'planet "Earth"\r\n'
    '\tname "地球"\r\n'
    '\tdescription "安静的蓝色星球 <gravity>"\r\n'
    '\tspaceport ""\r\n'
)
PORTS_TARGET_CLEAN = PORTS_TARGET_DIRTY.replace(" <gravity>", "。")

# 术语偏离 + 空白异常并存的译文（glossary 重开精度测试用）。
TARGET_TEXT_GLOSSARY = (
    'mission "Intro"\r\n'
    '\tname "入  门"\r\n'
    '\tblocked "你还不能接这个工作。"\r\n'
    '\tdialog `你带着<commodity>抵达了<destination>`\r\n'
    '\r\n'
    'mission "Second"\r\n'
    '\tname "第二段任务"\r\n'
)

# name 原文未译（target == source）：declared 集合非空时产生
# unregistered_english / retained_english（依赖粒度 declared 侧测试用）。
TARGET_TEXT_ENGLISH = (
    'mission "Intro"\r\n'
    '\tname "Intro"\r\n'
    '\tblocked ""\r\n'
    '\tdialog `你带着<commodity>抵达了<destination>`\r\n'
    '\r\n'
    'mission "Second"\r\n'
    '\tname "第二段任务"\r\n'
)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")
    return path


def _make_project(tmp_path: Path, *, with_manifest: bool = True,
                  target_text: str = TARGET_TEXT_DIRTY):
    """A minimal registered ES project: frozen English source + zh mirror."""
    mod = tmp_path / "wanderer-mod"
    en_file = _write(mod / "data" / FILE_NAME, SOURCE_TEXT)
    zh_file = _write(mod / "zh_cn" / FILE_NAME, target_text)
    if with_manifest:
        manifest = {"schema_version": 1, "game_id": "endless_sky", "files": {
            FILE_NAME: {"source_path": f"data/{FILE_NAME}", "language": "zh-CN"}}}
        _write(mod / "zh_cn" / ".remis-localization-manifest.json",
               json.dumps(manifest, ensure_ascii=False, indent=2))
    project = {
        "project_id": "proj-1",
        "source_path": str(mod),
        "translation_dirs": [str(mod / "zh_cn")],
        "source_language": "en",
        "game_id": "endless_sky",
    }
    return {"mod": mod, "en_file": en_file, "zh_file": zh_file, "project": project}


def _service() -> EndlessSkyScanService:
    return EndlessSkyScanService()


def _scan(state, **kwargs):
    return _service().scan(
        state["project"],
        project_files=[{"file_id": "file-zh-1", "file_path": str(state["zh_file"])}],
        **kwargs,
    )


def _sidecar(state) -> list[dict]:
    path = Path(state["project"]["source_path"]) / ".remis_errors.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _write_sidecar(state, records: list[dict]) -> None:
    path = Path(state["project"]["source_path"]) / ".remis_errors.json"
    path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")


def _sidecar_hash(state) -> str:
    path = Path(state["project"]["source_path"]) / ".remis_errors.json"
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _one(records, error_code, key=None):
    matches = [r for r in records if r["error_code"] == error_code
               and (key is None or r["key"] == key)]
    assert len(matches) == 1, (error_code, key, len(matches))
    return matches[0]


def _decide(state, record, *, status: str, assessment=None, attempts: int = 1) -> None:
    """Simulate an external agent decision on one persisted issue."""
    records = _sidecar(state)
    for item in records:
        if item["issue_id"] == record["issue_id"]:
            item["status"] = status
            item["attempts"] = attempts
            if assessment is not None:
                item["assessment"] = assessment
    _write_sidecar(state, records)


# ---------------------------------------------------------------------------
# §4.2 payload and grading.
# ---------------------------------------------------------------------------
def test_scan_persists_review_payload_with_blocking_and_quality_grading(tmp_path):
    state = _make_project(tmp_path)
    report = _scan(state)

    assert report.project_id == "proj-1"
    assert report.target_lang == "zh-CN"
    assert report.ruleset_version == "es-v2"
    assert [o.file_name for o in report.scanned_files] == [FILE_NAME]
    assert report.failed_files == []
    assert report.sidecar_updated is True

    records = _sidecar(state)
    structural = _one(records, "es.placeholder_missing", KEY_DIALOG)
    quality = _one(records, "es.suspected_missing_translation", KEY_BLOCKED)
    info = _one(records, "es.insufficient_context", KEY_SECOND_NAME)

    # Structural: blocking, no queue promotion into the model repair path.
    assert structural["blocking"] is True
    assert structural["severity"] == "error"
    assert structural["status"] == "detected"
    assert structural["ruleset_version"] == "es-v2"
    assert structural["details_params"]["classification"] == "validation_failure"
    assert structural["details_params"]["reviewQueue"] is False
    assert structural["details_params"]["repairQueue"] is False
    assert structural["source_str"] == "You've reached <destination> with <commodity> aboard."
    assert structural["target_str"] == "你带着<destination>抵达了。"
    assert structural["target_hash"] == sha256_text("你带着<destination>抵达了。")
    assert structural["file_id"] == "file-zh-1"
    assert structural["file_name"] == FILE_NAME
    assert structural["file_path"] == str(state["zh_file"])
    assert Path(structural["file_path"]).is_file()
    assert structural["project_id"] == "proj-1"
    assert structural["target_lang"] == "zh-CN"
    assert structural["line_number"] == 4  # display-only
    assert len(structural["issue_id"]) == 64
    assert len(structural["observation_fingerprint"]) == 64

    # Quality: review queue, never blocking on its own.
    assert quality["blocking"] is False
    assert quality["severity"] == "warning"
    assert quality["details_params"]["classification"] == "human_review"
    assert quality["details_params"]["reviewQueue"] is True
    assert quality["details_params"]["repairQueue"] is False
    assert quality["source_str"] == "You cannot take this job yet."
    assert quality["target_str"] == ""

    # Informational: display only, policy decides queue promotion later.
    assert info["blocking"] is False
    assert info["severity"] == "info"
    assert info["details_params"]["classification"] == "informational"
    assert info["details_params"]["reviewQueue"] is False
    assert info["details_params"]["repairQueue"] is False

    # Distinct stable identities per observation.
    ids = {record["issue_id"] for record in records}
    assert len(ids) == len(records) == 4


def test_project_shape_errors_are_value_errors(tmp_path):
    state = _make_project(tmp_path)
    broken = dict(state["project"])
    broken["translation_dirs"] = []
    with pytest.raises(ValueError):
        _service().scan(broken)
    missing_root = dict(state["project"])
    missing_root["source_path"] = str(tmp_path / "nope")
    with pytest.raises(ValueError):
        _service().scan(missing_root)


# ---------------------------------------------------------------------------
# Idempotency.
# ---------------------------------------------------------------------------
def test_repeated_scan_is_idempotent(tmp_path):
    state = _make_project(tmp_path)
    first = _scan(state)
    assert len(first.outcomes) == 1
    assert first.outcomes[0].new_issues == 4

    before = _sidecar_hash(state)
    second = _scan(state)

    assert second.sidecar_updated is False  # byte-identical result skips the write
    assert _sidecar_hash(state) == before
    outcome = second.outcomes[0]
    assert (outcome.new_issues, outcome.reopened_issues,
            outcome.resolved_issues, outcome.preserved_decisions) == (0, 0, 0, 4)
    assert outcome.active_issues == 4
    records = _sidecar(state)
    assert len({record["issue_id"] for record in records}) == 4

    # Atomic replace leaves no temporary files behind.
    assert sorted(item.name for item in Path(state["project"]["source_path"]).iterdir()
                  if not item.name.startswith("data")) == [
        ".remis_errors.json", "zh_cn"]


# ---------------------------------------------------------------------------
# Decisions, reopen, and dependency changes.
# ---------------------------------------------------------------------------
def test_rescan_keeps_recorded_decision_for_same_observation(tmp_path):
    state = _make_project(tmp_path)
    report = _scan(state)
    quality = _one(_sidecar(state), "es.suspected_missing_translation", KEY_BLOCKED)
    _decide(state, quality, status="ignored", assessment={"reason": "intentional slot"},
            attempts=2)

    second = _scan(state)
    kept = _one(_sidecar(state), "es.suspected_missing_translation", KEY_BLOCKED)
    assert kept["status"] == "ignored"
    assert kept["assessment"] == {"reason": "intentional slot"}
    assert kept["attempts"] == 2
    assert kept["observation_fingerprint"] == quality["observation_fingerprint"]
    assert second.outcomes[0].preserved_decisions == 4
    assert second.outcomes[0].reopened_issues == 0


def test_changed_target_reopens_issue_and_resets_decision(tmp_path):
    state = _make_project(tmp_path)
    _scan(state)
    anomaly = _one(_sidecar(state), "es.whitespace_anomaly", KEY_NAME)
    assert anomaly["status"] == "detected"
    _decide(state, anomaly, status="ignored", assessment={"reason": "phrasing"})

    # New translation text, still anomalous (tab instead of double space):
    # same identity (project+lang+file+key+rule), changed observation.
    state["zh_file"].write_text(
        TARGET_TEXT_DIRTY.replace('\tname "入  门"', '\tname "入\t门"'),
        encoding="utf-8", newline="")
    report = _scan(state)

    reopened = _one(_sidecar(state), "es.whitespace_anomaly", KEY_NAME)
    assert reopened["issue_id"] == anomaly["issue_id"]
    assert reopened["observation_fingerprint"] != anomaly["observation_fingerprint"]
    assert reopened["status"] == "detected"  # decision reset by the reopen
    assert "assessment" not in reopened
    assert reopened["target_str"] == "入\t门"
    outcome = report.outcomes[0]
    assert outcome.reopened_issues == 1
    assert outcome.resolved_issues == 0

    # Unrelated record keeps both its decision-free status and fingerprint.
    structural = _one(_sidecar(state), "es.placeholder_missing", KEY_DIALOG)
    assert structural["status"] == "detected"


def test_glossary_change_reopens_only_glossary_findings(tmp_path):
    state = _make_project(tmp_path, target_text=TARGET_TEXT_GLOSSARY)
    _scan(state, glossary={"job": "任务"})
    term = _one(_sidecar(state), "es.term_deviation", KEY_BLOCKED)
    assert term["details_params"]["term"] == "job"
    assert term["details_params"]["expectedTranslation"] == "任务"
    _decide(state, term, status="ignored", assessment={"reason": "approved variant"})
    anomaly = _one(_sidecar(state), "es.whitespace_anomaly", KEY_NAME)
    _decide(state, anomaly, status="ignored")

    # The expected rendering changes: the term observation depends on the
    # glossary, the whitespace observation does not.
    _scan(state, glossary={"job": "差事"})

    reopened_term = _one(_sidecar(state), "es.term_deviation", KEY_BLOCKED)
    assert reopened_term["issue_id"] == term["issue_id"]  # same term id, same key
    assert reopened_term["observation_fingerprint"] != term["observation_fingerprint"]
    assert reopened_term["status"] == "detected"
    assert "assessment" not in reopened_term
    assert reopened_term["details_params"]["expectedTranslation"] == "差事"

    kept_anomaly = _one(_sidecar(state), "es.whitespace_anomaly", KEY_NAME)
    assert kept_anomaly["status"] == "ignored"  # glossary change does not touch it
    assert kept_anomaly["observation_fingerprint"] == anomaly["observation_fingerprint"]


# ---------------------------------------------------------------------------
# Dependency granularity: deps are sliced to what the rule actually consulted.
# ---------------------------------------------------------------------------
def test_policy_change_preserves_decisions(tmp_path):
    # No ES rule consumes policy data, so the policy fingerprint is part of
    # no observation fingerprint: a policy change must reopen nothing.
    state = _make_project(tmp_path)
    _scan(state, policy_fingerprint="policy-1")
    anomaly = _one(_sidecar(state), "es.whitespace_anomaly", KEY_NAME)
    _decide(state, anomaly, status="ignored", assessment={"reason": "phrasing"})

    report = _scan(state, policy_fingerprint="policy-2")

    kept = _one(_sidecar(state), "es.whitespace_anomaly", KEY_NAME)
    assert kept["status"] == "ignored"
    assert kept["assessment"] == {"reason": "phrasing"}
    assert kept["observation_fingerprint"] == anomaly["observation_fingerprint"]
    outcome = report.outcomes[0]
    assert (outcome.new_issues, outcome.reopened_issues, outcome.resolved_issues) == (0, 0, 0)
    assert outcome.preserved_decisions == 4


def test_unrelated_glossary_term_preserves_decisions(tmp_path):
    # The term dep is the {term: rendering} subset of the glossary terms that
    # occur in the finding's source text, so adding a term this file never
    # mentions must not reset the recorded decision on existing findings.
    state = _make_project(tmp_path, target_text=TARGET_TEXT_GLOSSARY)
    _scan(state, glossary={"job": "任务"})
    term = _one(_sidecar(state), "es.term_deviation", KEY_BLOCKED)
    _decide(state, term, status="ignored", assessment={"reason": "approved variant"})
    anomaly = _one(_sidecar(state), "es.whitespace_anomaly", KEY_NAME)
    _decide(state, anomaly, status="ignored")

    report = _scan(state, glossary={"job": "任务", "planet": "行星"})

    kept_term = _one(_sidecar(state), "es.term_deviation", KEY_BLOCKED)
    assert kept_term["issue_id"] == term["issue_id"]
    assert kept_term["status"] == "ignored"
    assert kept_term["assessment"] == {"reason": "approved variant"}
    assert kept_term["observation_fingerprint"] == term["observation_fingerprint"]
    assert kept_term["details_params"]["expectedTranslation"] == "任务"
    kept_anomaly = _one(_sidecar(state), "es.whitespace_anomaly", KEY_NAME)
    assert kept_anomaly["status"] == "ignored"
    outcome = report.outcomes[0]
    assert (outcome.new_issues, outcome.reopened_issues, outcome.resolved_issues) == (0, 0, 0)


def test_declared_dependency_change_is_sliced_to_the_source_entry(tmp_path):
    # Symmetric to the glossary case: the declared dep covers only the
    # declared entries related to this observation (the ones matching its
    # source text), so unrelated declarations never reset a decision — while
    # declaring this exact source still swaps the rule outcome.
    state = _make_project(tmp_path, target_text=TARGET_TEXT_ENGLISH)
    _scan(state, declared_retained=["Some unrelated phrase"])
    unregistered = _one(_sidecar(state), "es.unregistered_english", KEY_NAME)
    assert unregistered["details_params"]["sourceText"] == "Intro"
    _decide(state, unregistered, status="ignored", assessment={"reason": "keep as is"})

    report = _scan(state, declared_retained=["Some unrelated phrase", "Another phrase"])

    kept = _one(_sidecar(state), "es.unregistered_english", KEY_NAME)
    assert kept["status"] == "ignored"
    assert kept["assessment"] == {"reason": "keep as is"}
    assert kept["observation_fingerprint"] == unregistered["observation_fingerprint"]
    outcome = report.outcomes[0]
    assert (outcome.new_issues, outcome.reopened_issues, outcome.resolved_issues) == (0, 0, 0)

    # Declaring the source itself resolves the warning and surfaces the
    # informational retained-English observation instead.
    report = _scan(state, declared_retained=["Some unrelated phrase", "Intro"])
    records = _sidecar(state)
    retained = _one(records, "es.retained_english", KEY_NAME)
    assert retained["issue_id"] != unregistered["issue_id"]
    assert retained["details_params"]["sourceText"] == "Intro"
    assert all(record["error_code"] != "es.unregistered_english" for record in records)
    assert report.outcomes[0].resolved_issues == 1


# ---------------------------------------------------------------------------
# Resolution semantics.
# ---------------------------------------------------------------------------
def test_resolved_issues_exit_the_current_set(tmp_path):
    state = _make_project(tmp_path)
    first = _scan(state)
    before_ids = {record["issue_id"] for record in _sidecar(state)}
    assert len(before_ids) == 4

    state["zh_file"].write_text(TARGET_TEXT_CLEAN, encoding="utf-8", newline="")
    report = _scan(state)

    records = _sidecar(state)
    assert {record["error_code"] for record in records} == {"es.insufficient_context"}
    outcome = report.outcomes[0]
    assert outcome.resolved_issues == 3  # placeholder + missing translation + whitespace
    assert outcome.active_issues == 1
    assert outcome.reopened_issues == 0
    remaining = _one(records, "es.insufficient_context")
    assert remaining["issue_id"] in before_ids  # untouched, still the same observation


# ---------------------------------------------------------------------------
# Partial scans.
# ---------------------------------------------------------------------------
def _add_ports_file(state):
    """A second file pair without a manifest entry (fallback source binding)."""
    _write(Path(state["project"]["source_path"]) / "data" / "human" / "ports.txt",
           PORTS_SOURCE_TEXT)
    ports_zh = _write(Path(state["project"]["source_path"]) / "zh_cn" / "human" / "ports.txt",
                      PORTS_TARGET_DIRTY)
    return ports_zh


def test_partial_scan_does_not_settle_other_files(tmp_path):
    state = _make_project(tmp_path)
    ports_zh = _add_ports_file(state)
    full = _scan(state)
    assert sorted(outcome.file_name for outcome in full.scanned_files) == [
        FILE_NAME, "human/ports.txt"]
    ports_before = [record for record in _sidecar(state)
                    if record["file_name"] == "human/ports.txt"]
    # planet Earth has three sibling entries, so no insufficient_context here.
    assert {record["error_code"] for record in ports_before} == {"es.placeholder_added"}

    # ports.txt is fixed on disk, but the scan scope covers hails.txt only:
    # the clean ports state must NOT settle its persisted findings.
    ports_zh.write_text(PORTS_TARGET_CLEAN, encoding="utf-8", newline="")
    report = _scan(state, file_scope=[FILE_NAME])

    assert [outcome.file_name for outcome in report.scanned_files] == [FILE_NAME]
    after = [record for record in _sidecar(state)
             if record["file_name"] == "human/ports.txt"]
    assert after == ports_before
    hails = [record for record in _sidecar(state) if record["file_name"] == FILE_NAME]
    assert {record["error_code"] for record in hails} == {
        "es.placeholder_missing", "es.suspected_missing_translation",
        "es.whitespace_anomaly", "es.insufficient_context"}

    # A full scan now settles the fixed file.
    report = _scan(state)
    ports_after = [record for record in _sidecar(state)
                   if record["file_name"] == "human/ports.txt"]
    assert ports_after == []  # placeholder_added exits; name/info stay resolved too
    assert [outcome.file_name for outcome in report.scanned_files] == [
        FILE_NAME, "human/ports.txt"]


def test_unresolvable_scope_item_is_reported_as_failed(tmp_path):
    state = _make_project(tmp_path)
    _scan(state)
    before = _sidecar_hash(state)

    report = _scan(state, file_scope=["human/missing.txt"])

    assert len(report.failed_files) == 1
    failed = report.failed_files[0]
    assert failed.file_name == "human/missing.txt"
    assert failed.status == "failed"
    assert "not found" in failed.reason
    assert report.sidecar_updated is False
    assert _sidecar_hash(state) == before


def test_scope_by_file_id_and_absolute_path(tmp_path):
    state = _make_project(tmp_path)
    _add_ports_file(state)
    ports_path = Path(state["project"]["source_path"]) / "zh_cn" / "human" / "ports.txt"
    report = _scan(state, file_scope=[{"file_id": "file-zh-1"},
                                      {"file_path": str(ports_path)}])
    assert sorted(outcome.file_name for outcome in report.scanned_files) == [
        FILE_NAME, "human/ports.txt"]
    by_name = {outcome.file_name: outcome for outcome in report.scanned_files}
    assert by_name[FILE_NAME].file_id == "file-zh-1"
    assert by_name["human/ports.txt"].file_id == ""  # not in the registered set


# ---------------------------------------------------------------------------
# Scan failures.
# ---------------------------------------------------------------------------
def test_unreadable_target_keeps_previous_records_and_reports_failure(tmp_path):
    state = _make_project(tmp_path)
    _scan(state)
    before_records = _sidecar(state)
    before_hash = _sidecar_hash(state)

    state["zh_file"].write_bytes(b'mission "Intro"\r\n\tname "\xff\xfe"\r\n')
    report = _scan(state)

    assert len(report.failed_files) == 1
    failed = report.failed_files[0]
    assert failed.file_name == FILE_NAME
    assert failed.status == "failed"
    assert "UnicodeDecodeError" in failed.reason or "decode" in failed.reason.lower()
    assert report.sidecar_updated is False  # nothing to change on disk
    assert _sidecar_hash(state) == before_hash
    assert _sidecar(state) == before_records


def test_missing_source_binding_keeps_previous_records(tmp_path):
    state = _make_project(tmp_path, with_manifest=False)
    _scan(state)
    before_records = _sidecar(state)

    state["en_file"].unlink()
    report = _scan(state)

    assert report.failed_files[0].status == "failed"
    assert "no source file bound" in report.failed_files[0].reason
    assert _sidecar(state) == before_records


def test_unreadable_sidecar_aborts_scan_instead_of_rebuilding(tmp_path):
    state = _make_project(tmp_path)
    _scan(state)
    sidecar_path = Path(state["project"]["source_path"]) / ".remis_errors.json"
    sidecar_path.write_text("{not json", encoding="utf-8")

    with pytest.raises(ValueError, match="unreadable"):
        _scan(state)
    assert sidecar_path.read_text(encoding="utf-8") == "{not json"  # untouched


# ---------------------------------------------------------------------------
# Line numbers are display-only.
# ---------------------------------------------------------------------------
def test_moved_broken_line_keeps_identity_and_updates_display_line(tmp_path):
    state = _make_project(tmp_path)
    # An unclosed quote breaks token parsing: a lexer-level, keyless finding.
    broken_line = '\tblocked "他还说没有闭合\r\n'
    state["zh_file"].write_text(
        TARGET_TEXT_DIRTY.replace('\tblocked ""\r\n', broken_line),
        encoding="utf-8", newline="")
    report = _scan(state)
    parse_record = _one(_sidecar(state), "es.parse_failure")
    assert parse_record["key"] == ""
    assert parse_record["blocking"] is True
    assert parse_record["line_number"] == 3
    assert parse_record["target_str"] == broken_line.rstrip("\r\n")
    parse_id = parse_record["issue_id"]
    assert report.outcomes[0].error_code_counts["es.parse_failure"] == 1

    # Two comment lines above shift the physical line; the observation (the
    # broken line content) is unchanged, so identity and decision survive.
    state["zh_file"].write_text(
        "# comment one\r\n# comment two\r\n"
        + TARGET_TEXT_DIRTY.replace('\tblocked ""\r\n', broken_line),
        encoding="utf-8", newline="")
    _scan(state)

    records = [record for record in _sidecar(state)
               if record["error_code"] == "es.parse_failure"]
    assert len(records) == 1
    assert records[0]["issue_id"] == parse_id
    assert records[0]["line_number"] == 5  # display-only update


def test_identical_broken_lines_collapse_into_one_observation(tmp_path):
    state = _make_project(tmp_path)
    broken_line = '\tblocked "他还说没有闭合\r\n'
    state["zh_file"].write_text(
        TARGET_TEXT_DIRTY.replace('\tblocked ""\r\n', broken_line + broken_line),
        encoding="utf-8", newline="")
    report = _scan(state)

    records = [record for record in _sidecar(state)
               if record["error_code"] == "es.parse_failure"]
    assert len(records) == 1  # same content, same stable identity
    assert records[0]["line_number"] == 3
    assert report.outcomes[0].error_code_counts["es.parse_failure"] == 1
