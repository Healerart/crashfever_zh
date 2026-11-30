from __future__ import annotations

from cf_translate.matcher import Matcher
from cf_translate.qa import check_translation


def _matcher() -> Matcher:
    return Matcher(characters=[], terms=[])


def test_player_name_placeholder_must_be_preserved() -> None:
    source = "[player_name]さん、こんにちは"
    ok = check_translation(source, "[player_name]你好", _matcher())
    assert not [w for w in ok["warnings"] if w["code"] == "placeholder_missing"]
    assert ok["passed"] is True

    bad = check_translation(source, "[玩家名]你好", _matcher())
    missing = [w for w in bad["warnings"] if w["code"] == "placeholder_missing"]
    assert missing and missing[0]["placeholder"] == "[player_name]"
    assert bad["passed"] is False
