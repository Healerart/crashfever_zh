from __future__ import annotations

from cf_translate.extractor import normalize_extracted_items


def test_only_character_names_require_independent_surface() -> None:
    text = (
        "5ターンの間Cパネル生成延長+\n"
        "全ユニットのスキルターンをMAX！\n"
        "ジェリーが出現"
    )
    rows = normalize_extracted_items(
        [
            {"src": "Cパネル生成延長", "tgt": "C珠生成延长", "category": "机制"},
            {"src": "SCパネル", "tgt": "SC珠", "category": "机制"},
            {"src": "ジェリー", "tgt": "杰利", "category": "角色"},
            {"src": "リー", "tgt": "莉", "category": "角色"},
        ],
        chunk_text=text,
    )
    by_src = {row["src"]: row for row in rows}

    # 机制不做独立出现校验：即使当前切块没有，也保留。
    assert not by_src["SCパネル"].get("_not_in_source")
    assert by_src["SCパネル"]["contexts"] == []
    # 角色必须独立出现：リー 不能从 ジェリー 里截出来。
    assert by_src["リー"].get("_not_in_source") is True
    assert not by_src["ジェリー"].get("_not_in_source")
    assert by_src["ジェリー"]["contexts"]
