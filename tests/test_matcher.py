from __future__ import annotations

import pytest

from cf_translate.matcher import Matcher, format_constraints


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ハートパネル", "ハートパネル"),
        ("プロテクトブレイク", "プロテクトブレイク"),
        ("フィーバータイム", "フィーバータイム"),
        ("マルチチェイン", "マルチチェイン"),
        ("ダメージパネルブレイク", "ダメージパネルブレイク"),
    ],
)
def test_atomic_katakana_terms_match_exactly(matcher: Matcher, text: str, expected: str) -> None:
    matches = matcher.match(text)
    assert [item["src"] for item in matches] == [expected]
    assert matches[0]["start"] == 0
    assert matches[0]["end"] == len(text)


def test_unsplit_token_can_be_fully_segmented(matcher: Matcher) -> None:
    matches = matcher.match("ボムドロップ大")
    assert [item["src"] for item in matches] == ["ボム", "ドロップ"]
    assert matches[0]["start"] == 0 and matches[0]["end"] == 2
    assert matches[1]["start"] == 2 and matches[1]["end"] == 6


def test_unsplit_complex_token_can_be_fully_segmented(matcher: Matcher) -> None:
    matches = matcher.match("ダメパネブレイク")
    assert [item["src"] for item in matches] == ["ダメパネ", "ブレイク"]


def test_card_title_and_honorific_only_match_core_name(matcher: Matcher) -> None:
    title = matcher.match("秀雅の郁香者 ケーター")
    assert [item["surface"] for item in title] == ["ケーター"]
    honorific = matcher.match("ケーター卿")
    assert [item["surface"] for item in honorific] == ["ケーター"]
    assert all("卿" not in item["surface"] for item in honorific)


def test_color_or_attribute_prefix_does_not_overmatch(matcher: Matcher) -> None:
    red = matcher.match("赤ボム")
    assert [item["surface"] for item in red] == ["ボム"]
    yellow = matcher.match("黄のヌルポン")
    assert [item["surface"] for item in yellow] == ["ヌルポン"]


def test_mid_dot_and_long_vowel_variants(matcher: Matcher) -> None:
    dotted = matcher.match("ハート・パネル")
    assert dotted and dotted[0]["src"] == "ハートパネル"
    long_vowel = matcher.match("フィーバタイム")
    assert long_vowel and long_vowel[0]["src"] == "フィーバータイム"


def test_half_matches_inside_unsegmentable_tokens_are_blocked(matcher: Matcher) -> None:
    assert not any(item["src"] == "ラー" for item in matcher.match("ハイドミラージュ"))
    assert not any(item["src"] == "ユニ" for item in matcher.match("ユニット"))


def test_short_long_vowel_names_do_not_split_longer_katakana() -> None:
    """リー/ムー/トール 这类短名不能靠省略「ー」去命中别的片假名词。

    回归用例：リトルフレイム 曾被拆成 リ(リー) + トル(トール) + フレイ + ム(ムー)。
    """
    matcher = Matcher(
        characters=[
            {"canonical": "リー", "target": "李", "aliases": []},
            {"canonical": "トール", "target": "索尔", "aliases": []},
            {"canonical": "フレイ", "target": "弗雷", "aliases": []},
            {"canonical": "ムー", "target": "姆", "aliases": []},
        ],
        terms=[],
    )
    assert matcher.match("リトルフレイム") == []
    assert [item["src"] for item in matcher.match("ムー")] == ["ムー"]
    assert [item["src"] for item in matcher.match("トール")] == ["トール"]
    assert [item["src"] for item in matcher.match("リー")] == ["リー"]
    assert [item["src"] for item in matcher.match("フレイ")] == ["フレイ"]


def test_alias_carries_related_character_without_self_reference(matcher: Matcher) -> None:
    matched = matcher.match("ケータ")
    assert matched[0]["kind"] == "alias"
    constraints = format_constraints(matched)
    assert "关联角色：ケーター（凯特）" in constraints
    assert "仅用于对齐人物设定/性别/口吻，不改变本词译名" in constraints

    canonical = matcher.match("ケーター")
    canonical_text = format_constraints(canonical)
    assert "关联角色" not in canonical_text


def test_alias_containing_canonical_does_not_repeat_related_character() -> None:
    fake = {
        "src": "ケーター卿",
        "target": "凯特阁下",
        "kind": "alias",
        "canonical": "ケーター",
        "character_target": "凯特",
        "related_character": "ケーター",
        "ambiguous": False,
    }
    assert "关联角色" not in format_constraints([fake])


def test_ambiguous_marker_and_disambiguation() -> None:
    matcher = Matcher(
        characters=[],
        terms=[
            {
                "src": "ボム",
                "target": "爆弹",
                "domain": "机制",
                "ambiguous": True,
                "ambiguous_reason": "盘面语境译爆弹珠",
            }
        ],
    )
    text = matcher.format_constraints(matcher.match("ボム"))
    assert "多义" in text
    assert "盘面语境译爆弹珠" in text


def _alias_matcher(character_target: str) -> Matcher:
    """构造一个「本名 + 别称」的最小匹配器。"""
    return Matcher(
        characters=[
            {
                "canonical": "ギルガメッシュ",
                "target": character_target,
                "aliases": [{"src": "ギル", "target": "吉尔", "kind": "简称"}],
                "status": "approved",
                "contexts": [],
            }
        ],
        terms=[],
    )


def test_alias_omits_duplicate_name_when_character_has_no_target() -> None:
    """本名没有译名时，关联角色不该输出「ギルガメッシュ（ギルガメッシュ）」这种重复。"""
    text = format_constraints(_alias_matcher("").match("ギルが来た"))
    assert "关联角色：ギルガメッシュ（仅用于" in text
    assert "ギルガメッシュ（ギルガメッシュ）" not in text


def test_alias_omits_duplicate_name_when_target_equals_canonical() -> None:
    """本名译名与原文相同时同样不加括号。"""
    text = format_constraints(_alias_matcher("ギルガメッシュ").match("ギルが来た"))
    assert "ギルガメッシュ（ギルガメッシュ）" not in text


def test_alias_keeps_target_when_character_has_one() -> None:
    """本名有译名时括号照常输出，供模型对齐人物设定。"""
    text = format_constraints(_alias_matcher("吉尔伽美什").match("ギルが来た"))
    assert "关联角色：ギルガメッシュ（吉尔伽美什）" in text
