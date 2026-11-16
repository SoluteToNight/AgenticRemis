"""M6 第①步：ENDLESS_SKY 提示词模板接入 preset 体系。

修复审查 low：endless_sky profile 声明 prompt_preset="ENDLESS_SKY" 但模板不存在，
ConfigManager 静默回退 VICTORIA3（scripts/core/config_manager.py:52-56）。

覆盖：
1. 三个 ENDLESS_SKY_* 模板存在且可被 base_handler 的 format 参数干净渲染；
2. 模板包含变量保护/术语表/输出契约/引号与空词槽关键指令；
3. ConfigManager 对 endless_sky profile 解析出的模板不再是 VICTORIA3 文案；
4. PZ/RimWorld 既有模板行为不变；未知 preset 的回退语义保持原样。
"""
from pathlib import Path

from scripts.config import prompts
from scripts.core.config_manager import ConfigManager

REMIS_ROOT = Path(__file__).resolve().parents[1]
REAL_CONFIG_DIR = str(REMIS_ROOT / "data" / "config")

# base_handler.py:312-315 / :566-571 / :351-354 实际传入的 format 参数集合。
BATCH_KWARGS = {"source_lang_name": "English", "target_lang_name": "简体中文"}
SINGLE_KWARGS = {
    "mod_name": "Demo Mod",
    "task_description": "ship description",
    **BATCH_KWARGS,
}
FORMAT_KWARGS = {"chunk_size": 3, "numbered_list": "1. Welcome aboard the <ship>.\n"}


class TestEndlessSkyTemplatesExistAndParse:
    def test_templates_exist_on_prompts_module(self):
        assert isinstance(prompts.ENDLESS_SKY_PROMPT_TEMPLATE, str)
        assert isinstance(prompts.ENDLESS_SKY_SINGLE_PROMPT_TEMPLATE, str)
        assert isinstance(prompts.ENDLESS_SKY_FORMAT_PROMPT, str)

    def test_templates_format_cleanly_with_handler_kwargs(self):
        """用 base_handler 实际传入的 kwargs 渲染；任何多余的花括号都会 KeyError。"""
        batch = prompts.ENDLESS_SKY_PROMPT_TEMPLATE.format(**BATCH_KWARGS)
        single = prompts.ENDLESS_SKY_SINGLE_PROMPT_TEMPLATE.format(**SINGLE_KWARGS)
        fmt = prompts.ENDLESS_SKY_FORMAT_PROMPT.format(**FORMAT_KWARGS)

        assert "English" in batch and "简体中文" in batch
        assert "Demo Mod" in single
        assert "3" in fmt and "<ship>" in fmt

    def test_escaped_token_examples_survive_format(self):
        """花括号示例 {{shields}} 渲染后必须是单层 {shields}，与 ES 词法一致。"""
        fmt = prompts.ENDLESS_SKY_FORMAT_PROMPT.format(**FORMAT_KWARGS)
        assert "{shields}" in fmt
        assert "${phrase}" in fmt
        assert "&[condition]" in fmt


class TestEndlessSkyTemplateContent:
    def test_es_data_format_and_field_roles_documented(self):
        batch = prompts.ENDLESS_SKY_PROMPT_TEMPLATE
        assert "Endless Sky" in batch
        # 数据格式与字段角色：缩进数据树、节点键、只有文本 token 可译。
        assert ".txt" in batch and "indentation" in batch.lower()
        for key in ("ship", "planet", "outfit", "government"):
            assert key in batch
        assert "never translated" in batch

    def test_full_source_visibility_principle(self):
        fmt = prompts.ENDLESS_SKY_FORMAT_PROMPT
        assert "fully visible" in fmt
        assert "masked" in fmt  # 原文完整可见，无遮罩/缩写

    def test_protected_token_family_listed_with_multiset_rule(self):
        # 用渲染后的有效文本检查：${{phrase}} 等转义在 format 后还原为 ${phrase}。
        fmt = prompts.ENDLESS_SKY_FORMAT_PROMPT.format(chunk_size=1, numbered_list="")
        for token in ("<ship>", "${phrase}", "&[condition]", "%s"):
            assert token in fmt
        assert "multiset" in fmt
        # 多重集一致：数量不变、不得新增，顺序可随中文语序调整。
        assert "same number of times" in fmt
        assert "no token is added" in fmt
        assert "reposition" in fmt

    def test_quote_and_escape_rules(self):
        fmt = prompts.ENDLESS_SKY_FORMAT_PROMPT
        # 同一值不能混用两种 ES 引号字符；不能有裸换行。
        assert "both Endless Sky quote characters" in fmt
        assert "raw newline" in fmt

    def test_glossary_directive(self):
        fmt = prompts.ENDLESS_SKY_FORMAT_PROMPT
        assert "glossary" in fmt
        assert "MUST use" in fmt

    def test_output_contract(self):
        fmt = prompts.ENDLESS_SKY_FORMAT_PROMPT
        assert "JSON array" in fmt
        assert "{chunk_size}" in fmt
        assert "ONLY the translated value" in fmt

    def test_empty_word_slot_rule(self):
        fmt = prompts.ENDLESS_SKY_FORMAT_PROMPT
        assert "empty" in fmt and "word slot" in fmt
        # 空源值返回空串；非空源值不得返回空串。
        assert "Never invent placeholder text for a blank slot" in fmt
        assert "never return an empty string for a non-empty source" in fmt


def _profiles_by_id(manager):
    """应用侧消费方式：config_manager 以 JSON 顶层键为 dict 键（config_manager.py:62-64），
    再由 app_settings.py:297 按 id 字段建 by-id 映射。"""
    return {p["id"]: p for p in manager.game_profiles.values()}


def _profile(manager, game_id):
    profile = _profiles_by_id(manager).get(game_id)
    assert profile is not None, f"profile {game_id} missing from game_profiles.json"
    return profile


class TestConfigManagerResolution:

    def test_endless_sky_resolves_to_new_templates(self):
        manager = ConfigManager(REAL_CONFIG_DIR)
        profile = _profile(manager, "endless_sky")
        assert profile["prompt_preset"] == "ENDLESS_SKY"
        assert profile["prompt_template"] is prompts.ENDLESS_SKY_PROMPT_TEMPLATE
        assert profile["single_prompt_template"] is (
            prompts.ENDLESS_SKY_SINGLE_PROMPT_TEMPLATE
        )
        assert profile["format_prompt"] is prompts.ENDLESS_SKY_FORMAT_PROMPT

    def test_endless_sky_templates_differ_from_victoria3(self):
        manager = ConfigManager(REAL_CONFIG_DIR)
        profile = _profile(manager, "endless_sky")
        assert profile["prompt_template"] != prompts.VICTORIA3_PROMPT_TEMPLATE
        assert profile["single_prompt_template"] != (
            prompts.VICTORIA3_SINGLE_PROMPT_TEMPLATE
        )
        assert profile["format_prompt"] != prompts.VICTORIA3_FORMAT_PROMPT


class TestExistingPresetsUnchanged:
    def test_project_zomboid_templates_still_resolve(self):
        manager = ConfigManager(REAL_CONFIG_DIR)
        profile = _profile(manager, "project_zomboid")
        assert profile["prompt_template"] is prompts.PROJECT_ZOMBOID_PROMPT_TEMPLATE
        assert profile["single_prompt_template"] is (
            prompts.PROJECT_ZOMBOID_SINGLE_PROMPT_TEMPLATE
        )
        assert profile["format_prompt"] is prompts.PROJECT_ZOMBOID_FORMAT_PROMPT
        # 既有关键指令仍在。
        fmt = profile["format_prompt"]
        assert "percent substitution" in fmt
        assert "intentional line break" in fmt

    def test_rimworld_templates_still_resolve(self):
        manager = ConfigManager(REAL_CONFIG_DIR)
        profile = _profile(manager, "rimworld")
        assert profile["prompt_template"] is prompts.RIMWORLD_PROMPT_TEMPLATE
        assert profile["single_prompt_template"] is (
            prompts.RIMWORLD_SINGLE_PROMPT_TEMPLATE
        )
        assert profile["format_prompt"] is prompts.RIMWORLD_FORMAT_PROMPT
        fmt = profile["format_prompt"]
        assert "brace substitutions" in fmt
        assert "defNames" in fmt

    def test_unknown_preset_still_falls_back_to_victoria3(self):
        """getattr 默认回退语义未被本次改动改变。"""
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            with open(Path(tmp) / "game_profiles.json", "w", encoding="utf-8") as f:
                json.dump({"1": {"id": "fake", "name": "Fake",
                                 "prompt_preset": "NOT_A_REAL_PRESET"}}, f)
            manager = ConfigManager(tmp)
            profile = _profile(manager, "fake")
            assert profile["prompt_template"] == prompts.VICTORIA3_PROMPT_TEMPLATE
            assert profile["single_prompt_template"] == (
                prompts.VICTORIA3_SINGLE_PROMPT_TEMPLATE
            )
            assert profile["format_prompt"] == prompts.VICTORIA3_FORMAT_PROMPT
