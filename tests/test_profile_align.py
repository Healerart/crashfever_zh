"""档案录入时的角色名对齐。

模型偶尔把 characters[].name、relations 的方括号实体写成中文译名。
这些字段后续要跟术语表和本组原文匹配，写成译名会导致角色被裁掉。
录入时用术语表反查回原文名，但必须校验原文里确实出现该写法。
"""

from __future__ import annotations

from cf_translate.profile_align import (
    align_profile_names,
    build_reverse_index,
    collect_source_text,
)

RELEASE = {
    "characters": [
        {"canonical": "イーディス", "target": "伊迪丝", "status": "approved", "aliases": []},
        {
            "canonical": "アルセーヌ・ルパン",
            "target": "亚森罗宾",
            "status": "approved",
            "aliases": [{"src": "ルパン", "target": "罗宾"}],
        },
        {"canonical": "ハーヴェイ", "target": "哈惟", "status": "approved", "aliases": []},
    ],
    "terms": [
        {"src": "クリプト・ゲート", "target": "密码之门", "status": "approved"},
    ],
}


def _profile() -> dict:
    return {
        "story_theme": "测试",
        "narrative_focus": "伊迪丝认可哈惟的意志",
        "characters": [
            {"name": "伊迪丝", "identity": ["x"], "note": ["y"]},
            {"name": "ハーヴェイ", "identity": ["x"], "note": ["y"]},
        ],
        "relations": ["[伊迪丝] 与 [ハーヴェイ] 互相认可"],
    }


def test_reverse_index_maps_target_to_original() -> None:
    """译名 → 原文名，别名也收。"""
    index = build_reverse_index(RELEASE)
    assert index["伊迪丝"] == "イーディス"
    assert index["哈惟"] == "ハーヴェイ"
    assert index["亚森罗宾"] == "アルセーヌ・ルパン"
    assert index["罗宾"] == "ルパン"
    assert index["密码之门"] == "クリプト・ゲート"


def test_pending_rows_excluded_from_index() -> None:
    """未审定草稿的译名不稳定，不进反查表。"""
    release = {
        "characters": [{"canonical": "テスト", "target": "测试名", "status": "pending"}],
        "terms": [],
    }
    assert build_reverse_index(release) == {}


def test_names_aligned_to_original() -> None:
    """档案里的译名改回原文名，relations 与 focus 同步。"""
    source = "イーディス\nハーヴェイ\nイーディスが言った"
    out = align_profile_names(_profile(), source, build_reverse_index(RELEASE))
    assert [c["name"] for c in out["characters"]] == ["イーディス", "ハーヴェイ"]
    assert out["relations"] == ["[イーディス] 与 [ハーヴェイ] 互相认可"]
    assert "伊迪丝" not in out["narrative_focus"]
    assert "ハーヴェイ" in out["narrative_focus"]


def test_no_replacement_when_original_absent_from_source() -> None:
    """原文里没有该原文名 → 不替换，宁可留译名也不臆造写法。"""
    source = "全く関係のないテキスト"
    out = align_profile_names(_profile(), source, build_reverse_index(RELEASE))
    assert out["characters"][0]["name"] == "伊迪丝"
    assert "[伊迪丝]" in out["relations"][0]


def test_unknown_name_untouched() -> None:
    """反查表里没有的名字保持原样。"""
    profile = {
        "characters": [{"name": "未知角色", "identity": [], "note": []}],
        "relations": ["[未知角色] 与 [别人] 的关系"],
        "narrative_focus": "",
    }
    out = align_profile_names(profile, "イーディス", build_reverse_index(RELEASE))
    assert out["characters"][0]["name"] == "未知角色"
    assert "[未知角色]" in out["relations"][0]


def test_empty_index_returns_input() -> None:
    """没有反查表时原样返回，不做任何猜测。"""
    profile = _profile()
    out = align_profile_names(profile, "イーディス", {})
    assert [c["name"] for c in out["characters"]] == ["伊迪丝", "ハーヴェイ"]


def test_collect_source_text_joins_units() -> None:
    """整篇原文拼成一段，供「是否出现」校验。"""
    units = [{"source": "イーディス"}, {"source": "ハーヴェイ"}]
    assert collect_source_text(units) == "イーディス\nハーヴェイ"


def test_top_level_fields_aligned() -> None:
    """4 个顶层文本字段走反查。

    identity / note 不处理：它们依附在 characters[] 下，name 已是原文写法，
    父字段锚定了实体身份，正文里的称谓不影响匹配。
    """
    profile = {
        "story_theme": "适合者与伊迪丝对抗临时政府",
        "narrative_focus": "伊迪丝认可哈惟的意志",
        "narrative_arc": ["伊迪丝登场", "哈惟决意留下"],
        "characters": [
            {
                "name": "伊迪丝",
                "identity": ["受恩利尔指派"],
                "note": ["对哈惟用敬称"],
                "relations": ["与哈惟互相牵挂"],
            },
            {"name": "哈惟", "identity": [], "note": [], "relations": []},
            {"name": "恩利尔", "identity": [], "note": [], "relations": []},
        ],
        "relations": ["[伊迪丝] 与 [哈惟] 互相牵挂"],
    }
    source = "イーディス\nハーヴェイ\nエンリル"
    release = {
        "characters": [
            {"canonical": "イーディス", "target": "伊迪丝", "status": "approved", "aliases": []},
            {"canonical": "ハーヴェイ", "target": "哈惟", "status": "approved", "aliases": []},
            {"canonical": "エンリル", "target": "恩利尔", "status": "approved", "aliases": []},
        ],
        "terms": [],
    }
    out = align_profile_names(profile, source, build_reverse_index(release))

    assert out["story_theme"] == "适合者与イーディス对抗临时政府"
    assert out["narrative_focus"] == "イーディス认可ハーヴェイ的意志"
    assert out["narrative_arc"] == ["イーディス登场", "ハーヴェイ决意留下"]
    assert out["relations"] == ["[イーディス] 与 [ハーヴェイ] 互相牵挂"]

    # 子字段保持原样，靠父字段 name 锚定实体
    char = out["characters"][0]
    assert char["name"] == "イーディス"
    assert char["identity"] == ["受恩利尔指派"]
    assert char["note"] == ["对哈惟用敬称"]
    assert char["relations"] == ["与哈惟互相牵挂"]


def test_halfwidth_middle_dot_adopted_from_source() -> None:
    """术语表写全角 ・，原文写半角 ･ → 采用原文的实际写法。

    采用术语表写法会与原文不一致，后续 `name in group_text` 仍匹配不上。
    """
    release = {
        "characters": [
            {
                "canonical": "アルセーヌ・ルパン",
                "target": "亚森罗宾",
                "status": "approved",
                "aliases": [],
            }
        ],
        "terms": [],
    }
    profile = {
        "characters": [{"name": "亚森罗宾", "identity": [], "note": [], "relations": []}],
        "relations": [],
        "narrative_focus": "",
    }
    out = align_profile_names(profile, "アルセーヌ･ルパンが来た", build_reverse_index(release))
    assert out["characters"][0]["name"] == "アルセーヌ･ルパン"


def test_halfwidth_katakana_with_voiced_mark() -> None:
    """半角片假名 ｱﾙｾｰﾇ･ﾙﾊﾟﾝ 也要认出来。

    ﾊ+ﾟ 是两个字符，必须作为整体折叠，否则拼不出 パ。
    """
    release = {
        "characters": [
            {
                "canonical": "アルセーヌ・ルパン",
                "target": "亚森罗宾",
                "status": "approved",
                "aliases": [],
            }
        ],
        "terms": [],
    }
    profile = {
        "characters": [{"name": "亚森罗宾", "identity": [], "note": [], "relations": []}],
        "relations": [],
        "narrative_focus": "",
    }
    out = align_profile_names(profile, "ｱﾙｾｰﾇ･ﾙﾊﾟﾝが来た", build_reverse_index(release))
    assert out["characters"][0]["name"] == "ｱﾙｾｰﾇ･ﾙﾊﾟﾝ"


def test_longer_name_replaced_before_shorter() -> None:
    """长名优先替换，避免「亚森」先命中把「亚森罗宾」拆坏。"""
    release = {
        "characters": [
            {
                "canonical": "アルセーヌ・ルパン",
                "target": "亚森罗宾",
                "status": "approved",
                "aliases": [{"src": "ルパン", "target": "罗宾"}],
            }
        ],
        "terms": [],
    }
    profile = {
        "characters": [{"name": "亚森罗宾", "identity": [], "note": [], "relations": []}],
        "relations": [],
        "narrative_focus": "亚森罗宾与罗宾",
    }
    out = align_profile_names(profile, "アルセーヌ・ルパン\nルパン", build_reverse_index(release))
    # 全名先被替换，剩下独立的「罗宾」再替换为 ルパン
    assert "アルセーヌ・ルパン" in out["narrative_focus"]
