from __future__ import annotations

from cf_translate.matcher import Matcher


def _matcher() -> Matcher:
    return Matcher(
        characters=[
            {"canonical": "サン", "target": "桑", "status": "approved"},
            {"canonical": "ルル", "target": "露露", "status": "approved"},
            {"canonical": "ベル", "target": "贝尔", "status": "approved"},
            {"canonical": "サンダルフォン", "target": "圣德芬", "status": "approved"},
        ],
        terms=[],
    )


def test_short_name_does_not_split_unlisted_compound() -> None:
    hits = [item["src"] for item in _matcher().match("ルルベルの歌")]
    assert "ルル" not in hits
    assert "ベル" not in hits


def test_short_name_still_matches_when_standalone() -> None:
    hits = [item["src"] for item in _matcher().match("サン、狛犬ですって")]
    assert hits == ["サン"]


def test_longer_name_wins_over_short_name_prefix() -> None:
    hits = [item["src"] for item in _matcher().match("サンダルフォンが来た")]
    assert hits == ["サンダルフォン"]