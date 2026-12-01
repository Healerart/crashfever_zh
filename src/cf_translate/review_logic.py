"""草稿层共用的唯一性校验。

新提炼候选（``data/staging/batches``）与历史词库镜像
（``data/staging/release-draft.json``）虽然存储分开，但都必须遵守同一约束：
同一分类下 ``src`` 唯一。这里把键提取与重复查找集中到一处，避免两条写路径
各自实现一套校验。
"""

from __future__ import annotations

from typing import Any, Iterable

from .schema import clean_text


def row_category(row: dict[str, Any]) -> str:
    """草稿行的分类：批次候选用 ``category``，历史词条用 ``domain``。"""
    return clean_text(row.get("category") or row.get("domain"))


def row_src(row: dict[str, Any]) -> str:
    """草稿行的原文：角色用 ``canonical``，术语用 ``src``。"""
    return clean_text(row.get("canonical") or row.get("src"))


def find_duplicate(
    rows: Iterable[dict[str, Any]],
    category: str,
    src: str,
    *,
    exclude: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """返回同分类、同原文的既有行；``exclude`` 是正在编辑的当前行。"""
    wanted_category = clean_text(category)
    wanted_src = clean_text(src)
    for row in rows:
        if row is exclude:
            continue
        if row_category(row) == wanted_category and row_src(row) == wanted_src:
            return row
    return None


def ensure_unique(
    rows: Iterable[dict[str, Any]],
    category: str,
    src: str,
    *,
    exclude: dict[str, Any] | None = None,
) -> None:
    """同分类下原文重复时抛出 ``ValueError``。"""
    if find_duplicate(rows, category, src, exclude=exclude) is not None:
        raise ValueError(f"原文已存在：{clean_text(src)}")