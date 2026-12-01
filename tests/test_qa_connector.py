from __future__ import annotations

from cf_translate.matcher import Matcher
from cf_translate.qa import check_translation


def _matcher() -> Matcher:
    return Matcher(
        characters=[
            {"canonical": "Usagi-chan", "target": "兔酱", "status": "approved"},
            {"canonical": "麒麟-Linked", "target": "麒麟-Linked", "status": "approved"},
        ],
        terms=[
            {"src": "攻撃力", "target": "攻击力", "domain": "机制", "status": "approved"},
            {"src": "防御力", "target": "防御力", "domain": "机制", "status": "approved"},
        ],
    )


def test_hyphen_inside_character_name_is_not_a_connector() -> None:
    result = check_translation("Usagi-chanが来た", "兔酱来了", _matcher())
    codes = [item["code"] for item in result["warnings"]]
    assert "connector_missing" not in codes
    assert result["passed"] is True


def test_hyphen_between_effects_is_still_checked() -> None:
    result = check_translation("攻撃力UP-防御力DOWN", "攻击力提升、防御力下降", _matcher())
    missing = [item for item in result["warnings"] if item["code"] == "connector_missing"]
    assert missing and missing[0]["connector"] == "-"
    assert result["passed"] is False