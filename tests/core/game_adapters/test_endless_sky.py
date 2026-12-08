"""Endless Sky adapter tests (M1 of remis_migration_review.md).

Every fixture below is transcribed (CRLF and all) from real files of the
read-only reference tree ``es_translation/data``; the origin path is noted at
each constant. Nothing under ``es_translation/`` is written or imported.
"""
from pathlib import Path

import pytest

from scripts.core.game_adapters.endless_sky import (
    ADAPTER_FORMAT,
    EndlessSkyAdapter,
    file_identity,
)
from scripts.core.game_adapters.registry import (
    adapter_for_path,
    game_capabilities,
    resource_adapter,
)


@pytest.fixture
def adapter() -> EndlessSkyAdapter:
    return EndlessSkyAdapter()


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Real ES data files use CRLF endings; newline="" keeps them verbatim.
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    return path


def test_ui_messages_and_capacity_names_keep_functional_tokens(adapter, tmp_path):
    source = (
        'message "test event"\n'
        '\ttext "Ready."\n'
        '\tcategory "normal"\n'
        '\tphrase "alternatives"\n'
        '"display capacities"\n'
        '\t"outfit space" "outfit space free:"\n'
        '\t\trequired\n'
    )
    path = write(tmp_path / "data" / "_ui" / "versioned.txt", source)
    document = adapter.parse(path)
    assert [entry.value for entry in document.entries] == ["Ready.", "outfit space free:"]
    translations = dict(zip((entry.key for entry in document.entries), ["已就绪。", "剩余装备空间："]))
    output = next(iter(adapter.render(document, translations, {"code": "zh-CN"}).values()))
    assert output == source.replace("Ready.", "已就绪。").replace("outfit space free:", "剩余装备空间：")


# Transcribed from es_translation/data/human/hails.txt:14-27 (phrase
# "ship bribe rejection") and lines 415-418 (replace rules).
HAILS_PHRASE = (
    "# Copyright (c) 2014 by Michael Zahniser\r\n"
    "\r\n"
    'phrase "ship bribe rejection"\r\n'
    "\tword\r\n"
    '\t\t"We\'re "\r\n'
    "\tword\r\n"
    '\t\t"fighting a"\r\n'
    '\t\t"in a"\r\n'
    "\treplace\r\n"
    '\t\t"a e" "an e"\r\n'
)

# Transcribed from es_translation/data/human/deep jobs.txt:14-24: two word
# choices whose only member is a single space inside backticks.
DEEP_JOBS_SPACES = (
    'phrase "deep mystery cube pickup"\r\n'
    "\tword\r\n"
    "\t\t`As instructed, you`\r\n"
    "\tword\r\n"
    "\t\t` `\r\n"
    "\tword\r\n"
    "\t\t` `\r\n"
    "\tword\r\n"
    "\t\t`open a deposit box`\r\n"
)

# Transcribed from es_translation/data/wanderer/wanderers.txt:899-903
# (planet "The Eye" with a legal empty word slot).
EYE_PLANET = (
    'planet "The Eye"\r\n'
    '\tspaceport ""\r\n'
    '\twormhole "The Eye"\r\n'
)

# Transcribed from es_translation/data/human/intro missions.txt:15-56
# (conversation "intro mission", abbreviated to one branch).
INTRO_CONVERSATION = (
    'conversation "intro mission"\r\n'
    "\tbranch deep\r\n"
    '\t\thas "start: deep"\r\n'
    "\t\r\n"
    "\tchoice\r\n"
    '\t\t`\t"Yeah, I\'m still kind of in shock over how much money I spent."`\r\n'
    "\t\t\tgoto money\r\n"
    "\tlabel money\r\n"
    "\t`He grins. \"I know the feeling.\"`\r\n"
    "\t\tgoto captain\r\n"
)

# Adapted from es_translation/data/human/intro missions.txt:25-31 (choice
# inside a mission conversation) and lines 485-493 (`on offer` / `conversation`
# nesting). The prompt text repeats the bare keyword so the line carries two
# same-text tokens; the real repeated-token line is
# `ship "Emerald Sword" "Emerald Sword"`,
# es_translation/data/sheragi/archaeology missions.txt:1445.
DUPLICATE_TOKEN_MISSION = (
    'mission "Intro [0]"\r\n'
    "\ton offer\r\n"
    "\t\tconversation\r\n"
    '\t\t\tchoice "choice"\r\n'
    "\t\t\t\t`First option.`\r\n"
    "\t\t\t\t\tgoto one\r\n"
    "\t\t\tlabel one\r\n"
    "\t\t\t`First branch.`\r\n"
)

# Transcribed from es_translation/data/human/intro missions.txt:893 (mission
# dialog with ES variables) and lines 831-833 (dialog phrase reference).
MISSION_BLOCK = (
    'mission "Intro [0]"\r\n'
    '\tname "Intro"\r\n'
    '\tblocked "You cannot take this job yet."\r\n'
    '\tillegal 1000 `The authorities fine you for smuggling.`\r\n'
    "\tlog \"Sold a jump drive to the Heliarchs.\"\r\n"
    '\tlog "Factions" "Saryds" `Saryds look like centaurs.`\r\n'
    "\ton offer\r\n"
    "\t\tconversation\r\n"
    '\t\t\t`You check the specs of your new <flagship model>.`\r\n'
    "\t\t\t\tdecline\r\n"
    '\tdialog `You\'ve reached <destination> with <commodity> aboard.`\r\n'
    '\tdialog phrase "generic arrived-without-npc dialog"\r\n'
)

# Transcribed from es_translation/data/persons.txt:1200-1202 (word choices
# carrying trailing comments).
TRAILING_COMMENT_PHRASE = (
    'phrase "person quote"\r\n'
    "\tword\r\n"
    '\t\t"I am a light sleeper; but I am a heavy dreamer." # Owl City\r\n'
    '\t\t"Did you know Viggo broke his toe?" # LoTR\r\n'
)

# Transcribed from es_translation/data/substitutions.txt:14-23.
SUBSTITUTIONS_BLOCK = (
    "substitutions\r\n"
    '\t# Substitution for home planet defaults to your start planet.\r\n'
    '\t"<home planet>" "<start planet>"\r\n'
    '\t"<home planet>" "Earth"\r\n'
    '\t\thas "start: syndicate"\r\n'
)


def test_noop_render_preserves_comments_indent_blank_lines_crlf(adapter, tmp_path):
    path = write(tmp_path / "human" / "hails.txt", HAILS_PHRASE)
    doc = adapter.parse(path, {"relative_path": "human/hails.txt"})
    assert doc.metadata["format"] == ADAPTER_FORMAT
    assert doc.entries, "phrase word choices must be extracted"
    rendered = adapter.render(doc, {e.key: e.value for e in doc.entries}, {"code": "zh-CN"})
    # Byte-for-byte: header comment, blank lines, indentation, CRLF endings.
    assert next(iter(rendered.values())) == HAILS_PHRASE


def test_render_offsets_account_for_leading_bom(adapter, tmp_path):
    # Windows 编辑器可能保存带 UTF-8 BOM 的文件。parse_lines 在切行后剥离
    # 行 1 的 BOM 再做词法分析，render 把行 1 的 token span 映射回原文时
    # 必须把 BOM 加回去——否则替换点前移一个字符，写坏文件（引号前空格丢失）。
    text = '\ufefftip "Hello tip"\n'
    doc = adapter.parse_text(text, tmp_path / "tips.txt", {"relative_path": "tips.txt"})
    entry = doc.entries[0]
    rendered = adapter.render(doc, {entry.key: "提示一"}, {"code": "zh-CN"})
    assert next(iter(rendered.values())) == '\ufefftip "提示一"\n'
    reparsed = adapter.parse_text(
        next(iter(rendered.values())), tmp_path / "tips.txt", {"relative_path": "tips.txt"})
    assert [e.value for e in reparsed.entries] == ["提示一"]


def test_edit_preserves_trailing_comment_and_line_ending(adapter, tmp_path):
    path = write(tmp_path / "persons.txt", TRAILING_COMMENT_PHRASE)
    doc = adapter.parse(path, {"relative_path": "persons.txt"})
    target = next(e for e in doc.entries if "light sleeper" in e.value)
    rendered = adapter.render(doc, {target.key: "我睡觉浅，但梦很沉。"}, {"code": "zh-CN"})
    text = next(iter(rendered.values()))
    lines = text.splitlines()
    assert lines[2] == '\t\t"我睡觉浅，但梦很沉。" # Owl City'
    assert lines[3] == '\t\t"Did you know Viggo broke his toe?" # LoTR'
    assert text.count("\r\n") == TRAILING_COMMENT_PHRASE.count("\r\n")
    assert text.endswith("\r\n")


def test_same_line_duplicate_tokens_replace_by_token_identity(adapter, tmp_path):
    path = write(tmp_path / "human" / "intro missions.txt", DUPLICATE_TOKEN_MISSION)
    doc = adapter.parse(path, {"relative_path": "human/intro missions.txt"})
    # The bare keyword and the quoted prompt share the text "choice"; only
    # the prompt is an entry (conversation_choice at token index 1).
    prompts = [e for e in doc.entries if e.metadata["field_role"] == "conversation_choice"]
    assert [e.value for e in prompts] == ["choice"]
    prompt = prompts[0]
    assert prompt.metadata["value_index"] == 1
    assert prompt.metadata["quote"] == '"'

    rendered = adapter.render(doc, {prompt.key: "抉择"}, {"code": "zh-CN"})
    lines = next(iter(rendered.values())).splitlines()
    # The bare functional keyword stays; only the quoted prompt is replaced.
    assert lines[3] == '\t\t\tchoice "抉择"'
    # Reparse: exactly one entry changed, the bare keyword still tokenizes.
    reparsed = adapter.parse_text(next(iter(rendered.values())), path)
    values = [e.value for e in reparsed.entries
              if e.metadata["field_role"] == "conversation_choice"]
    assert values == ["抉择"]


def test_identical_space_choices_are_edited_independently(adapter, tmp_path):
    path = write(tmp_path / "human" / "deep jobs.txt", DEEP_JOBS_SPACES)
    doc = adapter.parse(path, {"relative_path": "human/deep jobs.txt"})
    spaces = [e for e in doc.entries if e.value == " "]
    assert len(spaces) == 2, "both single-space word choices must exist"
    assert spaces[0].key != spaces[1].key
    rendered = adapter.render(doc, {spaces[0].key: "，"}, {"code": "zh-CN"})
    lines = next(iter(rendered.values())).splitlines()
    assert lines[4] == "\t\t`，`"
    assert lines[6] == "\t\t` `"  # the second identical token is untouched
    assert "As instructed, you" in next(iter(rendered.values()))


def test_empty_word_slot_round_trip(adapter, tmp_path):
    path = write(tmp_path / "wanderer" / "wanderers.txt", EYE_PLANET)
    doc = adapter.parse(path, {"relative_path": "wanderer/wanderers.txt"})
    slot = next(e for e in doc.entries if e.metadata["field_role"] == "spaceport")
    assert slot.value == ""  # empty string is a value, not a missing target
    assert slot.metadata["token_start"] < slot.metadata["token_end"]

    filled = adapter.render(doc, {slot.key: "无人知晓这里曾有过什么。"}, {"code": "zh-CN"})
    text = next(iter(filled.values()))
    assert '\tspaceport "无人知晓这里曾有过什么。"' in text
    # Round trip back to the empty slot.
    filled_doc = adapter.parse_text(text, path, {"relative_path": "wanderer/wanderers.txt"})
    back = adapter.render(filled_doc, {slot.key: ""}, {"code": "zh-CN"})
    assert EYE_PLANET == next(iter(back.values()))
    # Empty target passes the deterministic rules (no error diagnostics).
    assert adapter.validate("whatever", "") == []


def test_variables_are_a_multiset_order_is_free(adapter):
    source = "You've reached <destination> with <commodity> aboard."
    assert adapter.validate(source, "你带着<commodity>抵达了<destination>。") == []
    missing = adapter.validate(source, "你带着<commodity>抵达了。")
    assert [d.code for d in missing] == ["es.variable_mismatch"]
    assert missing[0].severity == "error"
    extra = adapter.validate(source, "抵达了<destination>。<commodity> &<extra>")
    assert [d.code for d in extra] == ["es.variable_mismatch"]


def test_empty_candidate_with_source_variable_agrees_between_precheck_and_save(adapter):
    """F2 回归：源含变量 + 空候选（合法空词槽，评审 §6-M3）时，规则层预检
    （``endless_sky_rules.validate_entry``）与共享保存路径（
    ``game_adapters/proofreading.save_proofread_data`` 所用的
    ``adapter.validate`` error 门槛）语义一致：都不阻断保存。"""
    from scripts.core.game_adapters.contracts import Entry
    from scripts.core.game_adapters.endless_sky_rules import validate_entry

    source = "You have reached <destination>."
    entry = Entry("data/missions/test.txt::mission/test/0::description:1", source, 3)

    # Precheck side: only the quality-level missing-translation warning,
    # nothing blocking.
    findings = validate_entry(entry, "")
    assert [f.code for f in findings] == ["es.suspected_missing_translation"]
    assert all(not f.blocking for f in findings)

    # Save-path side: the same gate the shared save path applies is
    # "any diagnostic with severity error" — an empty candidate must not
    # trip it, only warn.
    diagnostics = adapter.validate(source, "")
    assert [d.code for d in diagnostics] == ["es.variable_mismatch"]
    assert [d.severity for d in diagnostics] == ["warning"]
    assert not any(d.severity == "error" for d in diagnostics)

    # A non-empty candidate that drops the variable stays a structural error.
    assert [d.severity for d in adapter.validate(source, "你抵达了。")] == ["error"]


def test_target_must_stay_encodable_as_one_token(adapter):
    assert [d.code for d in adapter.validate("x", 'has "both" `quotes`')] == ["es.quote_conflict"]
    assert [d.code for d in adapter.validate("x", "line one\nline two")] == ["es.newline_in_token"]
    assert adapter.validate("a <b>", "`a` <b>") == []  # single quote kind is fine


def test_mission_roles_from_real_structure(adapter, tmp_path):
    path = write(tmp_path / "human" / "intro missions.txt", MISSION_BLOCK)
    doc = adapter.parse(path, {"relative_path": "human/intro missions.txt"})
    roles = {}
    for entry in doc.entries:
        roles.setdefault(entry.metadata["field_role"], []).append(entry.value)
    assert roles["name"] == ["Intro"]
    assert roles["blocked_message"] == ["You cannot take this job yet."]
    # illegal <fine> <message>: value index 2, from paradise world jobs.txt:162 form.
    assert roles["illegal_message"] == ["The authorities fine you for smuggling."]
    # log "text" and log "name" "type" "text": last token only.
    assert roles["log_text"] == [
        "Sold a jump drive to the Heliarchs.",
        "Saryds look like centaurs.",
    ]
    assert roles["conversation_text"] == ["You check the specs of your new <flagship model>."]
    assert roles["dialog_text"] == ["You've reached <destination> with <commodity> aboard."]
    # `dialog phrase "..."` is a functional reference and must not be extracted.
    assert all("generic arrived" not in value for values in roles.values() for value in values)
    # `decline` is an engine command; conversation control lines stay untouched.
    assert "decline" not in {e.value for e in doc.entries}


def test_substitutions_and_conditions_preserved(adapter, tmp_path):
    path = write(tmp_path / "substitutions.txt", SUBSTITUTIONS_BLOCK)
    doc = adapter.parse(path, {"relative_path": "substitutions.txt"})
    values = [(e.metadata["node_path"], e.value) for e in doc.entries]
    assert values[0][1] == "<start planet>"
    assert values[1][1] == "Earth"
    # The conditional `has "start: syndicate"` child is functional data.
    assert all(value != "start: syndicate" for _, value in values)


def test_discover_accepts_es_tree_and_rejects_foreign_txt(adapter, tmp_path):
    write(tmp_path / "data" / "human" / "hails.txt", HAILS_PHRASE)
    write(tmp_path / "data" / "human" / "deep jobs.txt", DEEP_JOBS_SPACES)
    # Not ES: first content line starts no registered root.
    write(tmp_path / "data" / "random notes.txt", "hello world\nsome list\n")
    write(tmp_path / "data" / ".hidden" / "hails.txt", HAILS_PHRASE)
    write(tmp_path / "data" / "empty.txt", "# only a comment\r\n")

    discovery = adapter.discover(tmp_path, {"code": "en"})
    found = {r.relative_path for r in discovery.resources}
    assert found == {"human/hails.txt", "human/deep jobs.txt"}
    assert not discovery.diagnostics
    assert discovery.metadata["source_root"] == str(tmp_path / "data")

    # A project allowlist narrows the accepted resources further.
    narrowed = adapter.discover(tmp_path, {"code": "en", "resource_allowlist": ["human/hails.txt"]})
    assert {r.relative_path for r in narrowed.resources} == {"human/hails.txt"}

    missing = adapter.discover(tmp_path / "nowhere", {"code": "en"})
    assert missing.diagnostics[0].code == "data_root_missing"


def test_discover_flags_tree_without_endless_sky_files(adapter, tmp_path):
    write(tmp_path / "docs" / "readme.txt", "just some prose\n")
    discovery = adapter.discover(tmp_path, {"code": "en"})
    assert not discovery.resources
    assert discovery.diagnostics[0].code == "no_endless_sky_data"


def test_keys_are_stable_without_discovery_metadata(adapter, tmp_path):
    source = write(tmp_path / "proj" / "data" / "human" / "hails.txt", HAILS_PHRASE)
    target = write(tmp_path / "proj" / "zh_cn" / "human" / "hails.txt", HAILS_PHRASE)
    src_doc = adapter.parse(source, {"relative_path": "human/hails.txt"})
    tgt_doc = adapter.parse(target)  # proofreading-style parse without metadata
    assert file_identity(target) == "human/hails.txt"
    assert [e.key for e in src_doc.entries] == [e.key for e in tgt_doc.entries]


def test_file_identity_without_metadata_takes_rightmost_tree_root(tmp_path):
    """回归（修复批次 #4）：无元数据兜底必须取最后一个树根段。

    探针 1（工作区前缀恰好含 data/ 段）：旧的从左扫描把工作区前缀吞进
    identity（产出 my-projects/wanderer-mod/zh_cn/wanderer/wanderers.txt），
    GUI 校对保存因此整体失败；正确 identity 只保留树内相对路径。
    探针 2（正常布局）：zh_cn 树内还有 data/ 段，最内层树根胜出。
    纯路径计算，file_identity 不触碰文件系统。
    """
    probe = Path("E:/work/data/my-projects/wanderer-mod/zh_cn/wanderer/wanderers.txt")
    assert file_identity(probe) == "wanderer/wanderers.txt"

    normal = tmp_path / "wanderer-mod" / "zh_cn" / "data" / "wanderer" / "wanderers.txt"
    assert file_identity(normal) == "wanderer/wanderers.txt"

    # 两种常规树根都成立（与 discovery 的 relative_path 一致）。
    assert file_identity(tmp_path / "mod" / "zh_cn" / "human" / "hails.txt") == "human/hails.txt"
    assert file_identity(tmp_path / "mod" / "data" / "human" / "hails.txt") == "human/hails.txt"


def test_file_identity_without_root_segment_keeps_full_tail(tmp_path):
    """无树根段命中时行为不变：完整路径尾（修复批次 #4 的不变式）。"""
    relative = Path("plain/wanderer/wanderers.txt")
    assert file_identity(relative) == "plain/wanderer/wanderers.txt"
    bare = tmp_path / "plain" / "wanderer" / "wanderers.txt"
    assert file_identity(bare) == "/".join(bare.parts)


def test_registered_project_discovery(adapter, tmp_path):
    import json

    assert isinstance(resource_adapter("endless_sky"), EndlessSkyAdapter)
    capabilities = game_capabilities("endless_sky")
    assert capabilities["resource_adapter"] == "endless_sky"
    assert capabilities["independent_translation_mod"] is True

    # adapter_for_path recognizes ES tree folders without claiming other games.
    assert isinstance(adapter_for_path(tmp_path / "zh_cn" / "human" / "hails.txt"), EndlessSkyAdapter)
    assert isinstance(adapter_for_path(tmp_path / "data" / "hails.txt"), EndlessSkyAdapter)
    assert adapter_for_path(tmp_path / "docs" / "notes.txt") is None
    assert adapter_for_path(tmp_path / "media" / "lua" / "shared" / "Translate" / "EN" / "UI_EN.txt").game_id == "project_zomboid"
    assert adapter_for_path(tmp_path / "Defs" / "Things.xml").game_id == "rimworld"

    profile_path = Path(__file__).parents[3] / "data" / "config" / "game_profiles.json"
    profiles = json.loads(profile_path.read_text(encoding="utf-8"))
    profile = next(item for item in profiles.values() if item.get("id") == "endless_sky")
    assert profile["format_adapter_id"] == "endless_sky"
    assert profile["source_localization_folder"] == "data"

    from scripts.app_settings import GAME_ID_ALIASES, GAME_PROFILES_BY_ID
    assert "endless_sky" in GAME_PROFILES_BY_ID
    assert GAME_ID_ALIASES["endless sky"] == "endless_sky"


def test_adapter_for_path_probes_endless_sky_root_structure(adapter, tmp_path):
    """F3 回归：ES 认领使用与 discover 相同的真实结构探测——data/ 下的
    任意 .txt 不再仅凭目录形状被认领，首行不是已注册 ES root 的文件保持
    interchange（adapter_for_path 返回 None）。"""
    data = tmp_path / "data"
    # A real ES resource: first content line starts a registered root.
    es_file = write(data / "wanderer" / "wanderers.txt",
                    'planet "The Eye"\r\n\tspaceport ""\r\n')
    assert isinstance(adapter_for_path(es_file), EndlessSkyAdapter)
    # A genuinely non-ES .txt in the same tree is never claimed.
    notes = write(data / "notes.txt", "remember to water the plants\r\n")
    assert adapter_for_path(notes) is None
    # A file with no content line at all is not an ES resource either.
    empty = write(data / "empty.txt", "# only a comment\r\n")
    assert adapter_for_path(empty) is None
    # Paths that do not exist on disk cannot be probed and keep the
    # folder-shape claim (parse of them fails downstream regardless).
    assert isinstance(adapter_for_path(tmp_path / "data" / "hails.txt"), EndlessSkyAdapter)


def test_archive_import_binds_by_relative_path_and_imports_empty_slots(tmp_path):
    from scripts.core.game_adapters.archive_bridge import scan_source, scan_translations

    # English source tree and a zh tree that mirrors it file for file.
    write(tmp_path / "data" / "wanderer" / "wanderers.txt", EYE_PLANET)
    write(tmp_path / "data" / "human" / "hails.txt", HAILS_PHRASE)
    write(tmp_path / "zh_cn" / "wanderer" / "wanderers.txt",
          EYE_PLANET.replace('spaceport ""', 'spaceport "无人知晓"'))
    # The phrase word choice keeps its original English text (untranslated).
    write(tmp_path / "zh_cn" / "human" / "hails.txt", HAILS_PHRASE.replace('"a e" "an e"', '"a e" "an e"'))

    scan = scan_source(str(tmp_path / "data"), "en", "endless_sky")
    assert scan.scanned_file_count == 2
    results, matched = scan_translations(scan.files, [str(tmp_path / "zh_cn")], "endless_sky")
    # zh_cn is recognized as the zh-CN tree (underscored language code folder).
    assert list(results) == ["zh-CN"]
    eye = results["zh-CN"]["wanderer/wanderers.txt"]
    # The translated empty slot is imported as a value...
    assert "无人知晓" in eye
    # ...and the hails file is bound by relative path, untranslated slots included.
    assert results["zh-CN"]["human/hails.txt"].count("We're ") == 1
    assert matched >= 3


def test_project_flow_discovers_translation_tree_files(adapter, tmp_path):
    """Review §3.3: the registered adapter must make translation files visible
    to the project file discovery (discover_manifest), not only parseable."""
    from scripts.core.game_adapters.project_support import discover_manifest

    write(tmp_path / "data" / "human" / "hails.txt", HAILS_PHRASE)
    write(tmp_path / "zh_cn" / "human" / "hails.txt", HAILS_PHRASE)

    manifest = discover_manifest("p1", str(tmp_path / "data"), [str(tmp_path / "zh_cn")],
                                 "en", "endless_sky", None)
    by_type = {item["file_type"] for item in manifest["files"]}
    assert by_type == {"source", "translation"}
    translation = next(item for item in manifest["files"] if item["file_type"] == "translation")
    assert translation["file_path"].replace("\\", "/").endswith("zh_cn/human/hails.txt")
    assert translation["original_key_count"] == len(adapter.parse(
        Path(translation["file_path"])).entries)
