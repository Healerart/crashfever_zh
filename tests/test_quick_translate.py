from __future__ import annotations

import pytest

from cf_translate import tasks
from cf_translate.prompt_registry import validate_prompt

TEXT = "カグツチが現れた。\nボムを落とす。\n\n[player_name]のターン開始。"


def test_quick_prompt_registered_and_valid(project_root):
    result = validate_prompt("translation_quick", root=project_root)
    assert result["ok"], result["errors"]
    assert result["missing"] == []
    assert result["unknown"] == []
    assert set(result["placeholders"]) == {"style_guide", "terms", "text"}


def test_quick_translate_keeps_text_whole(project_root):
    result = tasks.quick_translate(TEXT, root=project_root)
    assert result["ok"] is True
    assert result["prompt_key"] == "translation_quick"
    # 不切句：完整原文原样返回，换行与空行都不动
    assert result["text"] == TEXT
    assert result["char_count"] == len(TEXT)
    # 原文整段进入提示词，不是逐句 JSON
    assert TEXT in result["prompt"]
    assert "unit_id" not in result["prompt"]
    # 命中术语同时出现在结构化行与提示词里
    assert any(row["target"] == "迦具土" for row in result["terms"])
    assert "迦具土" in result["terms_text"]
    assert "迦具土" in result["prompt"]
    for name in ("style_guide", "terms", "text"):
        assert "{" + name + "}" not in result["prompt"]


def test_quick_translate_rejects_empty_text(project_root):
    with pytest.raises(ValueError):
        tasks.quick_translate("   \n  ", root=project_root)