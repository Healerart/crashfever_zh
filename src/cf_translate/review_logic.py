"""草稿层共用逻辑：分类/原文键、唯一性校验、字段归一。

新提炼候选（``data/staging/batches``）与历史词库镜像
（``data/staging/release-draft.json``）存储仍分开，但编辑语义必须一致：
同一分类下 ``src`` 唯一，译名/备注/多义/状态/语境按同一套规则归一。
这里集中这些规则，避免两条写路径各自实现、逐渐分叉。
"""

from __future__ import annotations

from typing import Any, Iterable

from .schema import (
    CANDIDATE_STATUSES,
    TRANSLATION_NOTE_KEYS,
    as_string_list,
    clean_text,
    normalize_ambiguous,
    normalize_contexts,
    normalize_context_sources,
    normalize_target_dots,
    translation_note_of,
)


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
        if row is exclude or row.get("_deleted"):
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


def merge_review_fields(
    base: dict[str, Any],
    update: dict[str, Any],
    *,
    category: str,
    src: str,
    default_status: str,
) -> dict[str, Any]:
    """把一次编辑合并成统一字段，供历史镜像和批次草稿共用。

    只处理两种草稿都有的字段；``id`` / ``created_at`` / ``source_doc``
    等存储字段由调用方保留。
    """
    merged_input = {**base, **update}
    target = normalize_target_dots(
        update["target"] if "target" in update else base.get("target")
    )
    ambiguous, reason = normalize_ambiguous(merged_input)
    # 显式传空备注表示清空；只有完全没传备注字段时才沿用旧值。
    note_provided = any(key in update for key in TRANSLATION_NOTE_KEYS)
    note = translation_note_of(update) if note_provided else translation_note_of(base)
    if ambiguous:
        pass
    else:
        # 单一规范说明本质上是给翻译看的备注，不留在多义字段里。
        if reason and not note:
            note = reason
        reason = ""

    status = clean_text(update.get("status") or base.get("status") or default_status)
    if status not in CANDIDATE_STATUSES:
        raise ValueError(f"非法状态：{status}")

    if "contexts" in update:
        contexts = normalize_contexts(update.get("contexts"))
    else:
        contexts = normalize_contexts(base.get("contexts"))
    if "context_sources" in update:
        context_sources = normalize_context_sources(
            update.get("context_sources"), contexts
        )
    else:
        context_sources = normalize_context_sources(
            base.get("context_sources"), contexts
        )

    related: list[str] = []
    if category == "角色":
        raw_related = update["related"] if "related" in update else base.get("related")
        related = [
            value
            for value in as_string_list(raw_related)
            if value and value != clean_text(src)
        ]

    return {
        "target": target,
        "translation_note": note,
        "ambiguous_reason": reason,
        "status": status,
        "related": related,
        "contexts": contexts,
        "context_sources": context_sources,
    }