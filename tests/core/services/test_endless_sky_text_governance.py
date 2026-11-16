"""Unit tests for the ES output-governance text rules (endless_sky_text_governance).

The rules are pure functions over (model reply, source value); the job service
tests cover them end-to-end, these pin the individual decisions — including the
corpus convention they were derived from (dialogue keeps exactly one pair of
Chinese quotation marks).
"""
from scripts.core.services.endless_sky_text_governance import (
    ends_its_own_quotation,
    normalize_translation,
    source_quote_wrapper,
    strip_edge_marks,
)


def test_source_quote_wrapper_ignores_edge_whitespace():
    # The common ES shape: tab-indented dialogue whose value is a quotation.
    assert source_quote_wrapper('\t"Hail, captain!"') == ('"', '"')
    assert source_quote_wrapper('“致意。”') == ("\u201c", "\u201d")
    # Not quote-wrapped: an unbalanced value, a plain sentence, an empty value.
    assert source_quote_wrapper('\t"Well, what now?\'') is None
    assert source_quote_wrapper("Fly to <destination>.") is None
    assert source_quote_wrapper("") is None
    assert source_quote_wrapper('"') is None


def test_ends_its_own_quotation_only_when_closed_without_opening():
    pair = ('"', '"')
    assert ends_its_own_quotation('她解释道：“大约一千年前。”', pair) is True
    # One quotation that contains inner quotes still needs its outer pair.
    assert ends_its_own_quotation('“A，”她说。“B。”', pair) is False
    assert ends_its_own_quotation('“遗憾。她说。', pair) is False
    assert ends_its_own_quotation('致意，船长！', pair) is False


def test_strip_edge_marks_keeps_inner_spacing():
    pair = ('"', '"')
    assert strip_edge_marks('“ <last> 舰长。”', pair) == ' <last> 舰长。'
    assert strip_edge_marks('"\t你好"', pair) == '\t你好'
    assert strip_edge_marks('没有引号', pair) == '没有引号'


def test_normalize_translation_quote_contract():
    source = '\t"Hail, captain!"'
    # Model reply already carries the Chinese pair → unchanged.
    assert normalize_translation('“致意，船长！”', source) == '\t“致意，船长！”'
    # Plain reply → the source's quotation is restored.
    assert normalize_translation('致意，船长！', source) == '\t“致意，船长！”'
    # Any reply wrapper style is normalised to the corpus convention.
    assert normalize_translation('「致意，船长！」', source) == '\t“致意，船长！”'
    assert normalize_translation('"致意，船长！"', source) == '\t“致意，船长！”'
    assert normalize_translation('`致意，船长！`', source) == '\t“致意，船长！”'
    # Unbalanced reply → exactly one pair survives.
    assert normalize_translation('“致意，船长！', source) == '\t“致意，船长！”'
    # Non-quoted source → the reply wrapper is still treated as noise.
    assert normalize_translation('“入门”', 'Intro') == '入门'


def test_normalize_translation_whitespace_contract():
    # Meaningful edge whitespace comes back from the source value.
    assert normalize_translation('你逃不掉的 ', 'Your attempt is futile; ') == '你逃不掉的 '
    assert normalize_translation('\t“你好。”', '\t"Hello."') == '\t“你好。”'
    # No source whitespace → the reply's own padding is trimmed.
    assert normalize_translation('  入门  ', 'Intro') == '入门'
    # Whitespace-only replies never produce a bare wrapper.
    assert normalize_translation('   ', '\t"Hello."') == ''
    assert normalize_translation('“”', '\t"Hello."') == ''
