"""数据契约、归一化与校验（纯数据结构，不做磁盘 I/O）。

三类词条：

* ``角色`` —— ``data/release/characters.json`` 的 canonical + related；
* ``机制`` / ``专名`` —— ``data/release/terms.json``，``domain`` 只允许这两值。

``ambiguous_reason`` 是唯一的说明槽位，多义与否**不单独存字段**：
有「条件2」即为多义，否则是单一译名规范（说明归 ``translation_note``）。
"""

from __future__ import annotations

import ast
import hashlib
import re
from datetime import datetime, timezone
from typing import Any, Iterable


_KATAKANA_SPAN_RE = re.compile(r"[\u30a1-\u30fa\u30fd\u30fe]")


def is_standalone_span(text: str, start: int, end: int) -> bool:
    """判断 ``text[start:end]`` 是否不是更长片假名词的一部分。

    语境抓取、子串匹配都按字符位置找命中，若不加这一步，``リー`` 会命中
    ``ジェリー`` 里的片段、``ユニ`` 会命中 ``ユニット``。只把**紧邻片假名**
    视为粘连；``ミミちゃん``（后接平假名）、``アリス・メビウス``（后接中点）
    都算独立出现。``ー`` / ``・`` 本身不算片假名，不参与判断。
    """
    if start < 0 or end > len(text):
        return False
    before = text[start - 1] if start > 0 else ""
    after = text[end] if end < len(text) else ""
    return not (
        (before and _KATAKANA_SPAN_RE.match(before))
        or (after and _KATAKANA_SPAN_RE.match(after))
    )


CATEGORIES = ("角色", "机制", "专名")
TERM_DOMAINS = ("机制", "专名")
CANDIDATE_STATUSES = ("pending", "approved", "ignored")
UNIT_STATUSES = ("pending", "warning", "confirmed")
TRANSLATION_NOTE_KEYS = (
    "translation_note",
    "translate_note",
    "trans_note",
    "翻译备注",
    "译注",
    "翻译提示",
    "翻译指引",
)
HONORIFICS = ("様", "さま", "さん", "くん", "君", "ちゃん", "殿", "卿", "氏", "先生", "先輩")
EXPORT_FORMATS = ("txt", "md", "json", "html")


def now_iso() -> str:
    """返回带本地时区的 ISO 8601 时间戳。"""
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return clean_text(value).lower() in {"1", "true", "yes", "y", "是", "有", "多义", "√"}


def _repr_list(value: str) -> list[Any] | None:
    """把 "['a', 'b']" 这类整串 repr 解析回数组；不是该形态返回 None。"""
    text = value.strip()
    if not (text.startswith("[") and text.endswith("]")):
        return None
    try:
        parsed = ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return None
    return list(parsed) if isinstance(parsed, (list, tuple)) else None


def as_string_list(value: Any) -> list[str]:
    """把字符串 / 数组统一成去重、去空的字符串数组。

    历史导入把数组整体写成了 Python repr（``"['a', 'b']"``），这里递归展开，
    否则前端 ``Array.isArray`` 判假，卡片永远显示「暂无语境」。
    """
    if value is None:
        return []
    if isinstance(value, str):
        parsed = _repr_list(value)
        if parsed is not None:
            return as_string_list(parsed)
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple, set)):
        result: list[str] = []
        for item in value:
            text = clean_text(item)
            parsed = _repr_list(text)
            texts = as_string_list(parsed) if parsed is not None else [text]
            for entry in texts:
                if entry and entry not in result:
                    result.append(entry)
        return result
    text = clean_text(value)
    return [text] if text else []


def stable_id(prefix: str, *parts: Any) -> str:
    raw = "\x1f".join(clean_text(part) for part in parts)
    digest = hashlib.sha1(raw.encode("utf-8"), usedforsecurity=False).hexdigest()[:16]
    return f"{prefix}_{digest}"


def category_of(item: dict[str, Any]) -> str:
    """按 ``category`` / ``domain`` / ``kind`` 推导三大分类之一。"""
    category = clean_text(item.get("category"))
    if category in CATEGORIES:
        return category
    domain = clean_text(item.get("domain"))
    if domain in TERM_DOMAINS:
        return domain
    kind = clean_text(item.get("kind")).lower()
    if kind in {"character", "char", "alias"}:
        return "角色"
    return "机制"


def normalize_contexts(value: Any, limit: int = 10, max_chars: int = 320) -> list[str]:
    """归一化语境数组：精确去重、限条数、限单条长度。

    沿用原 localization-console 的 merge_term_contexts 语义（精确去重），
    上限取 10 条；单条超长时截断，避免词库文件被长段落撑大。
    语境只作人工审核参考，不进翻译提示词。
    """
    items = as_string_list(value)
    result: list[str] = []
    for text in items:
        snippet = text if len(text) <= max_chars else text[:max_chars].rstrip() + "…"
        if snippet and snippet not in result:
            result.append(snippet)
        if len(result) >= max(1, int(limit)):
            break
    return result


def normalize_context_sources(
    value: Any, contexts: Any = None, max_chars: int = 320
) -> dict[str, str]:
    """归一化「语境原句 → 来源文档」映射。

    只保留仍然存在的语境，避免语境被替换后留下无主的来源记录。
    """
    if not isinstance(value, dict):
        return {}
    keep = set(normalize_contexts(contexts)) if contexts is not None else None
    result: dict[str, str] = {}
    for raw_key, raw_value in value.items():
        key = str(raw_key or "").strip()
        label = str(raw_value or "").strip()
        if not key or not label:
            continue
        if len(key) > max_chars:
            key = key[:max_chars].rstrip() + "…"
        if keep is not None and key not in keep:
            continue
        result[key] = label
    return result


def merge_contexts(
    existing: Any, incoming: Any, limit: int = 10, max_chars: int = 320
) -> list[str]:
    """合并两批语境：精确去重、保序、限量（已有在前）。"""
    merged: list[str] = []
    for text in as_string_list(existing) + as_string_list(incoming):
        snippet = text if len(text) <= max_chars else text[:max_chars].rstrip() + "…"
        if snippet and snippet not in merged:
            merged.append(snippet)
        if len(merged) >= max(1, int(limit)):
            break
    return merged


def translation_note_of(item: dict[str, Any] | None) -> str:
    """专属翻译备注：统一给翻译流程看的提示，不进入翻译词库的普通说明字段。"""
    if not isinstance(item, dict):
        return ""
    for key in TRANSLATION_NOTE_KEYS:
        value = item.get(key)
        if value not in (None, ""):
            text = clean_text(value)
            if text:
                return text
    return ""


# 译文里的中点统一成中文间隔号 U+00B7；原文一律不动（匹配严格区分全半角）。
_TARGET_MIDDLE_DOTS = {
    "\u30fb": "\u00b7",  # ・ 片假名中点（全角）
    "\uff65": "\u00b7",  # ･ 半角中点
    "\u2027": "\u00b7",  # ‧ 连字号点
}


def normalize_target_dots(value: Any) -> str:
    """把译名中的中点归一为 U+00B7（间隔号）。

    日文姓名常用 ``・``（U+30FB）分隔，中文排版应使用间隔号 ``·``。
    只在**译文**上归一：原文若被改写会导致全半角匹配失效。
    """
    text = clean_text(value)
    for wrong, right in _TARGET_MIDDLE_DOTS.items():
        text = text.replace(wrong, right)
    return text


_CONDITION_1_RE = re.compile(r"条件\s*1")
_CONDITION_2_RE = re.compile(r"条件\s*2")


def is_ambiguous(item: dict[str, Any] | None) -> bool:
    """多义判定：消歧说明里**同时**出现「条件1」和「条件2」才算多义。

    多义与否不存字段，每次由 ``ambiguous_reason`` 推导——存布尔值会与说明
    脱节（提交方标了 true 却只写一条规范，下游强制校验就被静默关掉）。
    必须成对出现：只写一条说明的是单一规范，不是多义。
    """
    if not isinstance(item, dict):
        return False
    reason = clean_text(item.get("ambiguous_reason") or item.get("disambiguation"))
    return bool(_CONDITION_1_RE.search(reason) and _CONDITION_2_RE.search(reason))


def normalize_ambiguous(item: dict[str, Any]) -> tuple[bool, str]:
    """返回 ``(是否多义, 消歧说明)``；多义与否只按说明内容判定。"""
    reason = clean_text(item.get("ambiguous_reason") or item.get("disambiguation"))
    return is_ambiguous({"ambiguous_reason": reason}), reason


def _split_note(
    item: dict[str, Any],
    ambiguous: bool,
    reason: str,
) -> tuple[str, str]:
    """把「消歧说明」按是否多义拆到两个字段。

    多义：说明留在 ``ambiguous_reason``，供按语境取不同译名时查。
    非多义：说明本质是给翻译看的提示，落到 ``translation_note``；
    已有备注时不覆盖，避免盖掉人工写过的那条。
    """
    note = translation_note_of(item)
    if ambiguous:
        return reason, note
    if reason and not note:
        note = reason
    return "", note


def _normalize_release_status(item: dict[str, Any]) -> str:
    """词库条目状态：默认 approved；允许 pending/ignored 以「停用」某条。

    翻译流程只注入 approved，因此改成 pending/ignored 即等于暂时不参与翻译，
    但条目仍留在词库里（区别于删除）。
    """
    status = clean_text(item.get("status"))
    if not status:
        return "approved"
    if status not in CANDIDATE_STATUSES:
        raise ValueError(
            f"非法状态「{status}」：只允许 {'、'.join(CANDIDATE_STATUSES)}"
        )
    return status


def normalize_character(item: dict[str, Any]) -> dict[str, Any]:
    canonical = clean_text(
        item.get("canonical") or item.get("src") or item.get("source") or item.get("name")
    )
    target = clean_text(item.get("target") or item.get("tgt") or item.get("translation"))
    ambiguous, reason = normalize_ambiguous(item)
    reason, note = _split_note(item, ambiguous, reason)
    related = [
        clean_text(value)
        for value in item.get("related") or []
        if clean_text(value) and clean_text(value) != canonical
    ]
    return {
        "canonical": canonical,
        "target": normalize_target_dots(target) or canonical,
        "related": related,
        "ambiguous_reason": reason,
        "translation_note": note,
        "contexts": normalize_contexts(item.get("contexts")),
        "context_sources": normalize_context_sources(
            item.get("context_sources"), item.get("contexts")
        ),
        "status": _normalize_release_status(item),
    }


def normalize_term(item: dict[str, Any]) -> dict[str, Any]:
    raw_domain = clean_text(item.get("domain") or item.get("category"))
    if raw_domain and raw_domain not in TERM_DOMAINS:
        raise ValueError(
            f"非法领域「{raw_domain}」：只允许 {'、'.join(TERM_DOMAINS)}"
        )
    domain = raw_domain or "机制"
    ambiguous, reason = normalize_ambiguous(item)
    reason, note = _split_note(item, ambiguous, reason)
    return {
        "src": clean_text(
            item.get("src") or item.get("source") or item.get("canonical")
        ),
        "target": normalize_target_dots(
            item.get("target") or item.get("tgt") or item.get("translation")
        ),
        "domain": domain,
        "ambiguous_reason": reason,
        "translation_note": note,
        "contexts": normalize_contexts(item.get("contexts")),
        "context_sources": normalize_context_sources(
            item.get("context_sources"), item.get("contexts")
        ),
        "status": _normalize_release_status(item),
    }


def related_of(item: dict[str, Any]) -> list[str]:
    """取出关联角色名单，兼容提炼契约与旧键名。

    提示词要求模型输出 ``related_characters``，落库统一叫 ``related``；
    两边都认，调用方不必关心来源。
    """
    for key in ("related_characters", "related"):
        if key in item and item.get(key):
            return as_string_list(item.get(key))
    return []



def normalize_candidate(
    item: dict[str, Any],
    doc_name: str = "",
    task_id: str = "",
) -> dict[str, Any]:
    """把提炼结果 / 人工录入统一成 staging 草稿结构。"""
    raw_category = clean_text(item.get("category"))
    kind = clean_text(item.get("kind")).lower()
    if raw_category in CATEGORIES:
        category = raw_category
    elif kind in {"character", "char", "alias"} or item.get("canonical"):
        category = "角色"
    else:
        domain = clean_text(item.get("domain"))
        category = domain if domain in TERM_DOMAINS else "机制"

    src = clean_text(
        item.get("src") or item.get("source") or item.get("canonical") or item.get("name")
    )
    target = clean_text(
        item.get("target") or item.get("tgt") or item.get("translation")
    )
    related = related_of(item) if category == "角色" else []
    related = [value for value in related if value]

    status = clean_text(item.get("status")) or "pending"
    if status not in CANDIDATE_STATUSES:
        status = "pending"
    created_at = clean_text(item.get("created_at")) or now_iso()
    ambiguous, reason = normalize_ambiguous(item)
    reason, note = _split_note(item, ambiguous, reason)
    contexts = as_string_list(item.get("contexts") or item.get("context"))
    return {
        "id": clean_text(item.get("id")) or stable_id("cand", category, src),
        "category": category,
        "src": src,
        "target": normalize_target_dots(target),
        "related": related,
        "ambiguous_reason": reason,
        "translation_note": note,
        "contexts": contexts,
        "context_sources": normalize_context_sources(
            item.get("context_sources"), contexts
        ),
        "source_doc": clean_text(item.get("source_doc")) or clean_text(doc_name),
        "task_id": clean_text(item.get("task_id")) or clean_text(task_id),
        "status": status,
        "created_at": created_at,
        "updated_at": clean_text(item.get("updated_at")) or created_at,
    }


def normalize_unit(
    item: dict[str, Any],
    index: int = 0,
    group_index: int = 0,
) -> dict[str, Any]:
    unit_id = clean_text(item.get("unit_id") or item.get("id"))
    source = clean_text(item.get("source") or item.get("text"))
    if not unit_id:
        unit_id = stable_id("u", source, index)
    status = clean_text(item.get("status"))
    if status not in UNIT_STATUSES:
        status = "warning" if (item.get("qa") or {}).get("passed") is False else "pending"
    unit = {
        "unit_id": unit_id,
        "source": source,
        "translation": clean_text(item.get("translation") or item.get("target")),
        "status": status,
        "group_index": int(item.get("group_index", group_index) or 0),
        "matched_terms": item.get("matched_terms") or [],
        "qa": item.get("qa") or {},
        "updated_at": clean_text(item.get("updated_at")) or now_iso(),
    }
    # 重建线索：JSON 的字段路径、文本的行号与文件类型。
    # 导出产物要按原文件结构把译文替换回去，缺了这些就只能输出对照表。
    if item.get("json_path"):
        unit["json_path"] = item["json_path"]
    if isinstance(item.get("line_no"), int):
        unit["line_no"] = item["line_no"]
    if clean_text(item.get("kind")):
        unit["kind"] = clean_text(item.get("kind"))
    if item.get("protection"):
        unit["protection"] = item["protection"]
    return unit


def summarize_units(units: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """统计单元三态与 QA 情况（文档汇总与导出共用）。"""
    unit_list = list(units or [])
    confirmed = pending = warning = 0
    translated = 0
    qa_passed = 0
    qa_warning_count = 0
    for unit in unit_list:
        status = clean_text(unit.get("status"))
        if status == "confirmed":
            confirmed += 1
        elif status == "warning":
            warning += 1
        else:
            pending += 1
        if clean_text(unit.get("translation")):
            translated += 1
        qa = unit.get("qa") or {}
        if qa.get("passed"):
            qa_passed += 1
        qa_warning_count += len(qa.get("warnings") or [])
    total = len(unit_list)
    return {
        "unit_count": total,
        "translated_count": translated,
        "confirmed_count": confirmed,
        "pending_count": pending,
        "warning_count": warning,
        "qa_passed_count": qa_passed,
        "qa_warning_count": qa_warning_count,
        "qa_pass_rate": round((qa_passed / total) * 100, 1) if total else 0.0,
    }


def empty_release() -> dict[str, Any]:
    return {"characters": [], "terms": [], "manifest": empty_manifest()}


def empty_manifest(version: str = "1.0.0") -> dict[str, Any]:
    return {
        "version": version,
        "updated_at": now_iso(),
        "character_count": 0,
        "related_count": 0,
        "term_count": 0,
        "mechanism_count": 0,
        "proper_noun_count": 0,
        "notes": "",
    }


def empty_staging() -> dict[str, Any]:
    return {"candidates": []}


def empty_translation_document(doc_name: str = "") -> dict[str, Any]:
    total = summarize_units([])
    return {
        "doc_name": doc_name,
        "task_id": "",
        "source_file": "",
        "document_profile": {},
        "groups": [],
        "units": [],
        "updated_at": now_iso(),
        **total,
    }


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------


def _ambiguous_reason_errors(item: dict[str, Any], kind: str) -> list[str]:
    """多义校验只看 ``ambiguous_reason`` 文本是否同时命中「条件1」「条件2」。

    旧 ``ambiguous`` 布尔字段已废弃：布尔值与说明文本会脱节（标了 false
    却写了完整多义说明），据此报错的校验会把正常条目误判。这里不读布尔
    值，只用正则判定说明本身的格式。
    """
    reason = clean_text(item.get("ambiguous_reason") or item.get("disambiguation"))
    if not reason or is_ambiguous(item):
        return []
    return [
        f"{kind}的 ambiguous_reason 不符合多义格式：须同时含"
        "「条件1（语境）⇒ 译名」与「条件2（语境）⇒ 译名」；"
        "单一规范请改写到 translation_note"
    ]


def validate_character(item: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    canonical = clean_text(item.get("canonical"))
    if not canonical:
        errors.append("canonical 不能为空")
    if not clean_text(item.get("target")):
        errors.append("target 不能为空")
    errors.extend(_ambiguous_reason_errors(item, "角色"))
    return errors


def validate_term(item: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not clean_text(item.get("src")):
        errors.append("src 不能为空")
    if not clean_text(item.get("target")):
        errors.append("target 不能为空")
    if clean_text(item.get("domain")) not in TERM_DOMAINS:
        errors.append("domain 必须为 机制 或 专名")
    errors.extend(_ambiguous_reason_errors(item, "术语"))
    return errors


def validate_candidate(item: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not clean_text(item.get("id")):
        errors.append("id 不能为空")
    if clean_text(item.get("category")) not in CATEGORIES:
        errors.append("category 必须为 角色/机制/专名")
    if not clean_text(item.get("src")):
        errors.append("src 不能为空")
    if clean_text(item.get("status")) not in CANDIDATE_STATUSES:
        errors.append("status 必须为 pending/approved/ignored")
    if clean_text(item.get("category")) != "角色" and item.get("related"):
        errors.append("非角色词不得挂关联角色")
    errors.extend(_ambiguous_reason_errors(item, "词条"))
    return errors


def validate_release(
    characters: Iterable[dict[str, Any]],
    terms: Iterable[dict[str, Any]],
) -> list[str]:
    errors: list[str] = []
    seen_characters: set[str] = set()
    for character in characters:
        errors.extend(validate_character(character))
        canonical = clean_text(character.get("canonical"))
        if canonical in seen_characters:
            errors.append(f"角色重复：{canonical}")
        seen_characters.add(canonical)
    seen_terms: set[str] = set()
    for term in terms:
        errors.extend(validate_term(term))
        src = clean_text(term.get("src"))
        if src in seen_terms:
            errors.append(f"术语重复：{src}")
        seen_terms.add(src)
    return errors


def normalize_search_text(value: str) -> str:
    return re.sub(r"\s+", "", clean_text(value)).casefold()