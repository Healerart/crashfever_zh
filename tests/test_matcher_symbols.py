from __future__ import annotations

from cf_translate.matcher import Matcher, normalize_term_key


def test_symbols_are_part_of_term_identity() -> None:
    assert normalize_term_key("ア・リス") != normalize_term_key("アリス")
    assert normalize_term_key("ケ−ター") != normalize_term_key("ケーター")


def test_nfkc_still_folds_halfwidth_katakana() -> None:
    assert normalize_term_key("ｱﾙｾｰﾇ･ﾙﾊﾟﾝ") == normalize_term_key("アルセーヌ・ルパン")


def test_separator_must_exist_in_source() -> None:
    matcher = Matcher(
        characters=[],
        terms=[
            {
                "src": "ヴェーダ・アーカイブ",
                "target": "吠陀档案",
                "domain": "专名",
                "status": "approved",
            }
        ],
    )
    assert matcher.match("ヴェーダアーカイブ") == []
    assert [item["src"] for item in matcher.match("ヴェーダ・アーカイブ")] == ["ヴェーダ・アーカイブ"]