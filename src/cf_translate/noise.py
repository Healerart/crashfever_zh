"""术语提炼噪音门禁（只保留结构判定）。

**这里不做词表匹配、不做前缀/后缀模式判断**——任何需要穷举的判断都不可能穷举完
（颜色有 `赤/青/黄/イエロー/レッド/雷の/炎の…`，通用词有几百个，敬称后缀会误伤
`アーちゃん`），漏掉的比拦住的多，反而给调用方「已过滤」的错觉。

只保留两条纯结构规则：

1. ``src`` 为空；
2. 非角色词挂了 ``related``（关联角色只对角色有意义）。

其余全部交给 ``rules/term_extraction.md`` §三：模型按「能否由已收录词 + 通用词
拼出译名」判断，人工在审定页复核。
"""

from __future__ import annotations

from typing import Any, Iterable


def noise_reason(
    candidate: dict[str, Any],
    characters: Iterable[dict[str, Any]] | None = None,
    terms: Iterable[dict[str, Any]] | None = None,
    extra_characters: Iterable[str] | None = None,
) -> str:
    """返回命中的噪音原因；空字符串表示保留。"""
    src = str(candidate.get("src") or "").strip()
    if not src:
        return "空词条"
    category = str(candidate.get("category") or "").strip()
    related = [str(item).strip() for item in candidate.get("related") or [] if str(item).strip()]
    if category and category != "角色" and related:
        return "非角色词不得关联角色"
    return ""


def filter_candidates(
    items: Iterable[dict[str, Any]],
    characters: Iterable[dict[str, Any]] | None = None,
    terms: Iterable[dict[str, Any]] | None = None,
    extra_characters: Iterable[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """返回 ``(保留项, 被剔除项)``，被剔除项带 ``noise_reason``。"""
    kept: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for item in items:
        reason = noise_reason(item, characters, terms, extra_characters)
        if reason:
            rejected.append({**item, "noise_reason": reason})
        else:
            kept.append(item)
    return kept, rejected
