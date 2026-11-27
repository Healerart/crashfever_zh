"""确定性翻译 QA 校验（不调用任何模型）。

覆盖：术语漏译、连接符 ``+`` / ``/`` / ``&``、尺寸 ``(大)/(特大)/(超大)``、
数字 / 百分比 / 占位符变量、技能句第一人称。
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from .matcher import Matcher
from .parser import protect_text


_PLACEHOLDER_RE = re.compile(
    r"\{\{[^{}\n]+\}\}|\{[^{}\n]+\}|%\([^)]+\)[sdifr]|%\d+\$[sdifr]|%[sdifr]"
)
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?%?")
_SIZE_RE = re.compile(r"[（(](特大|超大|大|中|小)[）)]")
_CONNECTOR_RE = re.compile(r"[+&/]")
_FIRST_PERSON_RE = re.compile(r"(?<!自)我|我们|咱们")


def _warning(
    code: str,
    message: str,
    severity: str = "error",
    **extra: Any,
) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code, "severity": severity, "message": message}
    item.update(extra)
    return item


def _masked(text: str) -> str:
    masked, _ = protect_text(text)
    return masked


def check_translation(
    source: str,
    translation: str,
    matcher: Matcher,
    scene: str = "all",
) -> dict[str, Any]:
    """执行确定性 QA，返回 ``{passed, warnings, errors, summary, counts}``。"""
    source = source or ""
    translation = translation or ""
    warnings: list[dict[str, Any]] = []
    matches = matcher.match(source)

    # 1) 非多义精确术语：目标译名必须出现。
    checked_terms: set[tuple[str, str]] = set()
    for match in matches:
        if match.get("ambiguous"):
            continue
        target = str(match.get("target") or "")
        src = str(match.get("src") or "")
        if not target or (src, target) in checked_terms:
            continue
        checked_terms.add((src, target))
        if target not in translation:
            warnings.append(
                _warning(
                    "term_missing",
                    f"术语「{src}」未使用规范译名「{target}」",
                    term=src,
                    expected=target,
                )
            )

    source_masked = _masked(source)
    translation_masked = _masked(translation)

    # 2) 连接符：+、&、/ 不允许缺失。
    source_connectors = Counter(_CONNECTOR_RE.findall(source_masked))
    translation_connectors = Counter(_CONNECTOR_RE.findall(translation_masked))
    for connector in ("+", "&", "/"):
        missing = source_connectors[connector] - translation_connectors[connector]
        if missing > 0:
            warnings.append(
                _warning(
                    "connector_missing",
                    f"连接符「{connector}」缺失 {missing} 处",
                    connector=connector,
                    missing=missing,
                )
            )

    # 3) 尺寸标记必须原样紧贴出现（全角/半角括号等价）。
    source_sizes = Counter(_SIZE_RE.findall(source))
    translation_sizes = Counter(_SIZE_RE.findall(translation))
    for size, count in source_sizes.items():
        if translation_sizes[size] < count:
            warnings.append(
                _warning(
                    "size_marker_missing",
                    f"尺寸标记「({size})」缺失或格式被改变",
                    marker=f"({size})",
                    missing=count - translation_sizes[size],
                )
            )

    # 4) 数字 / 百分比不允许缺失或篡改。占位符另行校验，避免把 {0} 的 0 当普通数字。
    source_numbers = Counter(
        _NUMBER_RE.findall(_PLACEHOLDER_RE.sub(" ", source_masked))
    )
    translation_numbers = Counter(
        _NUMBER_RE.findall(_PLACEHOLDER_RE.sub(" ", translation_masked))
    )
    for number, count in source_numbers.items():
        if translation_numbers[number] < count:
            warnings.append(
                _warning(
                    "number_mismatch",
                    f"数字或百分比「{number}」缺失/被篡改",
                    number=number,
                    missing=count - translation_numbers[number],
                )
            )

    # 5) 变量占位符必须原样保留。
    for placeholder, count in Counter(_PLACEHOLDER_RE.findall(source)).items():
        if translation.count(placeholder) < count:
            warnings.append(
                _warning(
                    "placeholder_missing",
                    f"占位符「{placeholder}」缺失或被修改",
                    placeholder=placeholder,
                    missing=count - translation.count(placeholder),
                )
            )

    # 6) 技能文本禁止主观第一人称。
    if scene in {"skill"}:
        hits = sorted(set(_FIRST_PERSON_RE.findall(translation)))
        if hits:
            warnings.append(
                _warning(
                    "skill_first_person",
                    f"技能描述使用了主观第一人称：{'、'.join(hits)}",
                    hits=hits,
                )
            )

    if not translation.strip():
        warnings.insert(0, _warning("empty_translation", "译文为空"))

    errors = [item for item in warnings if item.get("severity") == "error"]
    soft = [item for item in warnings if item.get("severity") != "error"]
    passed = not errors
    return {
        "passed": passed,
        "warnings": warnings,
        "errors": errors,
        "soft_warnings": soft,
        "summary": "通过" if passed else f"发现 {len(errors)} 个硬伤",
        "warning_count": len(warnings),
        "error_count": len(errors),
    }


def hard_errors(result: dict[str, Any]) -> list[dict[str, Any]]:
    """从 QA 结果中提取硬伤列表（供提交时即时退回）。"""
    return list(result.get("errors") or [])