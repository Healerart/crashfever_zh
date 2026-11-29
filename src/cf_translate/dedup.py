"""翻译提示词构造时的重复原文折叠（切分与展示保持原样）。

一个场景文件里，说话人标签（``タレス``、``ナレーション``）会重复几十次，
让模型逐条重译纯属浪费。这里**只在构造提示词时**把完全相同的原文折叠成一行，
提交时再按原文相等铺回全部同名单元。

切分、``unit_ids``、网页展示、进度统计都不变——去重只发生在提示词这一层。

**待译单元以 JSON 给出**：每项是 ``{"unit_id": "...", "source": "..."}``，
``unit_id`` 就是任务里的真实 id，模型原样回填即可，不需要任何编号改写。
折叠后 id 会出现断号（``1, 2, 4, 6…``），但每个 id 都显式写在数据里，
模型只需字段对应，不会把断号当成「内容缺失」。

为什么只认「整串完全相等」：

- ``タレス`` 与 ``タレス教授`` 是不同单元，不合并；
- 同一句原文在不同位置含义不同的情况（如 ``ハート`` 既是心珠又是「心」）
  确实存在，但这类词通常已被术语表标为多义、走消歧指引；而真正高频重复的
  是说话人标签与旁白，含义天然唯一。
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any


def build_units_json(units: list[dict[str, Any]]) -> tuple[str, list[str]]:
    """把「待翻译原文」渲染成 JSON 数组，返回 ``(JSON 文本, 有效 unit_id 列表)``。

    每项只含 ``unit_id`` 与 ``source`` 两个字段；原文完全相同的单元只出现一次，
    模型按 ``unit_id`` 回填译文，程序再按原文相等铺回同名单元。
    """
    counter = Counter(str(unit.get("source", "")) for unit in units)
    # 只有出现 2 次以上才折叠；单次出现保持原样。
    folded = {src for src, count in counter.items() if count >= 2 and src.strip()}

    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for unit in units:
        source = str(unit.get("source", ""))
        if source in folded:
            if source in seen:
                continue
            seen.add(source)
        rows.append({"unit_id": str(unit.get("unit_id", "")), "source": source})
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
