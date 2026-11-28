from __future__ import annotations

from cf_translate.matcher import Matcher
from cf_translate.qa import check_translation


def test_term_missing_detected(matcher: Matcher) -> None:
    result = check_translation("ハートパネル", "面板", matcher)
    assert result["passed"] is False
    codes = {item["code"] for item in result["warnings"]}
    assert "term_missing" in codes


def test_connector_missing_detected(matcher: Matcher) -> None:
    result = check_translation("ボム+ハートパネル&ドロップ/ブレイク", "炸弹心之面板掉落破坏", matcher)
    assert {item["code"] for item in result["warnings"]} >= {"connector_missing"}
    missing = [w for w in result["warnings"] if w["code"] == "connector_missing"]
    assert {w["connector"] for w in missing} == {"+", "&", "/"}


def test_size_marker_missing_detected(matcher: Matcher) -> None:
    result = check_translation("ダメージパネルブレイク(大)", "伤害面板破坏", matcher)
    assert "size_marker_missing" in {item["code"] for item in result["warnings"]}


def test_variable_missing_detected(matcher: Matcher) -> None:
    result = check_translation("ボムで{0}ダメージ、残り%s", "炸弹造成伤害", matcher)
    codes = {item["code"] for item in result["warnings"]}
    assert "placeholder_missing" in codes
    assert {w["placeholder"] for w in result["warnings"] if w["code"] == "placeholder_missing"} == {"{0}", "%s"}


def test_number_missing_detected(matcher: Matcher) -> None:
    result = check_translation("攻撃力50%UP、3ターン", "攻击力提升、持续回合", matcher)
    codes = {item["code"] for item in result["warnings"]}
    assert "number_mismatch" in codes


def test_invented_first_person_detected(matcher: Matcher) -> None:
    """原文没有第一人称，译文凭空出现「我」→ 报警。"""
    result = check_translation("ボムをドロップ", "我掉落炸弹", matcher)
    assert "invented_first_person" in {item["code"] for item in result["warnings"]}


def test_first_person_from_source_is_allowed(matcher: Matcher) -> None:
    """原文本身有第一人称（剧情台词）→ 译文保留「我」不报警。"""
    result = check_translation("私は行く", "我要走了", matcher)
    assert "invented_first_person" not in {item["code"] for item in result["warnings"]}


def test_valid_translation_passes(matcher: Matcher) -> None:
    result = check_translation(
        "ボム+ハートパネル(大)で{0}ダメージ、50%UP",
        "炸弹+心之面板(大)造成{0}伤害，提升50%",
        matcher,
    )
    assert result["passed"] is True
    assert result["warnings"] == []
