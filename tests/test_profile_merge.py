"""剧情档案增量合并：多分析块滚动累积时的条目级规则。"""

from __future__ import annotations

from cf_translate.profile import empty_profile, format_known_profile, merge_profiles


def test_theme_keeps_base_when_delta_is_contained() -> None:
    base = merge_profiles(empty_profile(), {"story_theme": "ALICE 世界秩序重建"})
    merged = merge_profiles(base, {"story_theme": "秩序重建"})
    assert merged["story_theme"] == "ALICE 世界秩序重建"


def test_theme_labels_real_evolution() -> None:
    base = merge_profiles(empty_profile(), {"story_theme": "第1层秩序重建"})
    merged = merge_profiles(base, {"story_theme": "第3层陷入混沌"})
    assert "【宏观背景演进】" in merged["story_theme"]
    assert merged["story_theme"].startswith("第1层秩序重建")


def test_focus_takes_latest_but_arc_accumulates() -> None:
    profile = empty_profile()
    for index in range(1, 5):
        profile = merge_profiles(profile, {"narrative_focus": f"第{index}块焦点"})
    assert profile["narrative_focus"] == "第4块焦点"
    assert profile["narrative_arc"] == [
        "第1块焦点", "第2块焦点", "第3块焦点", "第4块焦点"
    ]


def test_arc_dedupes_identical_focus() -> None:
    profile = merge_profiles(empty_profile(), {"narrative_focus": "同一段剧情"})
    profile = merge_profiles(profile, {"narrative_focus": "同一段剧情"})
    assert profile["narrative_arc"] == ["同一段剧情"]


def test_character_shorthand_does_not_overwrite_richer_identity() -> None:
    profile = merge_profiles(empty_profile(), {
        "characters": [{
            "name": "アキラ",
            "identity": ["曾任档案库技术管理员 ➔ 现受评议会派遣担任调查小队队长"],
            "note": ["自称 俺"],
        }],
    })
    merged = merge_profiles(profile, {
        "characters": [{"name": "アキラ", "identity": ["调查小队队长"], "note": []}],
    })
    identity = merged["characters"][0]["identity"]
    assert len(identity) == 1, "简写不该追加成第二条"
    assert "曾任档案库技术管理员" in identity[0], "首条更完整的描述不能被覆盖"
    assert merged["characters"][0]["note"] == ["自称 俺"]


def test_character_superset_upgrades_in_place() -> None:
    profile = merge_profiles(empty_profile(), {
        "characters": [{"name": "ミナ", "identity": ["技术干员"]}],
    })
    merged = merge_profiles(profile, {
        "characters": [{"name": "ミナ", "identity": ["技术干员，负责解析异常日志与系统破译"]}],
    })
    identity = merged["characters"][0]["identity"]
    assert identity == ["技术干员，负责解析异常日志与系统破译"]


def test_character_name_key_normalizes_brackets_and_spaces() -> None:
    profile = merge_profiles(empty_profile(), {
        "characters": [{"name": "アキラ", "identity": ["队长"]}],
    })
    merged = merge_profiles(profile, {
        "characters": [{"name": "[アキラ] ", "identity": ["统筹现场"]}],
    })
    assert len(merged["characters"]) == 1
    assert merged["characters"][0]["identity"] == ["队长", "统筹现场"]


def test_relations_merge_by_anchor_without_mirror_duplicates() -> None:
    profile = merge_profiles(empty_profile(), {
        "relations": ["[アキラ] 与 [ミナ] 是配合多年的搭档"],
    })
    merged = merge_profiles(profile, {
        "relations": ["[アキラ] 与 [ミナ] 是配合多年的搭档"],
    })
    assert len(merged["relations"]) == 1

    upgraded = merge_profiles(merged, {
        "relations": ["[アキラ] 与 [ミナ] 是配合多年的搭档，任务中 [ミナ] 尊称其为队长"],
    })
    assert len(upgraded["relations"]) == 1
    assert "尊称" in upgraded["relations"][0]


def test_legacy_role_speech_is_not_mapped() -> None:
    """旧版 role/speech 不再映射到 identity/note：契约只有一种写法。"""
    merged = merge_profiles(empty_profile(), {
        "characters": [{"name": "ケーター", "role": "主角", "speech": "冷淡"}],
    })
    character = merged["characters"][0]
    assert character["identity"] == []
    assert character["note"] == []


def test_invalid_relation_shell_is_dropped() -> None:
    merged = merge_profiles(empty_profile(), {
        "relations": ["对[アキラ]:", "[ミナ]", "---"],
    })
    assert merged["relations"] == []


def test_known_profile_section_lists_arrays() -> None:
    profile = merge_profiles(empty_profile(), {
        "story_theme": "秩序重建",
        "narrative_focus": "小队抵达档案库",
        "characters": [{"name": "アキラ", "identity": ["队长"], "note": ["自称 俺"]}],
        "relations": ["[アキラ] 与 [ミナ] 是搭档"],
    })
    text = format_known_profile(profile)
    assert "【前情已知设定】" in text
    assert "アキラ" in text and "自称 俺" in text and "队长" in text
    assert "[アキラ] 与 [ミナ] 是搭档" in text


def test_profile_for_group_keeps_only_present_characters() -> None:
    from cf_translate.profile import profile_for_group

    profile = merge_profiles(empty_profile(), {
        "story_theme": "秩序重建",
        "narrative_focus": "小队抵达档案库",
        "characters": [
            {"name": "ジェリー", "identity": ["图鉴主体"], "note": []},
            {"name": "アキラ", "identity": ["档案库队长"], "note": []},
        ],
        "relations": [
            "[ジェリー] 与 [適合者] 为搭档",
            "[アキラ] 与 [適合者] 曾对峙",
        ],
    })

    trimmed = profile_for_group(profile, "ジェリーが攻撃力UP")
    assert trimmed["story_theme"] == "秩序重建"
    assert trimmed["narrative_focus"] == "小队抵达档案库"
    assert [c["name"] for c in trimmed["characters"]] == ["ジェリー"]
    assert trimmed["relations"] == ["[ジェリー] 与 [適合者] 为搭档"]
    assert "narrative_arc" not in trimmed, "全篇时间线不注入，避免剧透"


def test_profile_for_group_accepts_matcher_names() -> None:
    from cf_translate.profile import profile_for_group

    profile = merge_profiles(empty_profile(), {
        "characters": [{"name": "アキラ", "identity": ["队长"], "note": []}],
    })
    # 原文用别称书写，靠术语匹配提供的本名补齐
    trimmed = profile_for_group(profile, "隊長が指示を出した", {"アキラ"})
    assert [c["name"] for c in trimmed["characters"]] == ["アキラ"]
