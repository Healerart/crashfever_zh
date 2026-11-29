"""翻译组切分粒度与「不跨分析块」约束。

原 3,500 字符上限（≈2.1k tokens）只有分析块的 1/11，切得过碎，
同一场景被拆到多组后模型拿不到完整上下文。现在按 12,000 字符上限、
8,000 目标切分，并保证组的边界不越过分析块。
"""

from __future__ import annotations

from cf_translate.grouping import (
    ANALYSIS_CHUNK_CHARS,
    GROUP_MAX_CHARS,
    GROUP_TARGET_CHARS,
    build_analysis_chunks,
    build_groups,
)


def _units(count: int, size: int, doc: str = "d") -> list[dict]:
    return [
        {"unit_id": str(i), "source": "あ" * size, "source_doc": doc}
        for i in range(count)
    ]


def test_group_limits_are_raised() -> None:
    """上限与分析块量级对齐，不再是最初的 3,500 字符。"""
    assert GROUP_MAX_CHARS == 12000
    assert GROUP_TARGET_CHARS == 8000
    assert GROUP_MAX_CHARS < ANALYSIS_CHUNK_CHARS


def test_short_document_stays_one_group() -> None:
    """短文档不硬切，整篇一组。"""
    groups = build_groups(_units(249, 16))
    assert len(groups) == 1
    assert groups[0]["unit_count"] == 249


def test_long_document_splits_evenly() -> None:
    """长文档按字符均分，各组字数接近。"""
    groups = build_groups(_units(1000, 100))
    assert len(groups) > 1
    chars = [g["char_count"] for g in groups]
    assert max(chars) <= GROUP_MAX_CHARS
    # 均分：最大与最小相差不超过一组的量级
    assert max(chars) - min(chars) <= GROUP_TARGET_CHARS


def test_groups_never_cross_analysis_chunks() -> None:
    """组边界不越过分析块，保证同组共享同一份档案上下文。"""
    units = _units(1000, 100)
    blocks = build_analysis_chunks(units)
    assert len(blocks) > 1
    block_of = {}
    for index, block in enumerate(blocks):
        for unit_id in block["unit_ids"]:
            block_of[unit_id] = index

    for group in build_groups(units):
        owners = {block_of[uid] for uid in group["unit_ids"]}
        assert len(owners) == 1, f"{group['group_id']} 跨越了分析块 {owners}"


def test_single_huge_unit_not_dropped() -> None:
    """单条超长单元也要独立成组，不能丢。"""
    units = [
        {"unit_id": "1", "source": "あ" * (GROUP_MAX_CHARS * 2), "source_doc": "d"},
        {"unit_id": "2", "source": "い", "source_doc": "d"},
    ]
    groups = build_groups(units)
    ids = [uid for g in groups for uid in g["unit_ids"]]
    assert set(ids) == {"1", "2"}
