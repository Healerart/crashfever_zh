"""场景组均衡切分与 story / skill / ui 流程分流。

* ``build_scene_groups`` 把单元按字数与条数双维度均衡切成若干组，不拆单元；
* ``plan_document_flow`` 判定文档场景，并给出剧情档案（document_profile）
  与可选审校（audit）的默认开关：story 默认开档案，skill / ui 默认跳过；
  剧情文档组数 ``>= 3`` 时提供可选 audit。
"""

from __future__ import annotations

import math
from typing import Any, Iterable

from .style import detect_scene


def _text_of(unit: dict[str, Any]) -> str:
    return str(unit.get("source") or unit.get("text") or "")


def build_scene_groups(
    units: Iterable[dict[str, Any]],
    target_units: int = 40,
    target_chars: int = 2500,
    max_chars: int = 3500,
) -> list[dict[str, Any]]:
    """把单元均衡切成场景组；返回带 group_id / unit_ids / 字数 / 场景的组列表。"""
    unit_list = [unit for unit in units or [] if isinstance(unit, dict)]
    if not unit_list:
        return []
    if target_units <= 0 or target_chars <= 0 or max_chars <= 0:
        raise ValueError("target_units / target_chars / max_chars 必须为正整数")

    lengths = [len(_text_of(unit)) for unit in unit_list]
    total_chars = sum(lengths)
    count = max(
        1,
        math.ceil(len(unit_list) / target_units),
        math.ceil(total_chars / max(target_chars, 1)),
        math.ceil(total_chars / max(max_chars, 1)),
    )
    count = min(count, len(unit_list))
    ideal_chars = total_chars / count if count else total_chars

    groups: list[dict[str, Any]] = []
    start = 0
    for group_index in range(count):
        remaining_groups = count - group_index
        if remaining_groups == 1:
            end = len(unit_list)
        else:
            end = start + 1
            chars = lengths[start]
            max_units = len(unit_list) - start - (remaining_groups - 1)
            while end - start < max_units:
                next_chars = lengths[end]
                if chars >= ideal_chars:
                    break
                if chars + next_chars > max_chars:
                    break
                chars += next_chars
                end += 1
        group_units = unit_list[start:end]
        text = "\n".join(_text_of(unit) for unit in group_units).strip()
        groups.append(
            {
                "group_id": f"g_{group_index + 1:03d}",
                "index": group_index,
                "unit_ids": [str(unit.get("unit_id") or "") for unit in group_units],
                "unit_count": len(group_units),
                "char_count": sum(lengths[start:end]),
                "scene": detect_scene(text),
                "text": text,
                "status": "pending",
            }
        )
        start = end
    return groups


def plan_document_flow(
    units: Iterable[dict[str, Any]],
    doc_scene: str = "",
    target_units: int = 40,
    target_chars: int = 2500,
    max_chars: int = 3500,
) -> dict[str, Any]:
    """返回分组、文档场景与默认流程开关。"""
    unit_list = [unit for unit in units or [] if isinstance(unit, dict)]
    groups = build_scene_groups(
        unit_list,
        target_units=target_units,
        target_chars=target_chars,
        max_chars=max_chars,
    )
    scene = doc_scene if doc_scene in {"story", "skill", "ui"} else detect_scene(
        "\n".join(_text_of(unit) for unit in unit_list)
    )
    story = scene == "story"
    return {
        "scene": scene,
        "groups": groups,
        "group_count": len(groups),
        "unit_count": len(unit_list),
        "total_chars": sum(len(_text_of(unit)) for unit in unit_list),
        "document_profile_enabled": story,
        "audit_available": story and len(groups) >= 3,
        "audit_enabled": False,
    }