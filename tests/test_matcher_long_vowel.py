from __future__ import annotations

from cf_translate.matcher import Matcher, normalize_term_key


def _matcher() -> Matcher:
    return Matcher(
        characters=[
            {"canonical": "ルル", "target": "露露", "status": "approved"},
            {"canonical": "ケータ", "target": "小凯", "status": "approved"},
        ],
        terms=[{"src": "ルール", "target": "规则", "domain": "机制", "status": "approved"}],
    )


def test_long_vowel_is_not_optional_in_key() -> None:
    assert normalize_term_key("ルール") != normalize_term_key("ルル")
    assert normalize_term_key("ケーター") != normalize_term_key("ケータ")


def test_rule_is_not_cut_by_lulu() -> None:
    hits = [item["src"] for item in _matcher().match("ルールを守る")]
    assert hits == ["ルール"]


def test_lulu_still_matches_standalone() -> None:
    hits = [item["src"] for item in _matcher().match("ルルが来た")]
    assert hits == ["ルル"]


def test_missing_long_vowel_does_not_match_longer_word() -> None:
    hits = [item["src"] for item in _matcher().match("ケーターが来た")]
    assert hits == []