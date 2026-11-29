"""翻译提示词里的待译单元渲染（与原文一一对应，不改写、不折叠）。

**两套数据各司其职**：

* 原文（``task["units"]``）是权威清单，``unit_id`` 与顺序都是最终事实；
* 提示词只是它的渲染结果：每个单元一条 ``{"unit_id", "source"}``，
  id 连续、不缺号，模型看到什么就翻什么。

早期版本为了省 token 把重复原文折叠成一行、再重新编号，结果模型要在两套
编号之间换算，一旦对不上就整组错位。现在不做任何映射：提示词与原文同构，
提交回来的 ``unit_id`` 直接就是真实 id，没有第二套编号可用错。

``expand_rows`` 仅作兜底：若模型自行合并了完全相同的句子，按原文相等把译文
铺回同名单元，不改变正常路径的 1:1 关系。
"""

from __future__ import annotations

import json
from typing import Any


def build_units_json(units: list[dict[str, Any]]) -> tuple[str, list[str]]:
    """把「待翻译原文」原样渲染成 JSON 数组，返回 ``(JSON 文本, unit_id 列表)``。

    每项只含 ``unit_id`` 与 ``source``；重复原文照常逐条列出，不做折叠，
    保证提示词与原文一一对应、编号连续。
    """
    rows = [
        {"unit_id": str(unit.get("unit_id", "")), "source": str(unit.get("source", ""))}
        for unit in units
    ]
    text = json.dumps(rows, ensure_ascii=False, indent=1)
    return text, [row["unit_id"] for row in rows]


def expand_rows(
    rows: list[dict[str, Any]],
    units: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """按原文相等把模型返回的译文铺到所有同名 ``unit_id``。

    ``rows`` 是 ``[{unit_id, translation}]``（unit_id 为任务里的真实 id）。
    每个返回行先确定它对应哪句原文，再把译文写给所有 ``source`` 相同的单元——
    模型只译一次，重复项自动补齐。

    返回顺序按 ``units`` 原始顺序；模型给了独立译文的单元以模型值优先。
    """
    if not rows:
        return rows

    id_to_source = {
        str(unit.get("unit_id", "")): str(unit.get("source", "")) for unit in units
    }
    source_to_ids: dict[str, list[str]] = {}
    for unit in units:
        source_to_ids.setdefault(str(unit.get("source", "")), []).append(
            str(unit.get("unit_id", ""))
        )

    filled: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        unit_id = str(row.get("unit_id") or "").strip()
        translation = str(row.get("translation") or "").strip()
        if not unit_id or not translation:
            continue
        # 模型直接给的单元，以它为准。
        filled[unit_id] = translation
        # 同一原文的其余单元沿用这条译文，除非它们自己也有译文。
        for sibling in source_to_ids.get(id_to_source.get(unit_id, ""), []):
            if sibling != unit_id and not filled.get(sibling):
                filled[sibling] = translation

    order = [str(unit.get("unit_id", "")) for unit in units]
    result = [
        {"unit_id": unit_id, "translation": filled[unit_id]}
        for unit_id in order
        if filled.get(unit_id)
    ]
    # 兜底：模型返回了不在 units 里的 id，不静默丢弃。
    for unit_id, translation in filled.items():
        if unit_id not in order:
            result.append({"unit_id": unit_id, "translation": translation})
    return result
