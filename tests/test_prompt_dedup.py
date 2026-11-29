"""提示词构造时的重复原文折叠。

切分与网页展示保持原样，去重只发生在提示词这一层：
组内连续重新编号，提交时按 id_map 还原真实 unit_id，再按原文铺回同名单元。
"""

from __future__ import annotations

from cf_translate.dedup import build_units_text, expand_rows, restore_ids


def _units(pairs: list[tuple[str, str]]) -> list[dict]:
    return [{"unit_id": uid, "source": src} for uid, src in pairs]


def test_numbering_is_continuous() -> None:
    """折叠后编号必须从 1 连续递增，不能出现断号。"""
    text, id_map = build_units_text(
        _units([("1", "A"), ("2", "B"), ("3", "A"), ("4", "C"), ("5", "A")])
    )
    numbers = [int(line.split("]")[0].strip("[")) for line in text.splitlines()]
    assert numbers == [1, 2, 3]
    assert list(id_map) == [1, 2, 3]


def test_id_map_points_to_first_occurrence() -> None:
    """局部编号映射到该原文首次出现的真实 unit_id。"""
    _text, id_map = build_units_text(
        _units([("7", "X"), ("9", "Y"), ("11", "X")])
    )
    assert id_map == {1: "7", 2: "9"}


def test_restore_ids_maps_local_to_real() -> None:
    """模型按局部编号回答，还原成真实 unit_id。"""
    _text, id_map = build_units_text(
        _units([("10", "A"), ("20", "B")])
    )
    rows = [{"unit_id": "1", "translation": "甲"}, {"unit_id": "2", "translation": "乙"}]
    assert restore_ids(rows, id_map) == [
        {"unit_id": "10", "translation": "甲"},
        {"unit_id": "20", "translation": "乙"},
    ]


def test_restore_ids_keeps_unknown_id() -> None:
    """不认识的编号原样保留，交给调用方处理，不静默丢弃。"""
    rows = [{"unit_id": "99", "translation": "x"}]
    assert restore_ids(rows, {1: "1"}) == [{"unit_id": "99", "translation": "x"}]


def test_duplicates_expand_to_all_units() -> None:
    """模型只译唯一行，同名单元全部铺上同一译文。"""
    units = _units([("1", "A"), ("2", "B"), ("3", "A")])
    _text, id_map = build_units_text(units)
    rows = restore_ids(
        [{"unit_id": "1", "translation": "甲"}, {"unit_id": "2", "translation": "乙"}],
        id_map,
    )
    out = expand_rows(rows, units)
    assert {row["unit_id"]: row["translation"] for row in out} == {
        "1": "甲", "2": "乙", "3": "甲",
    }


def test_similar_sources_not_folded() -> None:
    """只认整串完全相等，前缀相同也不合并。"""
    text, id_map = build_units_text(
        _units([("1", "タレス"), ("2", "タレス教授"), ("3", "タレス")])
    )
    assert len(id_map) == 2
    assert "タレス教授" in text
