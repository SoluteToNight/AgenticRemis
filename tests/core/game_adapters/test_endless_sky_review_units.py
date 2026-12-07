from pathlib import Path

from scripts.core.game_adapters.endless_sky import EndlessSkyAdapter
from scripts.core.game_adapters.endless_sky_review_units import build_review_units
from tests.core.game_adapters.test_endless_sky import HAILS_PHRASE, SUBSTITUTIONS_BLOCK, MISSION_BLOCK


def units(text, target=None):
    adapter = EndlessSkyAdapter()
    path = Path("fixture.txt")
    options = {"relative_path": "fixture.txt"}
    return build_review_units(adapter.parse_text(text, path, options),
                              adapter.parse_text(target or text, path, options))


def test_complete_description_and_spaceport_members_are_not_windowed():
    text = 'planet "Place"\n' + ''.join(f'\tdescription "paragraph {index}"\n' for index in range(12))
    text += '\tspaceport "first port paragraph"\n\t\t"second port paragraph"\n'
    built = units(text)
    description = next(item for item in built["units"] if item["kind"] == "description")
    port = next(item for item in built["units"] if item["kind"] == "spaceport")
    assert description["member_count"] == 12
    assert description["members"][0]["source"] == "paragraph 0"
    assert description["members"][-1]["source"] == "paragraph 11"
    assert description["truncated"] is False
    assert port["member_count"] == 2
    assert len(built["contexts"]) == 1


def test_phrase_context_contains_weights_replacements_and_all_members():
    built = units(HAILS_PHRASE)
    assert len(built["units"]) == 1
    phrase = built["units"][0]
    assert phrase["kind"] == "phrase"
    assert phrase["member_count"] == 3
    context = built["contexts"][phrase["context_artifacts"][0]]
    literals = [token.get("literal") for node in context["source_topology"] for token in node["tokens"]]
    assert "replace" in literals and "a e" in literals and "an e" in literals
    changed = units(HAILS_PHRASE.replace('"a e" "an e"', '"a e" "another e"'))
    assert changed["units"][0]["baseline"] != phrase["baseline"]


def test_substitutions_keep_order_conditions_and_duplicate_keys():
    built = units(SUBSTITUTIONS_BLOCK)
    assert len(built["units"]) == 1
    unit = built["units"][0]
    assert unit["kind"] == "substitutions" and unit["member_count"] == 2
    assert len({item["key"] for item in unit["members"]}) == 2
    context = built["contexts"][unit["context_artifacts"][0]]
    assert any(token.get("literal") == "start: syndicate"
               for node in context["source_topology"] for token in node["tokens"])


def test_mission_conversation_is_separate_from_unrelated_fields():
    built = units(MISSION_BLOCK)
    assert any(item["kind"] == "conversation" for item in built["units"])
    assert any(item["kind"] == "text" for item in built["units"])
    keys = [member["key"] for item in built["units"] for member in item["members"]]
    assert len(keys) == len(set(keys))
    assert len(built["contexts"]) == 1
