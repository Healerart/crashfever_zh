"""文本单元均衡切分与流程规划。

* ``build_groups`` **按文件分别成组**：一个文件默认就是一组，只有单个文件过大
  （超过 ``max_chars`` 或 ``target_units``）时才在该文件内部均衡再切；
* ``plan_document_flow`` 返回分组、总字数与流程开关。

不再有「场景」概念：文体规范整篇注入，文档画像常开，审校按组数开放。
"""

from __future__ import annotations

import math
from typing import Any, Iterable


def _text_of(unit: dict[str, Any]) -> str:
    return str(unit.get("source") or unit.get("text") or "")


def _split_segment(
    units: list[dict[str, Any]],
    target_units: int,
    target_chars: int,
    max_chars: int,
) -> list[list[dict[str, Any]]]:
    """把同一文件的单元均衡切成若干段（只有超量时才会多于一段）。"""
    if not units:
        return []
    lengths = [len(_text_of(unit)) for unit in units]
    total_chars = sum(lengths)
    count = max(
        1,
        math.ceil(len(units) / target_units),
        math.ceil(total_chars / max(target_chars, 1)),
        math.ceil(total_chars / max(max_chars, 1)),
    )
    count = min(count, len(units))
    if count <= 1:
        return [units]
    ideal_chars = total_chars / count

    chunks: list[list[dict[str, Any]]] = []
    start = 0
    for chunk_index in range(count):
        remaining = count - chunk_index
        if remaining == 1:
            end = len(units)
        else:
            end = start + 1
            chars = lengths[start]
            max_units = len(units) - start - (remaining - 1)
            while end - start < max_units:
                next_chars = lengths[end]
                if chars >= ideal_chars:
                    break
                if chars + next_chars > max_chars:
                    break
                chars += next_chars
                end += 1
        chunks.append(units[start:end])
        start = end
    return chunks


def _split_by_file(units: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """按 ``source_doc`` 把单元切成连续的文件段，保持原始顺序。"""
    segments: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_doc: str | None = None
    for unit in units:
        doc = str(unit.get("source_doc") or "")
        if current and doc != current_doc:
            segments.append(current)
            current = []
        current.append(unit)
        current_doc = doc
    if current:
        segments.append(current)
    return segments


def build_groups(
    units: Iterable[dict[str, Any]],
    target_units: int = 40,
    target_chars: int = 2500,
    max_chars: int = 3500,
) -> list[dict[str, Any]]:
    """按文件成组；返回带 group_id / unit_ids / 字数 / 来源文件的组列表。

    一个文件一组，跨文件绝不合并。文件过大时按字数与条数在该文件内均衡再切。
    """
    unit_list = [unit for unit in units or [] if isinstance(unit, dict)]
    if not unit_list:
        return []
    if target_units <= 0 or target_chars <= 0 or max_chars <= 0:
        raise ValueError("target_units / target_chars / max_chars 必须为正整数")

    groups: list[dict[str, Any]] = []
    for segment in _split_by_file(unit_list):
        chunks = _split_segment(segment, target_units, target_chars, max_chars)
        for chunk_index, chunk in enumerate(chunks):
            text = "\n".join(_text_of(unit) for unit in chunk).strip()
            groups.append(
                {
                    "group_id": f"g_{len(groups) + 1:03d}",
                    "index": len(groups),
                    "unit_ids": [str(unit.get("unit_id") or "") for unit in chunk],
                    "unit_count": len(chunk),
                    "char_count": sum(len(_text_of(unit)) for unit in chunk),
                    "source_doc": str(chunk[0].get("source_doc") or ""),
                    "part": chunk_index + 1,
                    "part_count": len(chunks),
                    "text": text,
                    "status": "pending",
                }
            )
    return groups


def plan_document_flow(
    units: Iterable[dict[str, Any]],
    target_units: int = 40,
    target_chars: int = 2500,
    max_chars: int = 3500,
) -> dict[str, Any]:
    """返回分组与流程开关。"""
    unit_list = [unit for unit in units or [] if isinstance(unit, dict)]
    groups = build_groups(
        unit_list,
        target_units=target_units,
        target_chars=target_chars,
        max_chars=max_chars,
    )
    return {
        "groups": groups,
        "group_count": len(groups),
        "unit_count": len(unit_list),
        "total_chars": sum(len(_text_of(unit)) for unit in unit_list),
        "document_profile_enabled": True,
    }


ANALYSIS_CHUNK_CHARS = 40000


def build_analysis_chunks(
    units: Iterable[dict[str, Any]],
    max_chars: int = ANALYSIS_CHUNK_CHARS,
) -> list[dict[str, Any]]:
    """把整篇切成「分析块」：粗粒度、仅用于剧情档案提炼。

    与 ``build_groups`` 的区别：翻译组按 40 句/组切得很细，分析块按字数上限切得很粗。
    40,000 字约合 2.6 万 token，能装下足够的人物与关系，又给输出留足空间。
    一份文档只产出一份档案（滚动合并），而不是每组一份。
    """
    unit_list = [unit for unit in units or [] if isinstance(unit, dict)]
    if not unit_list:
        return []
    if max_chars <= 0:
        raise ValueError("max_chars 必须为正整数")

    chunks: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    current_chars = 0
    for unit in unit_list:
        size = len(_text_of(unit))
        if current and current_chars + size > max_chars:
            chunks.append(current)
            current, current_chars = [], 0
        current.append(unit)
        current_chars += size
    if current:
        chunks.append(current)

    result = []
    for index, chunk in enumerate(chunks):
        result.append(
            {
                "chunk_id": f"a_{index + 1:03d}",
                "index": index,
                "unit_ids": [str(unit.get("unit_id") or "") for unit in chunk],
                "unit_count": len(chunk),
                "char_count": sum(len(_text_of(unit)) for unit in chunk),
                "text": "\n".join(_text_of(unit) for unit in chunk).strip(),
                "profile_done": False,
                "status": "pending",
            }
        )
    return result
