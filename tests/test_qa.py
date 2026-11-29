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


def test_first_person_is_not_qa_checked(matcher: Matcher) -> None:
    """第一人称不由 QA 校验。

    日文对话省略主语时中文必须补出来才通顺（「迂闊だった」→「是我疏忽了」），
    硬判会误伤正常译法；而且中文第一人称远不止「我 / 我们 / 咱们」，
    正则拦不住，绕过成本极低。改由 rules/translation.md 的文体约束把关。
    """
    for source, translation in (
        ("ボムをドロップ", "我掉落炸弹"),      # 技能文案里出现「我」也不报
        ("迂闊だった…", "是我疏忽了……"),      # 省略主语后补出「我」
        ("いやルパンさん…", "不，罗宾先生……"),
    ):
        result = check_translation(source, translation, matcher)
        codes = {item["code"] for item in result["warnings"]}
        assert "invented_first_person" not in codes


def test_valid_translation_passes(matcher: Matcher) -> None:
    result = check_translation(
        "ボム+ハートパネル(大)で{0}ダメージ、50%UP",
        "炸弹+心之面板(大)造成{0}伤害，提升50%",
        matcher,
    )
    assert result["passed"] is True
    assert result["warnings"] == []
