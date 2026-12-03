"""JSON 数据存取：release 词库、staging 草稿、翻译产物与导出。

约定：

* 所有写入都是同目录临时文件 + ``os.replace`` 的原子写；
* 每次成功的公开写操作只递增一次 ``data/runtime/revision.txt``；
* 绝不再生成静态 ``workspace.html``，前端通过 revision 轮询 JSON API。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .matcher import Matcher, normalize_term_key
from .parser import parse_document, rebuild_json, rebuild_text, restore_protected
from .paths import (
    get_project_root,
    input_extract_dir,
    input_translate_dir,
    release_dir,
    staging_batches_dir,
    staging_context_sources_path,
    staging_edits_path,
    tasks_dir,
    translations_dir,
    working_translations_dir,
)
from .qa import check_translation
from .review_logic import ensure_unique, find_duplicate, merge_review_fields
from .revision import bump_revision, current_revision
from .schema import (
    CANDIDATE_STATUSES,
    CATEGORIES,
    TERM_DOMAINS,
    UNIT_STATUSES,
    as_bool,
    clean_text,
    empty_manifest,
    empty_staging,
    is_ambiguous,
    merge_contexts,
    now_iso,
    normalize_candidate,
    normalize_character,
    normalize_context_sources,
    normalize_contexts,
    normalize_term,
    normalize_unit,
    summarize_units,
    translation_note_of,
)


_LOCK = threading.RLock()
_JSON_SUFFIX = ".json"
_TRANSLATION_SUFFIX = "_zh"


# ---------------------------------------------------------------------------
# 基础读写
# ---------------------------------------------------------------------------


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON 文件损坏：{path}：{exc}") from exc


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _write_text(path: Path, text: str) -> None:
    """与 ``_write_json`` 同款原子写，用于原文件替换稿（json/md/txt 皆可）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _bump(root: str | Path | None = None) -> int:
    return bump_revision(root)


def _as_dict_list(payload: Any, key: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


# ---------------------------------------------------------------------------
# release
# ---------------------------------------------------------------------------


def load_release(root: str | Path | None = None) -> dict[str, Any]:
    base = release_dir(root)
    characters = _as_dict_list(
        _read_json(base / "characters.json", []), "characters"
    )
    terms = _as_dict_list(_read_json(base / "terms.json", []), "terms")
    manifest = _read_json(base / "manifest.json", empty_manifest())
    if not isinstance(manifest, dict):
        manifest = empty_manifest()
    return {"characters": characters, "terms": terms, "manifest": manifest}


def _release_manifest(
    manifest: dict[str, Any],
    characters: list[dict[str, Any]],
    terms: list[dict[str, Any]],
    notes: str = "",
    operation: str = "",
) -> dict[str, Any]:
    """刷新 manifest 的计数与时间戳。

    ``notes`` 是「版本备注」，只在发版时由人工写入，日常增删改不应覆盖它。
    ``operation`` 是「最后一次操作」，供排查用，与版本备注分开存放。
    """
    updated = dict(manifest or empty_manifest())
    updated.update(
        {
            "updated_at": now_iso(),
            "character_count": len(characters),
            "related_count": sum(1 for item in characters if item.get("related")),
            "term_count": len(terms),
            "mechanism_count": sum(1 for item in terms if item.get("domain") == "机制"),
            "proper_noun_count": sum(1 for item in terms if item.get("domain") == "专名"),
        }
    )
    if notes:
        updated["notes"] = notes
    if operation:
        updated["last_operation"] = operation
    return updated


def _strip_context_sources(item: dict[str, Any]) -> dict[str, Any]:
    """正式词库只保留翻译字段：审核期标记不落盘。"""
    clean = dict(item)
    for key in ("context_sources", "alias_count", "related_count", "_src_from", "_deleted"):
        clean.pop(key, None)
    return clean


# 语境来源旁路表：`data/release/` 不保存 context_sources，单独存这里。
# 结构：{"characters": {canonical: {语境: 原稿路径}}, "terms": {src: {...}}}
_CONTEXT_SOURCE_KINDS = (("characters", "canonical"), ("terms", "src"))


def load_context_sources(
    root: str | Path | None = None,
) -> dict[str, dict[str, dict[str, str]]]:
    """读取语境来源旁路表；文件不存在时返回空表。"""
    payload = _read_json(staging_context_sources_path(root), {})
    result: dict[str, dict[str, dict[str, str]]] = {"characters": {}, "terms": {}}
    if not isinstance(payload, dict):
        return result
    for kind, _ in _CONTEXT_SOURCE_KINDS:
        bucket = payload.get(kind)
        if not isinstance(bucket, dict):
            continue
        for raw_name, raw_mapping in bucket.items():
            name = clean_text(raw_name)
            mapping = normalize_context_sources(raw_mapping)
            if name and mapping:
                result[kind][name] = mapping
    return result


def save_context_sources(
    sources: dict[str, dict[str, dict[str, str]]],
    root: str | Path | None = None,
) -> None:
    payload = {
        kind: {
            name: mapping
            for name, mapping in (sources.get(kind) or {}).items()
            if clean_text(name) and mapping
        }
        for kind, _ in _CONTEXT_SOURCE_KINDS
    }
    _write_json(staging_context_sources_path(root), payload)


def _collect_context_sources(
    characters: list[dict[str, Any]],
    terms: list[dict[str, Any]],
    root: str | Path | None = None,
) -> dict[str, dict[str, dict[str, str]]]:
    """把本次要写入词库的条目来源并进旁路表，并清掉已删除条目的旧记录。"""
    existing = load_context_sources(root)
    collected: dict[str, dict[str, dict[str, str]]] = {"characters": {}, "terms": {}}
    for kind, key_field in _CONTEXT_SOURCE_KINDS:
        rows = characters if kind == "characters" else terms
        bucket = existing.get(kind) or {}
        for item in rows:
            name = clean_text(item.get(key_field))
            if not name:
                continue
            contexts = normalize_contexts(item.get("contexts"))
            incoming = normalize_context_sources(item.get("context_sources"), contexts)
            kept = normalize_context_sources(bucket.get(name), contexts)
            if incoming or kept:
                merged = dict(kept)
                merged.update(incoming)
                collected[kind][name] = merged
    return collected


def _attach_context_sources(
    characters: list[dict[str, Any]],
    terms: list[dict[str, Any]],
    sources: dict[str, dict[str, dict[str, str]]],
) -> None:
    """把旁路表里的来源挂回词条（仅保留当前语境仍然存在的映射）。"""
    for kind, key_field in _CONTEXT_SOURCE_KINDS:
        rows = characters if kind == "characters" else terms
        bucket = sources.get(kind) or {}
        for item in rows:
            name = clean_text(item.get(key_field))
            mapping = bucket.get(name)
            if mapping:
                item["context_sources"] = normalize_context_sources(
                    mapping, item.get("contexts")
                )


def _attach_draft_context_sources(
    draft: dict[str, Any], root: str | Path | None = None
) -> bool:
    """给旧草稿镜像补上旁路表来源（只补空的，不覆盖已有）。"""
    changed = False
    sources = load_context_sources(root)
    for kind, key_field in _CONTEXT_SOURCE_KINDS:
        bucket = sources.get(kind) or {}
        for item in draft.get(kind) or []:
            if item.get("context_sources"):
                continue
            name = clean_text(item.get(key_field))
            mapping = bucket.get(name)
            if not mapping:
                continue
            attached = normalize_context_sources(mapping, item.get("contexts"))
            if attached:
                item["context_sources"] = attached
                changed = True
    return changed


def _merge_context_sources_into(
    existing: dict[str, Any], item: dict[str, Any], contexts: Any
) -> None:
    """把 incoming 的语境来源并入 existing；已有映射优先，不覆盖。"""
    incoming = normalize_context_sources(item.get("context_sources"), contexts)
    if not incoming:
        return
    merged = normalize_context_sources(existing.get("context_sources"), contexts)
    for key, value in incoming.items():
        merged.setdefault(key, value)
    existing["context_sources"] = merged


def save_release(
    characters: list[dict[str, Any]],
    terms: list[dict[str, Any]],
    manifest: dict[str, Any],
    root: str | Path | None = None,
    bump: bool = True,
) -> dict[str, Any]:
    base = release_dir(root)
    # 语境来源单独存旁路表：写入词表后，审定页历史行仍能显示来源。
    save_context_sources(_collect_context_sources(characters, terms, root), root)
    # 正式词库只留翻译相关字段：context_sources 是审核期溯源，不落盘。
    characters = [_strip_context_sources(item) for item in characters]
    terms = [_strip_context_sources(item) for item in terms]
    _write_json(base / "characters.json", characters)
    _write_json(base / "terms.json", terms)
    _write_json(base / "manifest.json", manifest)
    revision = _bump(root) if bump else current_revision(root)
    return {"revision": revision, "manifest": manifest}


def release_summary(root: str | Path | None = None) -> dict[str, Any]:
    release = load_release(root)
    characters = release["characters"]
    terms = release["terms"]
    manifest = release["manifest"]
    return {
        "ok": True,
        "version": manifest.get("version", "1.0.0"),
        "updated_at": manifest.get("updated_at", ""),
        "notes": manifest.get("notes", ""),
        "last_operation": manifest.get("last_operation", ""),
        "character_count": len(characters),
        "related_count": sum(1 for item in characters if item.get("related")),
        "term_count": len(terms),
        "mechanism_count": sum(1 for item in terms if item.get("domain") == "机制"),
        "proper_noun_count": sum(1 for item in terms if item.get("domain") == "专名"),
        "ambiguous_character_count": sum(1 for item in characters if is_ambiguous(item)),
        "ambiguous_term_count": sum(1 for item in terms if is_ambiguous(item)),
        "revision": current_revision(root),
    }


def _character_row(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "category": "角色",
        "src": clean_text(item.get("canonical")),
        "canonical": clean_text(item.get("canonical")),
        "target": clean_text(item.get("target")),
        "related": item.get("related") or [],
        "related_count": len(item.get("related") or []),
        "ambiguous_reason": clean_text(item.get("ambiguous_reason")),
        # 翻译备注：前端词库卡片需要回显，且只注入翻译流程。
        "translation_note": translation_note_of(item),
        # 语境：仅供人工审核参考，不进翻译提示词。
        "contexts": normalize_contexts(item.get("contexts")),
        # 语境来源：原句 → 原稿路径，前端在每条语境下标注出处。
        "context_sources": normalize_context_sources(
            item.get("context_sources"), item.get("contexts")
        ),
        "status": clean_text(item.get("status")) or "approved",
        "row_id": f"角色::{clean_text(item.get('canonical'))}",
    }


def _term_row(item: dict[str, Any]) -> dict[str, Any]:
    domain = clean_text(item.get("domain")) or "机制"
    return {
        "category": domain,
        "src": clean_text(item.get("src")),
        "target": clean_text(item.get("target")),
        "domain": domain,
        "ambiguous_reason": clean_text(item.get("ambiguous_reason")),
        # 翻译备注：前端词库卡片需要回显，且只注入翻译流程。
        "translation_note": translation_note_of(item),
        # 语境：仅供人工审核参考，不进翻译提示词。
        "contexts": normalize_contexts(item.get("contexts")),
        # 语境来源：原句 → 原稿路径，前端在每条语境下标注出处。
        "context_sources": normalize_context_sources(
            item.get("context_sources"), item.get("contexts")
        ),
        "status": clean_text(item.get("status")) or "approved",
        "row_id": f"{domain}::{clean_text(item.get('src'))}",
    }


_RELEASE_CATEGORY_ORDER = {"角色": 0, "机制": 1, "专名": 2}


def _sort_release_rows(
    rows: list[dict[str, Any]], sort: str, desc: bool = False
) -> list[dict[str, Any]]:
    """翻译词库排序。

    所有模式都以「五十音顺序」作为同值时的稳定次序，避免同组内乱序抖动。
    ``desc`` 反转整体顺序；``status`` / ``category`` 这类分组排序反转后
    分组次序同样倒过来，符合「再次点击切换正倒序」的直觉。
    """
    if sort == "target":
        ordered = sorted(
            rows,
            key=lambda row: (
                _sort_key_literal(str(row.get("target") or "")),
                _sort_key_literal(str(row.get("src") or "")),
            ),
        )
    elif sort == "status":
        # 未审定排前面，方便先处理；approved 在后。
        ordered = sorted(
            rows,
            key=lambda row: (
                0 if str(row.get("status") or "approved") != "approved" else 1,
                _sort_key_literal(str(row.get("src") or "")),
            ),
        )
    elif sort == "category":
        ordered = sorted(
            rows,
            key=lambda row: (
                _RELEASE_CATEGORY_ORDER.get(str(row.get("category") or ""), 9),
                _sort_key_literal(str(row.get("src") or "")),
            ),
        )
    else:
        ordered = sorted(rows, key=lambda row: _sort_key_literal(str(row.get("src") or "")))
    return list(reversed(ordered)) if desc else ordered


def _related_sources(rows: list[dict[str, Any]]) -> set[str]:
    """被其他条目 related 指到的角色名。

    关联角色可能双向可见：アリス・メビウス 的 related 写了 アリス，
    筛「被关联角色」时 アリス 也应当出现。
    """
    names: set[str] = set()
    for row in rows:
        for value in row.get("related") or []:
            text = clean_text(value)
            if text:
                names.add(text)
    return names


def _referenced_by_map(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """反向索引：某角色被哪些条目在 related 中引用。

    只计算显示用的 ``referenced_by``，不写回词库。
    """
    by_src = {
        clean_text(row.get("src") or row.get("canonical")): row
        for row in rows
        if row.get("category") == "角色"
    }
    result: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("category") != "角色":
            continue
        src = clean_text(row.get("src") or row.get("canonical"))
        target = clean_text(row.get("target"))
        for name in row.get("related") or []:
            name = clean_text(name)
            if name and name in by_src and name != src:
                result.setdefault(name, []).append({"src": src, "target": target})
    return result


def _decorate_release_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """给词库行补上 ``related`` 的展示信息。

    * ``related_targets``：正向反查，把 related 的 canonical 名解析成中文译名；
    * ``referenced_by``：反向反查，别条 related 指到本行时自动挂到本行展示。

    关系只在展示层计算，不落库、不生成重复行。
    """
    rows = [dict(row) for row in rows]
    target_map = {
        clean_text(row.get("src") or row.get("canonical")): clean_text(row.get("target"))
        for row in rows
        if clean_text(row.get("src") or row.get("canonical"))
    }
    referenced_by = _referenced_by_map(rows)
    for row in rows:
        related = [clean_text(v) for v in row.get("related") or [] if clean_text(v)]
        row["related"] = related
        row["related_targets"] = [
            {"src": name, "target": target_map.get(name, "")} for name in related
        ]
        key = clean_text(row.get("src") or row.get("canonical"))
        row["referenced_by"] = referenced_by.get(key, [])
    return rows


def list_release_items(
    category: str = "",
    keyword: str = "",
    page: int = 1,
    page_size: int = 100,
    sort: str = "literal",
    desc: bool = False,
    status: str = "",
    has_related: bool = False,
    has_referenced: bool = False,
    has_missing: bool = False,
    ambiguous: bool = False,
    has_note: bool = False,
    content_only: bool = False,
    search_fields: str | Iterable[str] | None = None,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """翻译词库列表。

    ``sort`` 支持：
      - ``literal``（默认）：按日文原文五十音顺序（片假名折平假名后比较）
      - ``target``：按中文译名排序
      - ``status``：未审定（pending）优先，同状态内按五十音
      - ``category``：按分类（角色 → 机制 → 专名），同分类内按五十音

    ``status="pending"`` 时只返回未审定条目，``status="approved"`` 只返回已批准。
    """
    if sort not in {"literal", "target", "status", "category"}:
        raise ValueError(f"不支持的排序方式：{sort}")
    # 词库页只展示有效条目；发布层镜像里标了删除的行等发布后再消失。
    base_rows = [
        row for row in _release_review_rows(root) if not row.get("_edit_deleted")
    ]
    referenced = _related_sources(base_rows)
    all_rows = _decorate_release_rows(base_rows)
    # 分类计数必须在筛选之前统计，否则切到「机制」页时「角色」会显示 0。
    category_counts = {
        "角色": sum(1 for row in all_rows if row["category"] == "角色"),
        "机制": sum(1 for row in all_rows if row["category"] == "机制"),
        "专名": sum(1 for row in all_rows if row["category"] == "专名"),
    }
    rows = all_rows
    if status:
        # 「未审定」= 词库里 status 不是 approved 的条目（含待审定并入的 pending）。
        rows = [
            row
            for row in rows
            if (str(row.get("status") or "approved") != "approved") == (status == "pending")
        ]
    if category and category != "全部" and category in CATEGORIES:
        rows = [row for row in rows if row["category"] == category]
    if has_related:
        # 只看自身有关联角色的条目；被关联由 has_referenced 单独筛。
        rows = [row for row in rows if row.get("related")]
    if has_referenced:
        # 被别的条目 related 指到的角色。
        rows = [row for row in rows if clean_text(row.get("src")) in referenced]
    if has_missing:
        character_names = {
            clean_text(row.get("src") or row.get("canonical"))
            for row in all_rows
            if row.get("category") == "角色" and not row.get("_edit_deleted")
        }
        rows = [
            row
            for row in rows
            if any(
                clean_text(name) and clean_text(name) not in character_names
                for name in row.get("related") or []
            )
        ]
    if ambiguous:
        # 只看标记了多义、需要按语境消歧的条目。
        rows = [row for row in rows if is_ambiguous(row)]
    if has_note:
        # 只看填了翻译备注的条目：备注会随命中注入翻译提示词。
        rows = [row for row in rows if clean_text(row.get("translation_note"))]
    needle = clean_text(keyword).casefold()
    if needle:
        rows = [
            row
            for row in rows
            if _row_matches(
                row, needle, content_only=content_only, search_fields=search_fields
            )
        ]
    rows = _sort_release_rows(rows, sort, desc)
    if needle:
        # 搜索时先按命中字段排序：原文 > 译名 > 备注/多义/语境。
        rows.sort(
            key=lambda row: _search_score(
                row, needle, content_only=content_only, search_fields=search_fields
            ),
            reverse=True,
        )
    page = max(1, int(page or 1))
    page_size = min(500, max(1, int(page_size or 100)))
    total = len(rows)
    start = (page - 1) * page_size
    release = load_release(root)
    manifest = release["manifest"] or {}
    return {
        "ok": True,
        "sort": sort,
        "desc": bool(desc),
        "items": rows[start : start + page_size],
        "total": total,
        "all_total": len(all_rows),
        "page": page,
        "page_size": page_size,
        "page_count": max(1, (total + page_size - 1) // page_size),
        "counts": category_counts,
        "related_total": sum(1 for row in all_rows if row.get("related")),
        "referenced_total": sum(
            1 for row in all_rows if clean_text(row.get("src")) in referenced
        ),
        "missing_total": sum(
            1
            for row in all_rows
            if any(
                clean_text(name)
                and clean_text(name) not in {
                    clean_text(x.get("src") or x.get("canonical"))
                    for x in all_rows
                    if x.get("category") == "角色" and not x.get("_edit_deleted")
                }
                for name in row.get("related") or []
            )
        ),
        "pending_total": sum(
            1 for row in all_rows if str(row.get("status") or "approved") != "approved"
        ),
        "ambiguous_total": sum(1 for row in all_rows if is_ambiguous(row)),
        "note_total": sum(
            1 for row in all_rows if clean_text(row.get("translation_note"))
        ),
        "version": str(manifest.get("version") or ""),
        "updated_at": str(manifest.get("updated_at") or ""),
        "notes": str(manifest.get("notes") or ""),
        "revision": current_revision(root),
    }


def glossary_names(root: str | Path | None = None) -> set[str]:
    """全部已知原文（角色本名 + 别称 + 术语），供语境匹配判断覆盖关系。"""
    release = load_release(root)
    names: set[str] = set()
    for item in release["characters"]:
        canonical = clean_text(item.get("canonical"))
        if canonical:
            names.add(canonical)
    for item in release["terms"]:
        src = clean_text(item.get("src"))
        if src:
            names.add(src)
    for item in load_staging(root)["candidates"]:
        src = clean_text(item.get("src"))
        if src:
            names.add(src)
    return names


def lookup_release_targets(
    srcs: list[str] | set[str] | tuple[str, ...],
    root: str | Path | None = None,
) -> dict[str, Any]:
    """按原词查翻译词库译名（含角色本名、角色别称、术语）。"""
    wanted = {clean_text(value) for value in srcs if clean_text(value)}
    release = load_release(root)
    targets: dict[str, str] = {}
    for item in release["characters"]:
        canonical = clean_text(item.get("canonical"))
        target = clean_text(item.get("target"))
        if canonical in wanted and canonical not in targets:
            targets[canonical] = target
    for item in release["terms"]:
        src = clean_text(item.get("src"))
        if src in wanted and src not in targets:
            targets[src] = clean_text(item.get("target"))
    return {"ok": True, "targets": targets}


def _require_target(item: dict[str, Any], skipped: list[dict[str, Any]]) -> str:
    """发布 / 导入时校验译名；缺失就记入 skipped 并返回空串，绝不回落成原文。"""
    target = clean_text(item.get("target"))
    if target:
        return target
    skipped.append(
        {
            "src": clean_text(item.get("src")),
            "reason": "缺少译名 target，未写入",
            "id": str(item.get("id") or ""),
        }
    )
    return ""


def save_release_character(
    item: dict[str, Any],
    root: str | Path | None = None,
) -> dict[str, Any]:
    """新增 / 更新角色（支持重命名防冲突与别称增删改）。"""
    with _LOCK:
        release = load_release(root)
        _attach_context_sources(
            release["characters"], release["terms"], load_context_sources(root)
        )
        characters = release["characters"]
        old_canonical = clean_text(
            item.get("old_canonical") or item.get("original_canonical")
        )
        canonical = clean_text(item.get("canonical") or item.get("src"))
        if not canonical:
            raise ValueError("canonical 不能为空")
        target = clean_text(item.get("target")) or clean_text(
            next(
                (
                    row.get("target")
                    for row in characters
                    if clean_text(row.get("canonical"))
                    in {canonical, old_canonical or canonical}
                ),
                "",
            )
        )
        if not target:
            raise ValueError(f"角色「{canonical}」缺少译名 target：新建必须显式提供")

        existing = next(
            (
                row
                for row in characters
                if clean_text(row.get("canonical"))
                in {canonical, old_canonical or canonical}
            ),
            None,
        )
        if existing is None:
            source_item = dict(item)
        else:
            source_item = dict(existing)
            source_item.update(item)
        if old_canonical and old_canonical != canonical:
            if any(
                clean_text(row.get("canonical")) == canonical
                and row is not existing
                for row in characters
            ):
                raise ValueError(f"角色已存在：{canonical}")

        normalized = normalize_character(
            {
                "canonical": canonical,
                "target": target,
                "related": item.get("related", source_item.get("related")),
                "ambiguous_reason": item.get(
                    "ambiguous_reason", source_item.get("ambiguous_reason")
                ),
                "translation_note": translation_note_of(item)
                or translation_note_of(source_item),
                "contexts": item.get("contexts", source_item.get("contexts")),
                "context_sources": item.get(
                    "context_sources", source_item.get("context_sources")
                ),
                "status": item.get("status", source_item.get("status")),
            }
        )

        if existing is None:
            characters.append(normalized)
        else:
            index = next(i for i, row in enumerate(characters) if row is existing)
            characters[index] = normalized
        manifest = _release_manifest(
            release["manifest"],
            characters,
            release["terms"],
            "",
            f"角色保存：{canonical}",
        )
        save_release(characters, release["terms"], manifest, root, bump=True)
        return {
            "ok": True,
            "item": normalized,
            "revision": current_revision(root),
            "manifest": manifest,
        }


def delete_release_character(
    canonical: str,
    root: str | Path | None = None,
) -> dict[str, Any]:
    name = clean_text(canonical)
    if not name:
        raise ValueError("canonical 不能为空")
    with _LOCK:
        release = load_release(root)
        characters = [
            item for item in release["characters"] if clean_text(item.get("canonical")) != name
        ]
        if len(characters) == len(release["characters"]):
            raise FileNotFoundError(f"角色不存在：{name}")
        manifest = _release_manifest(
            release["manifest"], characters, release["terms"], "", f"角色删除：{name}"
        )
        save_release(characters, release["terms"], manifest, root, bump=True)
    return {
        "ok": True,
        "deleted": name,
        "revision": current_revision(root),
        "manifest": manifest,
    }


def save_release_term(
    item: dict[str, Any],
    root: str | Path | None = None,
) -> dict[str, Any]:
    """新增 / 更新机制或专名术语（支持重命名防冲突）。"""
    with _LOCK:
        release = load_release(root)
        _attach_context_sources(
            release["characters"], release["terms"], load_context_sources(root)
        )
        terms = release["terms"]
        old_src = clean_text(item.get("old_src") or item.get("original_src"))
        src = clean_text(item.get("src") or item.get("source"))
        if not src:
            raise ValueError("src 不能为空")
        if old_src and old_src != src and any(
            clean_text(row.get("src")) == src for row in terms
        ):
            raise ValueError(f"术语已存在：{src}")
        existing = next(
            (
                row
                for row in terms
                if clean_text(row.get("src")) in {src, old_src or src}
            ),
            None,
        )
        merged_source = dict(existing or {})
        merged_source.update({key: value for key, value in item.items() if value is not None})
        # 译名必须有来源：显式传入，或沿用已存在的条目；两者都没有就报错，
        # 绝不把原文当成译名写进词库。
        resolved_target = clean_text(item.get("target")) or clean_text(
            merged_source.get("target")
        )
        if not resolved_target:
            raise ValueError(f"术语「{src}」缺少译名 target：新建必须显式提供")
        resolved_domain = (
            clean_text(item.get("domain"))
            or clean_text(merged_source.get("domain"))
            or "机制"
        )
        normalized = normalize_term(
            {
                "src": src,
                "target": resolved_target,
                "domain": resolved_domain,
                "ambiguous_reason": item.get(
                    "ambiguous_reason", merged_source.get("ambiguous_reason")
                ),
                "translation_note": translation_note_of(item)
                or translation_note_of(merged_source),
                "contexts": item.get("contexts", merged_source.get("contexts")),
                "context_sources": item.get(
                    "context_sources", merged_source.get("context_sources")
                ),
                "status": item.get("status", merged_source.get("status")),
            }
        )
        if normalized["domain"] not in TERM_DOMAINS:
            raise ValueError("domain 必须为 机制 或 专名")
        if existing is None:
            terms.append(normalized)
        else:
            index = next(i for i, row in enumerate(terms) if row is existing)
            terms[index] = normalized
        manifest = _release_manifest(
            release["manifest"],
            release["characters"],
            terms,
            "",
            f"术语保存：{src}",
        )
        save_release(release["characters"], terms, manifest, root, bump=True)
        return {
            "ok": True,
            "item": normalized,
            "revision": current_revision(root),
            "manifest": manifest,
        }


def delete_release_term(
    src: str,
    root: str | Path | None = None,
) -> dict[str, Any]:
    name = clean_text(src)
    if not name:
        raise ValueError("src 不能为空")
    with _LOCK:
        release = load_release(root)
        terms = [item for item in release["terms"] if clean_text(item.get("src")) != name]
        if len(terms) == len(release["terms"]):
            raise FileNotFoundError(f"术语不存在：{name}")
        manifest = _release_manifest(
            release["manifest"], release["characters"], terms, "", f"术语删除：{name}"
        )
        save_release(release["characters"], terms, manifest, root, bump=True)
    return {
        "ok": True,
        "deleted": name,
        "revision": current_revision(root),
        "manifest": manifest,
    }


def _find_draft_row(
    draft: dict[str, Any], category: str, src: str
) -> tuple[list[dict[str, Any]], dict[str, Any]] | tuple[None, None]:
    """在发布层镜像里按分类 + 原文找行；找不到再跨分类按原文找。"""
    characters = draft["characters"]
    terms = draft["terms"]
    primary = characters if category == "角色" else terms
    # 优先找活跃行；_deleted 只是待发布删除的墓碑，不能拿来承接编辑。
    for allow_deleted in (False, True):
        for row in primary:
            if row.get("_deleted") and not allow_deleted:
                continue
            if clean_text(row.get("canonical") or row.get("src")) == src:
                return primary, row
    for allow_deleted in (False, True):
        for bucket in (characters, terms):
            for row in bucket:
                if row.get("_deleted") and not allow_deleted:
                    continue
                if clean_text(row.get("canonical") or row.get("src")) == src:
                    return bucket, row
    return None, None


def _save_history_item(
    item: dict[str, Any],
    category: str,
    src: str,
    old_src: str,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """把历史条目的编辑写进发布层镜像（不碰 data/release/）。"""
    with _LOCK:
        draft = load_release_draft(root)
        old_category = clean_text(item.get("old_category")) or category
        bucket, row = _find_draft_row(draft, old_category, old_src)
        if row is None:
            bucket, row = _find_draft_row(draft, category, src)
        # 改原文时目标分类里不能已有同名词条：历史上允许把
        # 「[毎月]エナドリ」改成「エナドリ」，结果和原有的「エナドリ」
        # 在镜像里并排存在，审定页显示成两张同原文卡片。
        target_bucket = draft["characters"] if category == "角色" else draft["terms"]
        ensure_unique(target_bucket, category, src, exclude=row)
        base = dict(row or {})
        base.pop("_deleted", None)
        fields = merge_review_fields(
            base, item, category=category, src=src, default_status="approved"
        )
        if category == "角色":
            normalized = normalize_character({"canonical": src, **fields})
        else:
            normalized = normalize_term({"src": src, "domain": category, **fields})
        # 改过原文时记下最初的写法：镜像里只剩新原文，审定页要靠它显示
        # 「原词 旧 → 新」。重复改名保留最早的那次，不跟着一路改写。
        if old_src and old_src != src:
            normalized["_src_from"] = clean_text(
                (row or {}).get("_src_from")
            ) or old_src
        elif row and row.get("_src_from"):
            normalized["_src_from"] = clean_text(row["_src_from"])
        if bucket is not None and row is not None and old_category == category:
            bucket[bucket.index(row)] = normalized
        else:
            if bucket is not None and row is not None:
                bucket.remove(row)
            (draft["characters"] if category == "角色" else draft["terms"]).append(
                normalized
            )
        save_release_draft(draft, root)
        bump_revision(get_project_root(root))
    return {
        "ok": True,
        "item": normalized,
        "revision": current_revision(root),
        "draft": True,
    }


def delete_history_items(
    items: Iterable[dict[str, Any]],
    root: str | Path | None = None,
) -> dict[str, Any]:
    """批量标记历史词条删除：只写 release-draft，不碰 data/release。

    与单条 ``delete_review_item`` 相同语义，只是把 117 条这种批量操作
    收进一次读写。删除标记仍由审定页「写入词表」统一发布。
    """
    wanted: list[tuple[str, str]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        category = clean_text(item.get("category"))
        src = clean_text(item.get("src") or item.get("canonical"))
        if category not in CATEGORIES or not src:
            continue
        wanted.append((category, src))
    if not wanted:
        raise ValueError("批量删除缺少 category / src")

    marked: list[dict[str, str]] = []
    already: list[dict[str, str]] = []
    missing: list[dict[str, str]] = []
    with _LOCK:
        draft = load_release_draft(root)
        release: dict[str, Any] | None = None
        for category, src in wanted:
            bucket = draft["characters"] if category == "角色" else draft["terms"]
            key = "canonical" if category == "角色" else "src"
            row = next(
                (
                    candidate
                    for candidate in bucket
                    if clean_text(candidate.get(key) or candidate.get("src")) == src
                    and not candidate.get("_deleted")
                ),
                None,
            )
            if row is not None:
                row["_deleted"] = True
                row.pop("_conflict", None)
                marked.append({"category": category, "src": src})
                continue
            if any(
                clean_text(candidate.get(key) or candidate.get("src")) == src
                and candidate.get("_deleted")
                for candidate in bucket
            ):
                already.append({"category": category, "src": src})
                continue
            # 镜像还没同步到这条时，从只读 release 补一个 tombstone。
            if release is None:
                release = load_release(root)
            source = next(
                (
                    candidate
                    for candidate in (
                        release["characters"] if category == "角色" else release["terms"]
                    )
                    if clean_text(candidate.get(key) or candidate.get("src")) == src
                ),
                None,
            )
            if source is None:
                missing.append({"category": category, "src": src})
                continue
            tombstone = dict(source)
            tombstone["_deleted"] = True
            bucket.append(tombstone)
            marked.append({"category": category, "src": src})
        if marked:
            save_release_draft(draft, root)
            bump_revision(get_project_root(root))
    return {
        "ok": True,
        "deleted": len(marked),
        "items": marked,
        "already_deleted": already,
        "missing": missing,
        "revision": current_revision(root),
    }


def _delete_history_item(
    category: str, src: str, root: str | Path | None = None
) -> dict[str, Any]:
    """在草稿层的历史条目改动区（release-draft.json）里标记删除；发布时才从词库移除。

    该文件位于 data/staging/，但整份镜像已发布词库，改动会在写入词表时整批生效，
    只供审定页人工操作；脚本 / AI 批量处理应写 data/staging/batches/。
    """
    with _LOCK:
        draft = load_release_draft(root)
        bucket, row = _find_draft_row(draft, category, src)
        if row is None:
            raise FileNotFoundError(f"条目不存在：{src}")
        row["_deleted"] = True
        save_release_draft(draft, root)
        bump_revision(get_project_root(root))
    return {
        "ok": True,
        "deleted": src,
        "revision": current_revision(root),
        "draft": True,
    }


def save_review_item(
    item: dict[str, Any],
    root: str | Path | None = None,
) -> dict[str, Any]:
    """审定页统一保存：按 ``origin`` 分流。

    * ``staging`` → 直接写草稿批次（本来就隔离）；
    * ``history`` → **不写词库**，只把改动记进 ``data/staging/edits.json``。
      词库 ``data/release/`` 是上游基线，并入时才应用改动。

    历史条目跨大类改分类（角色 ↔ 术语）时，记成「删旧 + 建新」两条改动。
    """
    if not isinstance(item, dict):
        raise ValueError("词条必须为 JSON 对象")
    origin = clean_text(item.get("origin"))
    category = clean_text(item.get("category"))
    src = clean_text(item.get("src") or item.get("canonical"))
    old_src = clean_text(item.get("old_src")) or src
    if not src:
        raise ValueError("原文不能为空")
    if origin == "history":
        return _save_history_item(
            item, category=category, src=src, old_src=old_src, root=root
        )
    candidate_id = clean_text(item.get("id"))
    if not candidate_id:
        raise ValueError("草稿缺少 id")
    updates = [
        {
            "id": candidate_id,
            "category": category,
            "src": src,
            "target": clean_text(item.get("target")),
                "ambiguous_reason": clean_text(item.get("ambiguous_reason")),
            "translation_note": translation_note_of(item),
            "related": item.get("related") or [],
        }
    ]
    if item.get("status"):
        updates[0]["status"] = clean_text(item["status"])
    return update_candidates(updates, root=root)


def delete_review_item(
    item: dict[str, Any],
    root: str | Path | None = None,
) -> dict[str, Any]:
    """审定页统一删除：按 ``origin`` 分流。

    历史条目**不直接删词库**，只记一条 ``delete`` 改动，并入时才真正移除。
    """
    origin = clean_text(item.get("origin"))
    if origin == "history":
        category = clean_text(item.get("category"))
        src = clean_text(item.get("canonical") or item.get("src"))
        if not category or not src:
            raise ValueError("缺少分类或原文，无法删除")
        return _delete_history_item(category, src, root=root)
    return delete_candidate(clean_text(item.get("id")), root=root)


def discard_edit(
    category: str, src: str, root: str | Path | None = None
) -> dict[str, Any]:
    """撤销某条历史条目的草稿改动（含删除），恢复成发布词库的值。"""
    with _LOCK:
        draft = load_release_draft(root)
        bucket, row = _find_draft_row(draft, category, src)
        if row is None:
            return {"ok": False, "message": "没有找到可撤销的改动"}
        release = load_release(root)
        base_category = ""
        base_row: dict[str, Any] | None = None
        for item in release["characters"]:
            if clean_text(item.get("canonical")) == src:
                base_category, base_row = "角色", item
                break
        if base_row is None:
            for item in release["terms"]:
                if clean_text(item.get("src")) == src:
                    base_category = clean_text(item.get("domain")) or "机制"
                    base_row = item
                    break
        if base_row is None:
            bucket.remove(row)
        elif base_category == category:
            bucket[bucket.index(row)] = dict(base_row)
        else:
            bucket.remove(row)
            target = (
                draft["characters"] if base_category == "角色" else draft["terms"]
            )
            target.append(dict(base_row))
        save_release_draft(draft, root)
        bump_revision(get_project_root(root))
    return {
        "ok": True,
        "discarded": {"category": category, "src": src},
        "revision": current_revision(root),
    }


def _release_snapshot(
    category: str, src: str, root: str | Path | None = None
) -> dict[str, Any] | None:
    """取词库里某条目的当前值，作为改动的 ``before`` 基线。"""
    release = load_release(root)
    if category == "角色":
        for row in release["characters"]:
            if clean_text(row.get("canonical")) == src:
                return dict(row)
        return None
    for row in release["terms"]:
        if clean_text(row.get("src")) == src:
            return dict(row)
    return None


def _record_history_edit(
    item: dict[str, Any],
    category: str,
    src: str,
    old_src: str,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """把一次历史条目编辑记成改动，不触碰 ``data/release/``。

    改分类记成**一条** ``update``，``changes`` 里带 ``category`` 字段，
    不再拆成「删旧 + 增新」——那样在视图里会变成两条互不相干的记录，
    用户看不出「同一条目换了分类」。
    """
    old_category = clean_text(item.get("old_category")) or category
    crossed = bool(old_category) and old_category != category
    after: dict[str, Any] = {
        "target": clean_text(item.get("target")),
        "translation_note": translation_note_of(item),
        "ambiguous_reason": clean_text(item.get("ambiguous_reason")),
    }
    if item.get("status"):
        after["status"] = clean_text(item["status"])
    if category == "角色":
        # related 是关联角色列表：独立条目也要能编辑保存。
        after["related"] = [
            clean_text(value)
            for value in item.get("related") or []
            if clean_text(value) and clean_text(value) != src
        ]
    else:
        after["domain"] = category

    before = _release_snapshot(old_category if crossed else category, old_src, root)
    # 改动后归属的新分类，供并入时把条目搬到正确的列表。
    after["_category"] = category
    if crossed:
        after["_old_category"] = old_category

    # 连续改分类会不断换 key，导致同一原文留下多条记录（角色→机制→专名
    # 会留下「角色→机制」和「机制→专名」两条）。这里先找出该原文此前的
    # 改动，沿用最早的基线快照与最初来源分类，再把旧记录删掉。
    origin_category = old_category if crossed else ""
    origin_src = old_src if crossed else ""
    with _LOCK:
        edits = load_edits(root)
        stale_keys = [
            key
            for key, row in edits.items()
            if key != _edit_key(category, src)
            and (
                (clean_text(row.get("src")) == clean_text(src))
                or (
                    clean_text(row.get("source_src")) == clean_text(old_src)
                    and clean_text(old_src)
                )
            )
        ]
        for key in stale_keys:
            stale = edits[key]
            # 最早的那份 before 才是相对词库基线的真实差异。
            if stale.get("before") is not None:
                before = stale["before"]
            if clean_text(stale.get("source_category")):
                origin_category = clean_text(stale["source_category"])
                origin_src = clean_text(stale.get("source_src")) or old_src
            elif clean_text(stale.get("category")) and crossed:
                origin_category = clean_text(stale["category"])
            edits.pop(key, None)
        if stale_keys:
            save_edits(edits, root)

    # 改回原分类：来源分类与目标分类相同，等于「没有跨类」，
    # 不能再带 source_category——否则 record_edit 的「改回原值即撤销」会被跳过。
    if clean_text(origin_category) == clean_text(category):
        origin_category = ""
        origin_src = ""
        after.pop("_old_category", None)

    result = record_edit(
        category=category,
        src=src,
        action="update",
        before=before,
        after=after,
        root=root,
        source_category=origin_category,
        source_src=origin_src,
    )
    if crossed and origin_category:
        result["migrated"] = {"from": old_category, "to": category, "src": old_src}
    return result


def save_release_item(
    item: dict[str, Any],
    root: str | Path | None = None,
) -> dict[str, Any]:
    """词库页的新增/编辑：写入发布层镜像，发布时才回写 data/release/。"""
    category = clean_text(item.get("category") or item.get("kind"))
    canonical = clean_text(item.get("canonical") or item.get("src"))
    if not canonical:
        raise ValueError("原文不能为空")
    if category not in CATEGORIES:
        raise ValueError("分类必须为 角色 / 机制 / 专名")
    old_src = clean_text(item.get("old_canonical") or item.get("old_src")) or canonical
    return _save_history_item(
        item, category=category, src=canonical, old_src=old_src, root=root
    )


def delete_release_item(
    kind: str = "",
    src: str = "",
    canonical: str = "",
    root: str | Path | None = None,
) -> dict[str, Any]:
    """词库页删除：在发布层镜像里标删除，发布时才真正移除。"""
    category = clean_text(kind)
    name = clean_text(canonical or src)
    if not name:
        raise ValueError("缺少 kind / src / canonical")
    if category not in CATEGORIES:
        category = "角色" if canonical else "专名"
    return _delete_history_item(category, name, root=root)


# ---------------------------------------------------------------------------
# staging
# ---------------------------------------------------------------------------


_BATCH_FILE_RE = re.compile(
    r"^batch_(\d+)_[0-9A-Za-z_\-\u4e00-\u9fff]*\.json$"
)
_TAG_DROP_RE = re.compile(r"[^0-9A-Za-z_\-\u4e00-\u9fff]+")
_INTERNAL_STAGING_KEYS = ("_batch_file",)


def _is_staging_file_name(name: str) -> bool:
    text = clean_text(name)
    if not text or "/" in text or "\\" in text or ".." in text:
        return False
    return bool(_BATCH_FILE_RE.match(text))


def _staging_file_path(name: str, root: str | Path | None = None) -> Path:
    return staging_batches_dir(root) / name


def _staging_batch_files(root: str | Path | None = None) -> list[Path]:
    """按文件名升序返回全部自增批次文件。"""
    folder = staging_batches_dir(root)
    if not folder.is_dir():
        return []
    return sorted(
        (path for path in folder.glob("batch_*.json") if path.is_file()),
        key=lambda path: path.name,
    )


def _batch_index_of(name: str) -> int:
    match = _BATCH_FILE_RE.match(clean_text(name))
    return int(match.group(1)) if match else -1


def _safe_batch_tag(tag: str) -> str:
    """把文档名 / 任务名压成文件名安全的短标签。"""
    text = Path(str(tag or "").replace("\\", "/")).name
    text = _TAG_DROP_RE.sub("_", text).strip("_-")
    return text[:32]


def next_batch_name(root: str | Path | None = None, tag: str = "") -> str:
    """自增批次文件名：``batch_NNNN_YYYYMMDD_<safe_tag>.json``（防多人合并冲突）。"""
    index = 1
    for path in _staging_batch_files(root):
        current = _batch_index_of(path.name)
        if current >= index:
            index = current + 1
    label = _safe_batch_tag(tag) or "shared"
    stamp = datetime.now().strftime("%Y%m%d")
    folder = staging_batches_dir(root)
    while True:
        name = f"batch_{index:04d}_{stamp}_{label}.json"
        if not (folder / name).exists():
            return name
        index += 1


def _public_staging_row(item: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value for key, value in item.items() if key not in _INTERNAL_STAGING_KEYS
    }


def _read_staging_rows(
    path: Path, batch_file: str
) -> list[dict[str, Any]]:
    payload = _read_json(path, empty_staging())
    rows = _as_dict_list(payload, "candidates")
    return [{**row, "_batch_file": batch_file} for row in rows]


def _write_staging_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    """写回单个批次文件；空批次自动删除，不留空壳。"""
    payload_rows = [_public_staging_row(row) for row in rows]
    if payload_rows:
        _write_json(path, {"candidates": payload_rows})
        return
    if path.exists():
        path.unlink()


# ---------------------------------------------------------------------------
# 历史词库条目的本地改动（文件隔离）
# ---------------------------------------------------------------------------
#
# 设计要点：
#   * ``data/release/`` 是上游拉取的基线，本地**永不直接写**；
#   * 对历史条目的编辑 / 删除记在 ``data/staging/edits.json``；
#   * 审定页读取时把 edits 叠加到基线上显示，看到的是改动后的值；
#   * 只有「并入词库」才把 edits 应用到 ``data/release/`` 并清空；
#   * 不保留历史版本：同一 ``(category, src)`` 只留最新一次改动。


def _edit_key(category: str, src: str) -> str:
    return f"{clean_text(category)}::{clean_text(src)}"


def load_edits(root: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """读取历史条目改动表，键为 ``分类::原文``。"""
    path = staging_edits_path(root)
    payload = _read_json(path, {})
    if not isinstance(payload, dict):
        return {}
    rows = payload.get("edits")
    if not isinstance(rows, list):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        category = clean_text(row.get("category"))
        src = clean_text(row.get("src"))
        if not category or not src:
            continue
        result[_edit_key(category, src)] = row
    return result


def save_edits(edits: dict[str, dict[str, Any]], root: str | Path | None = None) -> None:
    """写回改动表；空表时删除文件，保持工作区干净。"""
    path = staging_edits_path(root)
    rows = [row for row in edits.values() if isinstance(row, dict)]
    if not rows:
        if path.is_file():
            path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(path, {"edits": rows})


# ---------------------------------------------------------------------------
# 发布词库的发布层镜像（release-draft.json）
# ---------------------------------------------------------------------------
#
# 历史词库不再用「基线 + edits.json 增量」的双源模型：首次进入审定页时把
# data/release/ 全量导入草稿层，之后的编辑、删除、改分类、改原文都直接改
# 这份工作副本；「写入词表」时才整体回写 data/release/。
# Matcher 仍只读 data/release/，所以发布前改动不会影响翻译。

_DRAFT_VERSION = 2


def release_draft_path(root: str | Path | None = None) -> Path:
    return staging_edits_path(root).parent / "release-draft.json"


def _row_hash(row: dict[str, Any]) -> str:
    """行内容指纹：忽略以下划线开头的内部标记与审核期来源信息。"""
    payload = {
        key: value
        for key, value in row.items()
        if not str(key).startswith("_") and key != "context_sources"
    }
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def _release_base_fingerprint(root: str | Path | None = None) -> list:
    base = release_dir(root)
    return [
        list(part)
        for part in _fingerprint(
            [base / "characters.json", base / "terms.json", base / "manifest.json"]
        )
    ]


def _draft_base_hashes(release: dict[str, Any]) -> dict[str, dict[str, str]]:
    return {
        "characters": {
            clean_text(item.get("canonical")): _row_hash(item)
            for item in release["characters"]
            if clean_text(item.get("canonical"))
        },
        "terms": {
            clean_text(item.get("src")): _row_hash(item)
            for item in release["terms"]
            if clean_text(item.get("src"))
        },
    }


def _draft_from_release(root: str | Path | None = None) -> dict[str, Any]:
    release = load_release(root)
    # 把旁路表里的语境来源挂回镜像行，历史条目因此仍能显示来源。
    _attach_context_sources(
        release["characters"], release["terms"], load_context_sources(root)
    )
    return {
        "version": _DRAFT_VERSION,
        "imported_at": now_iso(),
        "base_revision": current_revision(root),
        "base_fingerprint": _release_base_fingerprint(root),
        "base_hashes": _draft_base_hashes(release),
        "characters": [dict(item) for item in release["characters"]],
        "terms": [dict(item) for item in release["terms"]],
    }


def save_release_draft(
    draft: dict[str, Any], root: str | Path | None = None
) -> None:
    path = release_draft_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(path, draft)


def reset_release_draft(root: str | Path | None = None) -> None:
    path = release_draft_path(root)
    if path.is_file():
        path.unlink()


def load_release_draft(root: str | Path | None = None) -> dict[str, Any]:
    """读取发布层镜像；首次自动导入，并在发布词库被外部修改时自动同步。"""
    path = release_draft_path(root)
    if path.is_file():
        payload = _read_json(path, None)
        if isinstance(payload, dict):
            version = payload.get("version")
            if version == _DRAFT_VERSION:
                draft = _refresh_draft(payload, root)
                if _attach_draft_context_sources(draft, root):
                    save_release_draft(draft, root)
                return draft
            if version == 1:
                # 旧副本没有基线指纹：以当前发布词库为基线升级。
                release = load_release(root)
                payload["version"] = _DRAFT_VERSION
                payload["base_fingerprint"] = _release_base_fingerprint(root)
                payload["base_hashes"] = _draft_base_hashes(release)
                _attach_draft_context_sources(payload, root)
                save_release_draft(payload, root)
                return payload
    draft = _draft_from_release(root)
    _migrate_edits_to_draft(draft, root)
    save_release_draft(draft, root)
    return draft


def _refresh_draft(
    draft: dict[str, Any], root: str | Path | None = None
) -> dict[str, Any]:
    """发布词库在外部（git pull / 脚本）变化后，自动把差异合并进副本。"""
    current = _release_base_fingerprint(root)
    if draft.get("base_fingerprint") == current:
        return draft
    release = load_release(root)
    with _LOCK:
        _sync_draft_with_release(draft, release)
        draft["base_fingerprint"] = current
        save_release_draft(draft, root)
    return draft


def _sync_draft_with_release(
    draft: dict[str, Any], release: dict[str, Any]
) -> bool:
    """三方合并：基线哈希 + 本地副本 + 最新发布词库。

    本地没改过的行跟随外部；本地改过且外部也改了的行保留本地并标
    ``_conflict``，避免自动同步静默覆盖任何一方的改动。
    """
    current = _draft_base_hashes(release)
    base = draft.get("base_hashes") or {}
    changed = False
    for kind, key_field in (("characters", "canonical"), ("terms", "src")):
        rel_rows = {
            clean_text(item.get(key_field)): item
            for item in release[kind]
            if clean_text(item.get(key_field))
        }
        rows = draft[kind]
        index = {
            clean_text(item.get(key_field)): item
            for item in rows
            if clean_text(item.get(key_field))
        }
        other_rows = draft["terms"] if kind == "characters" else draft["characters"]
        other_key = "src" if kind == "characters" else "canonical"
        other_index = {
            clean_text(item.get(other_key)): item
            for item in other_rows
            if clean_text(item.get(other_key))
        }
        # 本地改过原文的行：外部词库里仍是旧原文，按旧键回填会把改名结果
        # 复活成第二条（「暴走」与「暴走Z」并存）。这里先把旧原文登记出来，
        # 让下面的补行逻辑认得「它只是改了名，不是没了」。
        renamed_from = {
            clean_text(item.get("_src_from")): item
            for item in rows
            if clean_text(item.get("_src_from"))
        }
        base_map = base.get(kind) or {}
        for key, rel_row in rel_rows.items():
            row = index.get(key)
            if row is None:
                if other_index.get(key) is not None:
                    # 本地已把它改到另一个分类，不要按外部旧分类复活。
                    continue
                if key in renamed_from:
                    # 本地把它改名了：不是缺失，是换了键，别补回旧原文。
                    continue
                rows.append(dict(rel_row))
                changed = True
                continue
            if row.get("_deleted"):
                # 本地删除优先，外部更新不复活它。
                continue
            base_hash = base_map.get(key)
            rel_hash = _row_hash(rel_row)
            if _row_hash(row) == base_hash:
                if rel_hash != base_hash:
                    rows[rows.index(row)] = dict(rel_row)
                    changed = True
            elif rel_hash != base_hash:
                row["_conflict"] = True
                changed = True
        for key in list(base_map):
            if key in rel_rows:
                continue
            row = index.get(key)
            if row is None:
                continue
            if row.get("_deleted") or _row_hash(row) == base_map.get(key):
                rows.remove(row)
                changed = True
            else:
                row["_conflict"] = True
                changed = True
    draft["base_hashes"] = current
    return changed


def _migrate_edits_to_draft(
    draft: dict[str, Any], root: str | Path | None = None
) -> None:
    """把旧 edits.json 合并进发布层镜像，然后归档旧文件。"""
    edits = load_edits(root)
    if not edits:
        return
    characters = [dict(item) for item in draft["characters"]]
    terms = [dict(item) for item in draft["terms"]]
    _apply_pending_edits(characters, terms, root)
    # 删除的条目保留成灰行（tombstone），审定页才能显示并撤销。
    for edit in edits.values():
        if clean_text(edit.get("action")) != "delete":
            continue
        before = edit.get("before") or {}
        category = clean_text(edit.get("source_category")) or clean_text(
            edit.get("category")
        )
        if not before or category not in CATEGORIES:
            continue
        tomb = dict(before)
        tomb["_deleted"] = True
        (characters if category == "角色" else terms).append(tomb)
    draft["characters"] = characters
    draft["terms"] = terms
    path = staging_edits_path(root)
    if path.is_file():
        archive = path.with_name(
            f"edits.migrated-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
        )
        try:
            path.replace(archive)
        except OSError:
            try:
                path.unlink()
            except OSError:
                pass


def _draft_fingerprint(root: str | Path | None = None) -> tuple:
    path = release_draft_path(root)
    try:
        stat = path.stat()
        return (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (str(path), 0, 0)


def record_edit(
    category: str,
    src: str,
    action: str,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    root: str | Path | None = None,
    source_category: str = "",
    source_src: str = "",
) -> dict[str, Any]:
    """记录一条历史条目改动（同一原文只保留最新一次）。

    ``action`` 为 ``update`` 或 ``delete``。``before`` 是改动前的值，
    用于并入时对比；``after`` 是改动后的值（删除时为 None）。

    ``source_category`` / ``source_src`` 用于「改分类」：改动记在新分类下，
    但基线条目还在旧分类里，并入时据此找到并搬移原条目。
    """
    if action not in {"update", "delete"}:
        raise ValueError("action 必须为 update 或 delete")
    with _LOCK:
        edits = load_edits(root)
        key = _edit_key(category, src)
        existing = edits.get(key) or {}
        # 已有改动时沿用最初的 before，保证对比的是「相对上游基线」的差异。
        baseline = existing.get("before") if existing.get("before") is not None else before
        entry = {
            "category": clean_text(category),
            "src": clean_text(src),
            "action": action,
            "before": baseline,
            "after": after,
            "changed_at": now_iso(),
        }
        if source_category:
            entry["source_category"] = clean_text(source_category)
            entry["source_src"] = clean_text(source_src) or clean_text(src)
        elif existing.get("source_category"):
            entry["source_category"] = existing["source_category"]
            entry["source_src"] = existing.get("source_src") or clean_text(src)
        # 删除后又改回原值：撤销这条改动，回到干净状态。
        if action == "update" and not entry.get("source_category") and _same_payload(baseline, after):
            edits.pop(key, None)
        else:
            edits[key] = entry
        save_edits(edits, root)
        bump_revision(get_project_root(root))
        return {"ok": True, "edit": entry, "count": len(edits)}


def _same_payload(left: Any, right: Any) -> bool:
    """比较两份词条内容是否一致。

    只比较 ``right``（改动后）里出现的字段：``after`` 是精简后的字段集合，
    若拿它跟完整词条比，``before`` 独有的 contexts / src 等会被误判成差异。
    """
    if not isinstance(left, dict) or not isinstance(right, dict):
        return left == right
    for key, b in right.items():
        # 下划线开头的字段是内部标记（_category / _old_category），不参与内容比较。
        if key.startswith("_") or key in {"updated_at", "row_id", "seq", "origin", "id", "related_count"}:
            continue
        a = left.get(key)
        if isinstance(a, list) or isinstance(b, list):
            if _normalize_list(a) != _normalize_list(b):
                return False
        elif isinstance(a, bool) or isinstance(b, bool):
            # 布尔字段不能走 clean_text：None→"" 与 False→"False" 会被误判成差异。
            if as_bool(a) != as_bool(b):
                return False
        elif clean_text(a) != clean_text(b):
            return False
    return True


def _normalize_list(value: Any) -> list[Any]:
    """列表比较用的规范化：别称按 src 排序，避免顺序不同被当成改动。"""
    items = list(value or [])
    if items and all(isinstance(item, dict) for item in items):
        return sorted(
            (dict(item) for item in items),
            key=lambda item: str(item.get("src") or ""),
        )
    return items


def apply_edits_to_row(
    row: dict[str, Any], edits: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """把改动叠加到一行审定视图上，返回叠加后的副本。

    改分类的条目记在新分类下，但视图行还在旧分类里：先按本行
    ``(分类, 原文)`` 精确命中，未命中再扫一遍找 ``source_category``
    指向本行的改动（即「这条被改成别的分类了」）。
    """
    category = clean_text(row.get("category"))
    src = clean_text(row.get("canonical") or row.get("src"))
    edit = edits.get(_edit_key(category, src))
    if not edit:
        for candidate in edits.values():
            if (
                clean_text(candidate.get("source_category")) == category
                and clean_text(candidate.get("source_src")) == src
            ):
                edit = candidate
                break
    if not edit:
        return row
    merged = dict(row)
    merged["_edit_action"] = edit.get("action")
    merged["_edit_before"] = edit.get("before")
    merged["_edit_changed_at"] = edit.get("changed_at")
    if edit.get("action") == "delete":
        merged["_edit_deleted"] = True
        return merged
    after = edit.get("after") or {}
    for field in ("target", "translation_note", "ambiguous", "ambiguous_reason", "status"):
        if field in after:
            merged[field] = after[field]
    if isinstance(after.get("related"), list):
        merged["related"] = [
            clean_text(value) for value in after["related"] if clean_text(value)
        ]
    # 改分类：行跟着搬到新分类，供前端显示「角色 → 机制」。
    new_category = clean_text(after.get("_category")) or clean_text(edit.get("category"))
    if new_category and new_category != category:
        merged["category"] = new_category
        merged["domain"] = new_category if new_category != "角色" else merged.get("domain")
        merged["_edit_category_from"] = category
        merged["row_id"] = f"{new_category}::{src}"
        merged["id"] = f"rel::{new_category}::{src}"
    return merged


def load_staging(root: str | Path | None = None) -> dict[str, Any]:
    """合并全部批次文件（按文件名升序），按 id 去重。

    后读取者覆盖先读取者：批次按文件名升序叠加。
    """
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    sources = [(path, path.name) for path in _staging_batch_files(root)]
    for path, batch_file in sources:
        for row in _read_staging_rows(path, batch_file):
            row_id = clean_text(row.get("id"))
            if not row_id:
                continue
            if row_id not in merged:
                order.append(row_id)
            merged[row_id] = row
    return {"candidates": [merged[row_id] for row_id in order]}


def save_staging(
    payload: dict[str, Any],
    root: str | Path | None = None,
    bump: bool = True,
) -> dict[str, Any]:
    """兼容入口：把候选列表按其来源批次写回；无来源的新条目落到新批次。"""
    candidates = [
        item for item in _as_dict_list(payload, "candidates") if isinstance(item, dict)
    ]
    touched = {
        clean_text(item.get("_batch_file"))
        for item in candidates
        if clean_text(item.get("_batch_file"))
    }
    return _persist_staging(candidates, root, touched=touched, bump=bump)


def _persist_staging(
    candidates: list[dict[str, Any]],
    root: str | Path | None = None,
    touched: Iterable[str] = (),
    new_tag: str = "",
    bump: bool = True,
) -> dict[str, Any]:
    """按来源批次原地写回；新条目统一进一个新批次文件。"""
    groups: dict[str, list[dict[str, Any]]] = {}
    fresh: list[dict[str, Any]] = []
    for item in candidates:
        name = clean_text(item.get("_batch_file"))
        if name and _is_staging_file_name(name):
            groups.setdefault(name, []).append(item)
        else:
            fresh.append(item)
    if fresh:
        groups.setdefault(next_batch_name(root, new_tag), []).extend(fresh)
    for name in touched:
        if _is_staging_file_name(name):
            groups.setdefault(name, [])
    for name, rows in groups.items():
        _write_staging_rows(_staging_file_path(name, root), rows)
    revision = _bump(root) if bump else current_revision(root)
    return {"revision": revision}


def _merge_source_doc(old: str, new: str) -> str:
    docs: list[str] = []
    for value in (old, new):
        for part in re.split(r"[；;|]", value or ""):
            text = part.strip()
            if text and text not in docs:
                docs.append(text)
    return "；".join(docs)


def _merge_related(old: list[str], new: list[str], src: str) -> list[str]:
    merged: list[str] = []
    for value in [*old, *new]:
        text = clean_text(value)
        if text and text != src and text not in merged:
            merged.append(text)
    return merged


def append_candidates(
    items: Iterable[dict[str, Any]],
    doc_name: str = "",
    root: str | Path | None = None,
    apply_noise: bool = True,
    task_id: str = "",
    extra_characters: Iterable[str] | None = None,
) -> dict[str, Any]:
    """按 ``(category, src)`` 增量追加草稿；重复项保留人工修改并合并语境。"""
    raw_items = [item for item in items or [] if isinstance(item, dict)]
    normalized = [
        normalize_candidate(item, doc_name=doc_name, task_id=task_id) for item in raw_items
    ]
    rejected: list[dict[str, Any]] = []
    if apply_noise:
        from .noise import filter_candidates

        release = load_release(root)
        normalized, rejected = filter_candidates(
            normalized,
            release["characters"],
            release["terms"],
            extra_characters=extra_characters,
        )
    added = merged = skipped_empty = 0
    touched: set[str] = set()
    with _LOCK:
        staging = load_staging(root)
        candidates = staging["candidates"]
        touched = {
            clean_text(item.get("_batch_file"))
            for item in candidates
            if clean_text(item.get("_batch_file"))
        }
        index = {
            (item.get("category"), normalize_term_key(clean_text(item.get("src")))): item
            for item in candidates
        }
        for candidate in normalized:
            src = clean_text(candidate.get("src"))
            if not src:
                skipped_empty += 1
                continue
            key = (candidate.get("category"), normalize_term_key(src))
            existing = index.get(key)
            if existing is None:
                candidates.append(candidate)
                index[key] = candidate
                added += 1
                continue
            # 人工编辑结果优先：已有非空字段不被自动结果覆盖。
            contexts = list(existing.get("contexts") or [])
            for context in candidate.get("contexts") or []:
                if context not in contexts:
                    contexts.append(context)
            existing["contexts"] = contexts[:8]
            merged_sources = dict(existing.get("context_sources") or {})
            merged_sources.update(candidate.get("context_sources") or {})
            existing["context_sources"] = normalize_context_sources(
                merged_sources, contexts[:8]
            )
            existing["source_doc"] = _merge_source_doc(
                str(existing.get("source_doc") or ""),
                str(candidate.get("source_doc") or ""),
            )
            if not existing.get("task_id") and candidate.get("task_id"):
                existing["task_id"] = candidate["task_id"]
            existing["related"] = _merge_related(
                list(existing.get("related") or []),
                list(candidate.get("related") or []),
                src,
            )
            for field in ("target", "ambiguous_reason", "translation_note"):
                if not existing.get(field) and candidate.get(field):
                    existing[field] = candidate[field]
            existing["updated_at"] = now_iso()
            merged += 1
        changed = bool(normalized)
        if changed:
            _persist_staging(
                candidates,
                root,
                touched=touched,
                new_tag=doc_name or task_id,
                bump=True,
            )
    revision = current_revision(root)
    return {
        "ok": True,
        "added": added,
        "merged": merged,
        "filtered": len(rejected),
        "skipped_empty": skipped_empty,
        "rejected": rejected,
        "total": len(candidates),
        "revision": revision,
    }


def add_candidate(
    item: dict[str, Any],
    root: str | Path | None = None,
    apply_noise: bool = False,
) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError("候选词条必须为 JSON 对象")
    if not clean_text(item.get("src") or item.get("canonical")):
        raise ValueError("src 不能为空")
    result = append_candidates(
        [item], root=root, apply_noise=apply_noise, doc_name=str(item.get("source_doc") or "")
    )
    candidate = next(
        (
            row
            for row in load_staging(root)["candidates"]
            if row.get("src") == clean_text(item.get("src") or item.get("canonical"))
            and row.get("category") == normalize_candidate(item)["category"]
        ),
        None,
    )
    result["candidate"] = candidate
    return result


def update_candidates(
    updates: Iterable[dict[str, Any]],
    root: str | Path | None = None,
) -> dict[str, Any]:
    """更新草稿：译名 / 分类 / 关联角色 / 多义 / 状态 / 原文重命名。"""
    errors: list[str] = []
    changed: list[dict[str, Any]] = []
    touched: set[str] = set()
    with _LOCK:
        staging = load_staging(root)
        candidates = staging["candidates"]
        touched = {
            clean_text(item.get("_batch_file"))
            for item in candidates
            if clean_text(item.get("_batch_file"))
        }
        by_id = {str(item.get("id")): item for item in candidates}
        for update in updates or []:
            if not isinstance(update, dict):
                continue
            candidate_id = str(update.get("id") or update.get("candidate_id") or "")
            item = by_id.get(candidate_id)
            if item is None:
                errors.append(f"未找到草稿：{candidate_id}")
                continue
            category = clean_text(update.get("category") or item.get("category"))
            src = clean_text(update.get("src") or item.get("src"))
            if not src:
                errors.append("原文 src 不能为空")
                continue
            if category not in CATEGORIES:
                errors.append(f"非法分类：{category}")
                continue
            try:
                fields = merge_review_fields(
                    item, update, category=category, src=src, default_status="pending"
                )
            except ValueError as exc:
                errors.append(str(exc))
                continue
            if find_duplicate(candidates, category, src, exclude=item) is not None:
                errors.append(f"重复草稿：{src}")
                continue
            merged = dict(item)
            merged.update(fields)
            for field in ("source_doc", "task_id"):
                if field in update:
                    merged[field] = clean_text(update[field])
            merged["category"] = category
            merged["src"] = src
            item.clear()
            item.update(merged)
            item["updated_at"] = now_iso()
            changed.append(item)
        if changed:
            _persist_staging(candidates, root, touched=touched, bump=True)
    return {
        "ok": not errors,
        "updated": len(changed),
        "errors": errors,
        "items": changed,
        "revision": current_revision(root),
    }


# 兼容别名：草稿状态机的对外名称统一为 update_staging。
update_staging = update_candidates


def delete_candidate(
    ids: str | Iterable[str],
    root: str | Path | None = None,
) -> dict[str, Any]:
    wanted = {str(ids)} if isinstance(ids, str) else {str(item) for item in ids or []}
    wanted.discard("")
    if not wanted:
        raise ValueError("ids 不能为空")
    with _LOCK:
        staging = load_staging(root)
        candidates = staging["candidates"]
        touched = {
            clean_text(item.get("_batch_file"))
            for item in candidates
            if clean_text(item.get("_batch_file"))
        }
        kept = [item for item in candidates if str(item.get("id")) not in wanted]
        deleted = len(candidates) - len(kept)
        _persist_staging(kept, root, touched=touched, bump=True)
    return {
        "ok": True,
        "deleted": deleted,
        "missing": sorted(wanted - {str(item.get("id")) for item in candidates}),
        "revision": current_revision(root),
    }


def list_staging(
    status: str = "",
    category: str = "",
    keyword: str = "",
    content_only: bool = False,
    search_fields: str | Iterable[str] | None = None,
    root: str | Path | None = None,
) -> dict[str, Any]:
    items = load_staging(root)["candidates"]
    counts = Counter(str(item.get("status") or "") for item in items)
    category_counts = Counter(str(item.get("category") or "") for item in items)
    needle = clean_text(keyword).casefold()
    filtered = [
        item
        for item in items
        if (not status or item.get("status") == status)
        and (not category or item.get("category") == category)
        and _row_matches(
            item, needle, content_only=content_only, search_fields=search_fields
        )
    ]
    if needle:
        filtered.sort(
            key=lambda item: _search_score(
                item, needle, content_only=content_only, search_fields=search_fields
            ),
            reverse=True,
        )
    return {
        "ok": True,
        "items": filtered,
        "total": len(items),
        "filtered": len(filtered),
        "counts": {
            "all": len(items),
            "pending": counts.get("pending", 0),
            "approved": counts.get("approved", 0),
            "ignored": counts.get("ignored", 0),
        },
        "categories": {
            "角色": category_counts.get("角色", 0),
            "机制": category_counts.get("机制", 0),
            "专名": category_counts.get("专名", 0),
        },
        "revision": current_revision(root),
    }


# ---------------------------------------------------------------------------
# 审定行缓存
# ---------------------------------------------------------------------------
#
# 审定列表每次请求都要把整个词库转成视图行。词库上万条时，这一步占了大头，
# 而多数请求（翻页、切筛选、轮询）词库根本没变。这里按「数据文件指纹」缓存
# 行结果：文件一动（mtime/size 变化）就自动失效，无需手工清缓存。
#
# 缓存的是只读投影，调用方拿到的是浅拷贝，可以随意改 ``seq`` 等字段。

_ROW_CACHE: dict[tuple, list[dict[str, Any]]] = {}
_ROW_CACHE_LIMIT = 8


def _fingerprint(paths: list[Path]) -> tuple:
    """文件指纹：路径 + 修改时间 + 大小，任一变化即视为失效。"""
    parts = []
    for path in paths:
        try:
            stat = path.stat()
            parts.append((str(path), stat.st_mtime_ns, stat.st_size))
        except OSError:
            parts.append((str(path), 0, 0))
    return tuple(parts)


def _release_fingerprint(root: str | Path | None = None) -> tuple:
    base = release_dir(root)
    return (
        "release",
        _fingerprint(
            [
                base / "characters.json",
                base / "terms.json",
                base / "manifest.json",
                staging_context_sources_path(root),
            ]
        ),
        _draft_fingerprint(root),
    )


def _staging_fingerprint(root: str | Path | None = None) -> tuple:
    folder = staging_batches_dir(root)
    files = sorted(folder.glob("batch_*.json")) if folder.is_dir() else []
    return ("staging", _fingerprint(files))


def _cache_rows(key: tuple, builder) -> list[dict[str, Any]]:
    """按 key 取缓存，未命中则调用 builder 并写入。

    返回**列表副本**：调用方常会往结果里 append（如 ``all_review_rows``
    合并草稿与词库行），直接给缓存本体会被越写越长。
    """
    hit = _ROW_CACHE.get(key)
    if hit is not None:
        return list(hit)
    rows = builder()
    if len(_ROW_CACHE) >= _ROW_CACHE_LIMIT:
        _ROW_CACHE.clear()
    _ROW_CACHE[key] = rows
    return list(rows)


def clear_row_cache() -> None:
    """清空审定行缓存（测试与写操作后兜底调用）。"""
    _ROW_CACHE.clear()


def _release_review_rows(root: str | Path | None = None) -> list[dict[str, Any]]:
    """把翻译词库的已发布条目转成审定视图行（origin=history）。

    本地改动叠加在基线上显示：编辑过的条目展示改动后的值并带 ``_edit_*``
    标记，已删除的条目标 ``_edit_deleted`` 由调用方过滤。

    结果按词库文件指纹缓存：翻页、切筛选、轮询都不会重复构建上万行。
    """
    return _cache_rows(
        _release_fingerprint(root), lambda: _build_release_review_rows(root)
    )


def _build_release_review_rows(root: str | Path | None = None) -> list[dict[str, Any]]:
    """把发布词库的发布层镜像转成审定视图行（origin=history）。

    行内容来自 ``release-draft.json``；与 ``data/release/`` 基线不同的行
    带 ``_edit_action="update"``，删除的行带 ``_edit_deleted``。
    """
    draft = load_release_draft(root)
    release = load_release(root)
    baseline: dict[str, tuple[str, dict[str, Any]]] = {}
    for item in release["characters"]:
        key = clean_text(item.get("canonical"))
        if key:
            baseline[key] = ("角色", item)
    for item in release["terms"]:
        key = clean_text(item.get("src"))
        if key:
            baseline[key] = (clean_text(item.get("domain")) or "机制", item)

    rows: list[dict[str, Any]] = []
    for item in draft["characters"]:
        row = _character_row(item)
        row.update(
            {
                "id": f"rel::{row['row_id']}",
                "origin": "history",
                "source_doc": "",
                "task_id": "",
            }
        )
        _mark_history_row(row, item, baseline)
        rows.append(row)
    for item in draft["terms"]:
        row = _term_row(item)
        row.update(
            {
                "id": f"rel::{row['row_id']}",
                "origin": "history",
                "related": [],
                "source_doc": "",
                "task_id": "",
            }
        )
        _mark_history_row(row, item, baseline)
        rows.append(row)
    return rows


def _mark_history_row(
    row: dict[str, Any],
    item: dict[str, Any],
    baseline: dict[str, tuple[str, dict[str, Any]]],
) -> None:
    """给发布层镜像行打上「相对发布词库改了什么」的标记。"""
    if item.get("_deleted"):
        row["_edit_action"] = "delete"
        row["_edit_deleted"] = True
        return
    key = clean_text(item.get("canonical") or item.get("src"))
    hit = baseline.get(key)
    # 改过原文的条目：镜像里只剩新写法，基线要用改名前的原文去找，
    # 否则会被当成「词库没有这条」而显示成新增，改名的对比就丢了。
    src_from = clean_text(item.get("_src_from"))
    if hit is None and src_from and src_from != key:
        hit = baseline.get(src_from)
    if hit is None:
        # 改分类或从词库外新增的历史行。
        row["_edit_action"] = "update"
        row["_is_new"] = True
        if item.get("_conflict"):
            row["_conflict"] = True
        return
    base_category, base = hit
    # 用同一套归一化字段生成基线行，避免「词库存 translation_note、镜像存
    # note」这类别名差异被误判成改动。
    base_row = (
        _character_row(base) if base_category == "角色" else _term_row(base)
    )
    # 逐字段记录改动前的值：前端靠 ``_edit_before`` 渲染「原 … → …」对比。
    # 只记录确实变化的字段，前端据此判断该给哪张卡挂「已改动」标记。
    before: dict[str, Any] = {}
    if base_category != clean_text(row.get("category")):
        row["_edit_category_from"] = base_category
        before["category"] = base_category
    # 原文改名单独记：前端在原文栏上显示「原词 旧 → 新」。
    if src_from and src_from != key:
        before["src"] = src_from
    for field in ("target", "translation_note", "status", "ambiguous", "ambiguous_reason"):
        current = clean_text(str(row.get(field) or ""))
        original = clean_text(str(base_row.get(field) or ""))
        if current != original:
            before[field] = original
    if row.get("category") == "角色" and list(row.get("related") or []) != list(
        base_row.get("related") or []
    ):
        before["related"] = list(base_row.get("related") or [])
    current_contexts = normalize_contexts(row.get("contexts"))
    base_contexts = normalize_contexts(base_row.get("contexts"))
    if current_contexts != base_contexts:
        before["contexts"] = base_contexts
    if before:
        row["_edit_action"] = "update"
        row["_edit_before"] = before
        changed = True
    else:
        changed = False
    # 三方合并留下的 _conflict 只是标记位：发布之后两边值可能已经一致。
    # 值一致就不该再提示冲突，否则用户会看到「数据已统一但仍报冲突」。
    if item.get("_conflict") and changed:
        row["_conflict"] = True


def _sort_key_literal(text: str) -> tuple[str, str]:
    """字面排序键：片假名折成平假名，让五十音顺序连贯，再按码位比较。"""
    raw = clean_text(text)
    folded = "".join(
        chr(ord(char) - 0x60) if "\u30a1" <= char <= "\u30f6" else char
        for char in unicodedata.normalize("NFKC", raw)
    )
    return (folded.casefold(), raw.casefold())


# 搜索覆盖的字段：原文 / 译名 / 翻译备注 / 多义消歧 / 关联角色 / 语境。
# 三处列表（词库页、草稿页、审定页）共用这一份，避免口径不一致。
_SEARCH_ALL_FIELDS = (
    "src",
    "canonical",
    "target",
    "translation_note",
    "ambiguous_reason",
    "related",
    "contexts",
)
_SEARCH_CONTENT_FIELDS = ("target", "translation_note", "ambiguous_reason", "contexts")
_SEARCH_FIELD_ALIASES = {
    "target": "target",
    "translation_note": "translation_note",
    "note": "translation_note",
    "ambiguous_reason": "ambiguous_reason",
    "ambiguous": "ambiguous_reason",
    "contexts": "contexts",
    "context": "contexts",
    "src": "src",
    "canonical": "canonical",
    "related": "related",
}


def _normalize_search_fields(
    fields: str | Iterable[str] | None,
) -> tuple[str, ...]:
    """把前端传来的字段名归一成 ``_SEARCH_ALL_FIELDS`` 的子集；空=全字段。"""
    if fields is None:
        return ()
    if isinstance(fields, str):
        raw = fields.split(",")
    else:
        raw = list(fields)
    result: list[str] = []
    for item in raw:
        key = clean_text(item).strip()
        field = _SEARCH_FIELD_ALIASES.get(key)
        if field and field not in result:
            result.append(field)
    return tuple(result)


def _row_matches(
    row: dict[str, Any],
    needle: str,
    *,
    content_only: bool = False,
    search_fields: str | Iterable[str] | None = None,
) -> bool:
    """关键字是否命中该行。

    ``needle`` 需已 casefold。默认搜全部字段；``search_fields`` 非空时只搜
    指定字段（译名 / 备注 / 语境 / 多义等）。``content_only`` 是旧兼容参数。
    """
    if not needle:
        return True
    selected = _normalize_search_fields(search_fields)
    if not selected:
        selected = _SEARCH_CONTENT_FIELDS if content_only else _SEARCH_ALL_FIELDS
    for field in selected:
        if field == "related":
            for name in row.get("related") or []:
                if needle in str(name or "").casefold():
                    return True
        elif field == "contexts":
            for context in row.get("contexts") or []:
                if needle in str(context).casefold():
                    return True
        elif needle in str(row.get(field) or "").casefold():
            return True
    return False


_SEARCH_FIELD_WEIGHTS = {
    "src": (100, 95, 90),
    "canonical": (100, 95, 90),
    "target": (80, 75, 70),
    "translation_note": (45, 42, 40),
    "ambiguous_reason": (35, 32, 30),
    "related": (25, 22, 20),
    "contexts": (15, 12, 10),
}


def _search_score(
    row: dict[str, Any],
    needle: str,
    *,
    content_only: bool = False,
    search_fields: str | Iterable[str] | None = None,
) -> int:
    """搜索结果排序权重：原文 > 译名 > 备注/多义/关联/语境。"""
    if not needle:
        return 0
    selected = _normalize_search_fields(search_fields)
    if not selected:
        selected = _SEARCH_CONTENT_FIELDS if content_only else _SEARCH_ALL_FIELDS

    def field_score(value: Any, exact: int, prefix: int, contains: int) -> int:
        text = str(value or "").casefold()
        if not text:
            return 0
        if text == needle:
            return exact
        if text.startswith(needle):
            return prefix
        if needle in text:
            return contains
        return 0

    score = 0
    for field in selected:
        if field == "related":
            for name in row.get("related") or []:
                score = max(score, field_score(name, *_SEARCH_FIELD_WEIGHTS["related"]))
        elif field == "contexts":
            for context in row.get("contexts") or []:
                score = max(score, field_score(context, *_SEARCH_FIELD_WEIGHTS["contexts"]))
        else:
            score = max(score, field_score(row.get(field), *_SEARCH_FIELD_WEIGHTS[field]))
    return score

def _match_diff(row: dict[str, Any], diff: str) -> bool:
    """判断一行是否属于某个变更类别。

    ``all`` / ``""`` 是不筛选；``any`` 是「任何变更」（修改 + 新增 + 删除）。
    两者不同：``any`` 仍然排除与词库完全一致、没有任何标记的行。
    """
    if diff in {"", "all"}:
        return True
    deleted = bool(row.get("_edit_deleted"))
    is_new = bool(row.get("_is_new"))
    edited = clean_text(row.get("_edit_action")) == "update"
    if diff == "deleted":
        return deleted
    if diff == "added":
        return is_new
    if diff == "any":
        return deleted or is_new or edited
    # changed = 真正的修改（不含新增与删除），与「变更 N」的语义一致。
    return edited and not deleted


def list_review_items(
    status: str = "",
    category: str = "",
    keyword: str = "",
    origin: str = "",
    sort: str = "length",
    desc: bool = False,
    page: int = 1,
    page_size: int = 100,
    diff: str = "all",
    no_context: bool = False,
    has_related: bool = False,
    has_referenced: bool = False,
    has_missing: bool = False,
    ambiguous: bool = False,
    conflict_only: bool = False,
    has_note: bool = False,
    content_only: bool = False,
    search_fields: str | Iterable[str] | None = None,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """提炼审定统一视图：历史词库（release）+ 新提炼（staging）。

    两套存储字段不同，这里统一成审定卡片结构，用 ``origin`` 区分来源：
    ``history`` = 已发布词库，``staging`` = 待审定草稿。
    """
    if sort == "extract":
        # 兼容旧客户端：提取顺序已改为按字数。
        sort = "length"
    if sort not in {"length", "literal"}:
        raise ValueError(f"不支持的排序方式：{sort}")
    staging_items = load_staging(root)["candidates"]
    # 审定列表要显示「待删除」条目，让用户看得见也撤得回。
    # 统一装饰 related_targets / referenced_by，卡片才能显示正向与反向关系。
    rows = _decorate_release_rows(all_review_rows(root, include_deleted=True))

    needle = clean_text(keyword).casefold()
    # 变更筛选必须在后端做：只过滤当前页会漏掉排在后面的改动。
    if diff not in {"all", "any", "changed", "added", "deleted"}:
        raise ValueError(f"不支持的变更筛选：{diff}")

    # 一次遍历算齐所有计数，避免对同一批行反复扫描（上万行时差别明显）。
    status_counts: Counter = Counter()
    category_counts: Counter = Counter()
    origin_counts: Counter = Counter()
    diff_counts = {"changed": 0, "added": 0, "deleted": 0}
    # 无语境：词条没抓到任何原文语境，多半是提炼时虚构或从别处抄来的，
    # 复核时需要优先看这些条目是否真的存在于原文。
    no_context_count = 0
    related_count = 0
    referenced_count = 0
    missing_related_count = 0
    ambiguous_count = 0
    note_count = 0
    conflict_count = 0
    referenced = _related_sources(rows)
    character_names = {
        clean_text(row.get("src") or row.get("canonical"))
        for row in rows
        if row.get("category") == "角色" and not row.get("_edit_deleted")
    }
    def _missing_related(row: dict[str, Any]) -> bool:
        return any(
            clean_text(name) and clean_text(name) not in character_names
            for name in row.get("related") or []
        )
    for row in rows:
        status_counts[str(row.get("status") or "")] += 1
        category_counts[str(row.get("category") or "")] += 1
        origin_counts[str(row.get("origin") or "")] += 1
        if not (row.get("contexts") or []):
            no_context_count += 1
        # 关联角色：只看自身 related 非空的条目。
        if row.get("related"):
            related_count += 1
        # 被角色关联：被别的条目 related 指到。
        if clean_text(row.get("src")) in referenced:
            referenced_count += 1
        # 无角色档案：related 里有找不到角色条目的名字。
        if _missing_related(row):
            missing_related_count += 1
        # 多义：标记了需要按语境消歧的条目。
        if is_ambiguous(row):
            ambiguous_count += 1
        # 翻译备注：填了就计入，翻译命中时会注入提示词。
        if clean_text(row.get("translation_note")):
            note_count += 1
        if row.get("_conflict"):
            conflict_count += 1
        if row.get("_edit_deleted"):
            diff_counts["deleted"] += 1
        elif row.get("_is_new"):
            diff_counts["added"] += 1
        elif clean_text(row.get("_edit_action")) == "update":
            diff_counts["changed"] += 1

    filtered = [
        row
        for row in rows
        if (not status or row.get("status") == status)
        and (not category or row.get("category") == category)
        and (not origin or row.get("origin") == origin)
        and _match_diff(row, diff)
        and (not no_context or not (row.get("contexts") or []))
        and (not has_related or bool(row.get("related")))
        and (
            not has_referenced
            or clean_text(row.get("src")) in referenced
        )
        and (not has_missing or _missing_related(row))
        and (not ambiguous or is_ambiguous(row))
        and (not has_note or bool(clean_text(row.get("translation_note"))))
        and (not conflict_only or bool(row.get("_conflict")))
        and (
            not needle
            or _row_matches(
                row, needle, content_only=content_only, search_fields=search_fields
            )
        )
    ]

    staging_status = Counter(str(row.get("status") or "") for row in staging_items)
    # 「待并入」要反映真正会改变词表的内容，而不是草稿区里躺着多少条 approved。
    pending_diff = _pending_change_summary(root)

    if sort == "literal":
        filtered.sort(key=lambda row: _sort_key_literal(str(row.get("src") or "")), reverse=desc)
    else:
        filtered.sort(
            key=lambda row: (
                len(str(row.get("src") or "")),
                _sort_key_literal(str(row.get("src") or "")),
            ),
            reverse=desc,
        )
    if needle:
        # 搜索相关性优先，同一权重内保持用户选择的字面/提取顺序。
        filtered.sort(
            key=lambda row: _search_score(
                row, needle, content_only=content_only, search_fields=search_fields
            ),
            reverse=True,
        )

    page = max(1, int(page or 1))
    page_size = min(500, max(1, int(page_size or 100)))
    total = len(filtered)
    start = (page - 1) * page_size
    page_rows = filtered[start : start + page_size]
    return {
        "ok": True,
        "sort": sort,
        "desc": bool(desc),
        "items": page_rows,
        "total": total,
        "filtered": total,
        "page": page,
        "page_size": page_size,
        "page_count": max(1, (total + page_size - 1) // page_size),
        "counts": {
            "all": len(rows),
            "pending": status_counts.get("pending", 0),
            "approved": status_counts.get("approved", 0),
            "ignored": status_counts.get("ignored", 0),
            "no_context": no_context_count,
            "has_related": related_count,
            "has_referenced": referenced_count,
            "has_missing": missing_related_count,
            "ambiguous": ambiguous_count,
            "has_note": note_count,
            "conflict": conflict_count,
        },
        "staging_counts": {
            "pending": staging_status.get("pending", 0),
            "approved": staging_status.get("approved", 0),
            "ignored": staging_status.get("ignored", 0),
        },
        # 真正会改变词表的条数：新增 / 修改 / 删除 / 无变化。
        "pending_diff": pending_diff,
        "diff_counts": diff_counts,
        "diff": diff,
        "origins": {
            "history": origin_counts.get("history", 0),
            "staging": origin_counts.get("staging", 0),
        },
        "categories": {
            "角色": category_counts.get("角色", 0),
            "机制": category_counts.get("机制", 0),
            "专名": category_counts.get("专名", 0),
        },
        "revision": current_revision(root),
    }


def _bump_version(version: str, bump: str) -> str:
    parts = [int(part) for part in re.findall(r"\d+", version or "1.0.0")[:3]]
    while len(parts) < 3:
        parts.append(0)
    major, minor, patch = parts
    if bump == "major":
        major, minor, patch = major + 1, 0, 0
    elif bump == "minor":
        minor, patch = minor + 1, 0
    else:
        patch += 1
    return f"{major}.{minor}.{patch}"


def _apply_pending_edits(
    characters: list[dict[str, Any]],
    terms: list[dict[str, Any]],
    root: str | Path | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """把 ``edits.json`` 的改动应用到词库内存副本，返回变更清单。

    只改传入的列表，不落盘——落盘由调用方在并入末尾统一执行。
    返回 ``{"added": [...], "updated": [...], "deleted": [...]}``，
    每项都带 ``old`` / ``new`` 便于前端对比。
    """
    edits = load_edits(root)
    diff: dict[str, list[dict[str, Any]]] = {"added": [], "updated": [], "deleted": []}
    if not edits:
        return diff

    char_index = {
        clean_text(row.get("canonical")): row for row in characters if row.get("canonical")
    }
    term_index = {clean_text(row.get("src")): row for row in terms if row.get("src")}

    for edit in edits.values():
        category = clean_text(edit.get("category"))
        src = clean_text(edit.get("src"))
        action = clean_text(edit.get("action"))
        if not category or not src:
            continue
        # 改分类时，基线条目还在旧分类里，先按 source_category 找原行。
        source_category = clean_text(edit.get("source_category")) or category
        source_src = clean_text(edit.get("source_src")) or src
        crossed = source_category != category

        source_list = characters if source_category == "角色" else terms
        source_index = char_index if source_category == "角色" else term_index
        target_list = characters if category == "角色" else terms
        target_index = char_index if category == "角色" else term_index
        existing = source_index.get(source_src)

        if action == "delete":
            if existing is None:
                continue
            source_list.remove(existing)
            source_index.pop(source_src, None)
            diff["deleted"].append(
                {
                    "category": category,
                    "src": src,
                    "old": edit.get("before") or {},
                }
            )
            continue

        after = edit.get("after") or {}

        if crossed and existing is not None:
            # 跨大类：把原条目从旧列表搬到新列表，记成一条「修改」而非「删+增」。
            source_list.remove(existing)
            source_index.pop(source_src, None)
            # 语境与来源不参与分类迁移，但必须原样带过去——否则改个分类
            # 就会把辛苦补的语境清空。
            keep_contexts = existing.get("contexts") or []
            keep_sources = existing.get("context_sources") or {}
            moved = (
                normalize_character(
                    {
                        "canonical": src,
                        "target": clean_text(after.get("target")),
                        "related": after.get("related") or [],
                        "ambiguous_reason": after.get("ambiguous_reason"),
                        "translation_note": clean_text(after.get("translation_note")),
                        "status": clean_text(after.get("status")) or "approved",
                        "contexts": keep_contexts,
                        "context_sources": keep_sources,
                    }
                )
                if category == "角色"
                else normalize_term(
                    {
                        "src": src,
                        "target": clean_text(after.get("target")),
                        "domain": clean_text(after.get("domain")) or category,
                        "ambiguous_reason": after.get("ambiguous_reason"),
                        "translation_note": clean_text(after.get("translation_note")),
                        "status": clean_text(after.get("status")) or "approved",
                        "contexts": keep_contexts,
                        "context_sources": keep_sources,
                    }
                )
            )
            target_list.append(moved)
            target_index[src] = moved
            diff["updated"].append(
                {
                    "category": category,
                    "src": src,
                    "old": edit.get("before") or {},
                    "changes": [
                        {"field": "category", "old": source_category, "new": category}
                    ],
                }
            )
            continue

        if existing is None:
            # 基线里没有这条：视为新增（历史条目被上游删掉等）。
            new_row = (
                normalize_character(
                    {
                        "canonical": src,
                        "target": clean_text(after.get("target")),
                        "related": after.get("related") or [],
                        "ambiguous_reason": after.get("ambiguous_reason"),
                        "translation_note": clean_text(after.get("translation_note")),
                        "status": clean_text(after.get("status")) or "approved",
                    }
                )
                if category == "角色"
                else normalize_term(
                    {
                        "src": src,
                        "target": clean_text(after.get("target")),
                        "domain": clean_text(after.get("domain")) or category,
                        "ambiguous_reason": after.get("ambiguous_reason"),
                        "translation_note": clean_text(after.get("translation_note")),
                        "status": clean_text(after.get("status")) or "approved",
                    }
                )
            )
            target_list.append(new_row)
            target_index[src] = new_row
            diff["added"].append({"category": category, "src": src, "new": after})
            continue

        old_snapshot = {
            key: existing.get(key)
            for key in (
                "target", "translation_note", "ambiguous_reason",
                "status", "related",
            )
            if key in existing
        }
        changed_fields: list[dict[str, Any]] = []
        for field in ("target", "translation_note", "ambiguous_reason", "status"):
            if field not in after:
                continue
            old_value = existing.get(field)
            new_value = after[field]
            if clean_text(old_value) != clean_text(new_value):
                existing[field] = new_value
                changed_fields.append(
                    {"field": field, "old": old_value, "new": new_value}
                )
        # 语境也是词条内容：术语匹配与人工补语境都改这个字段，
        # 原先只在 target/note/status 上比对，语境改动永远并入不了。
        if isinstance(after.get("contexts"), list) and after["contexts"]:
            new_contexts = normalize_contexts(after["contexts"])
            old_contexts = normalize_contexts(existing.get("contexts"))
            if new_contexts != old_contexts:
                existing["contexts"] = new_contexts
                changed_fields.append(
                    {"field": "contexts", "old": old_contexts, "new": new_contexts}
                )
                if after.get("context_sources"):
                    existing["context_sources"] = normalize_context_sources(
                        after["context_sources"], new_contexts
                    )
        if category == "角色" and isinstance(after.get("related"), list):
            old_related = [clean_text(v) for v in existing.get("related") or [] if clean_text(v)]
            new_related = [clean_text(v) for v in after["related"] if clean_text(v)]
            if new_related != old_related:
                existing["related"] = new_related
                changed_fields.append(
                    {"field": "related", "old": old_related, "new": new_related}
                )
        if changed_fields:
            diff["updated"].append(
                {
                    "category": category,
                    "src": src,
                    "old": old_snapshot,
                    "changes": changed_fields,
                }
            )
    return diff


def _merge_approved_into_release(
    bump: str | None,
    note_override: str,
    root: str | Path | None = None,
    include_pending: bool = False,
) -> dict[str, Any]:
    """把草稿增量合入 release。

    ``bump`` 为 None 时只搬数据、不动版本号（「并入词库」）；
    否则按指定级别递增版本（「发布 / 发版」）。

    ``include_pending`` 为真时，``pending`` 草稿也一并合入，但在 release 里
    标记为 ``status="pending"``——它们会被审定页看到，但 ``Matcher`` 只加载
    ``approved``，所以**不参与翻译**。适合「先入库存档、方便集中审核」。
    """
    if bump is not None and bump not in {"major", "minor", "patch"}:
        raise ValueError("bump 必须为 major、minor 或 patch")
    with _LOCK:
        release = load_release(root)
        # 以发布层镜像为基线：历史条目的编辑/删除已经在副本里生效。
        characters, terms, edit_diff = _draft_base(root)
        manifest = release["manifest"] or empty_manifest()
        staging = load_staging(root)
        wanted = {"approved", "pending"} if include_pending else {"approved"}
        approved = [
            item for item in staging["candidates"] if item.get("status") in wanted
        ]
        # 语境合并独立于状态：pending 草稿虽不改译名，但它的语境仍应补进已有条目，
        # 否则同一词第二次提炼出的新语境永远进不了词库。
        all_drafts = [
            item for item in staging["candidates"] if isinstance(item, dict)
        ]
        char_index = {
            clean_text(item.get("canonical")): item
            for item in characters
            if clean_text(item.get("canonical"))
        }
        term_index = {clean_text(item.get("src")): item for item in terms}
        added_chars = added_terms = 0
        # 「含待审定」并入过的 pending 条目，在草稿获批后原地升级，不重复计数。
        upgraded_characters = upgraded_terms = 0
        # 仅补进语境、未改译名的条目数。
        contexts_added = 0
        # 草稿里对已有条目的修改（原先被直接跳过丢弃），并入时按差异更新并记录。
        term_updates: list[dict[str, Any]] = []
        char_updates: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        merged_ids: set[str] = set()

        # 第一轮：角色本名（related 去掉自指后为空）。
        canonical_items: list[dict[str, Any]] = []
        for item in approved:
            if clean_text(item.get("category")) != "角色":
                continue
            # related 只是关联角色列表，不决定条目身份：所有角色都是独立条目。
            canonical_items.append(item)

        for item in canonical_items:
            src = clean_text(item.get("src"))
            target = _require_target(item, skipped)
            if not target:
                continue
            existing = char_index.get(src)
            if existing is None:
                character = normalize_character(
                    {
                        "canonical": src,
                        "target": target,
                        "related": item.get("related"),
                        "ambiguous_reason": item.get("ambiguous_reason"),
                        "translation_note": translation_note_of(item),
                        "contexts": normalize_contexts(item.get("contexts")),
                        "context_sources": normalize_context_sources(
                            item.get("context_sources"), item.get("contexts")
                        ),
                        # pending 草稿入库后仍标 pending，Matcher 不加载它。
                        "status": clean_text(item.get("status")) or "approved",
                    }
                )
                characters.append(character)
                char_index[src] = character
                added_chars += 1
                merged_ids.add(str(item.get("id")))
            elif clean_text(existing.get("status")) == "pending" and clean_text(
                item.get("status")
            ) == "approved":
                # 词库里已有同名 pending，现在草稿被批准：升级状态并同步译名。
                existing["status"] = "approved"
                if target and clean_text(existing.get("target")) != target:
                    existing["target"] = target
                note = translation_note_of(item)
                if note:
                    existing["translation_note"] = note
                merged_contexts = merge_contexts(
                    existing.get("contexts"), item.get("contexts")
                )
                existing["contexts"] = merged_contexts
                _merge_context_sources_into(existing, item, merged_contexts)
                upgraded_characters += 1
                merged_ids.add(str(item.get("id")))
            elif clean_text(existing.get("target")) in {"", src} and target != src:
                existing["target"] = target
                if not clean_text(existing.get("translation_note")):
                    existing["translation_note"] = translation_note_of(item)
                merged_contexts = merge_contexts(
                    existing.get("contexts"), item.get("contexts")
                )
                existing["contexts"] = merged_contexts
                _merge_context_sources_into(existing, item, merged_contexts)
                merged_ids.add(str(item.get("id")))
            else:
                # 条目已存在：译名有变化就更新（不再丢弃修改），语境始终合并。
                updated_fields: list[dict[str, Any]] = []
                old_target = clean_text(existing.get("target"))
                if target and target != old_target:
                    existing["target"] = target
                    updated_fields.append(
                        {"field": "target", "old": old_target, "new": target}
                    )
                note = translation_note_of(item)
                if note and clean_text(existing.get("translation_note")) != note:
                    updated_fields.append(
                        {
                            "field": "translation_note",
                            "old": clean_text(existing.get("translation_note")),
                            "new": note,
                        }
                    )
                    existing["translation_note"] = note
                merged_contexts = merge_contexts(
                    existing.get("contexts"), item.get("contexts")
                )
                existing["contexts"] = merged_contexts
                _merge_context_sources_into(existing, item, merged_contexts)
                if updated_fields:
                    char_updates.append(
                        {
                            "category": "角色",
                            "src": src,
                            "old": {"target": old_target},
                            "changes": updated_fields,
                        }
                    )
                    merged_ids.add(str(item.get("id")))
                else:
                    skipped.append(
                        {"src": src, "reason": "角色已存在且无变化", "id": str(item.get("id"))}
                    )

        # 第三轮：机制 / 专名。
        for item in approved:
            category = clean_text(item.get("category"))
            if category not in TERM_DOMAINS:
                continue
            src = clean_text(item.get("src"))
            target = _require_target(item, skipped)
            if not target:
                continue
            existing = term_index.get(src)
            if existing is None:
                term = normalize_term(
                    {
                        "src": src,
                        "target": target,
                        "domain": category,
                        "ambiguous_reason": item.get("ambiguous_reason"),
                        "translation_note": translation_note_of(item),
                        "contexts": normalize_contexts(item.get("contexts")),
                        "context_sources": normalize_context_sources(
                            item.get("context_sources"), item.get("contexts")
                        ),
                        # pending 草稿入库后仍标 pending，Matcher 不加载它。
                        "status": clean_text(item.get("status")) or "approved",
                    }
                )
                terms.append(term)
                term_index[src] = term
                added_terms += 1
                merged_ids.add(str(item.get("id")))
            elif clean_text(existing.get("status")) == "pending" and clean_text(
                item.get("status")
            ) == "approved":
                # 词库里已有同名 pending（之前「含待审定」并入的），现在草稿被批准：
                # 升级状态并同步最新译名，草稿可以清掉，不能算「已存在」跳过。
                existing["status"] = "approved"
                if target and clean_text(existing.get("target")) != target:
                    existing["target"] = target
                note = translation_note_of(item)
                if note:
                    existing["translation_note"] = note
                merged_contexts = merge_contexts(
                    existing.get("contexts"), item.get("contexts")
                )
                existing["contexts"] = merged_contexts
                _merge_context_sources_into(existing, item, merged_contexts)
                upgraded_terms += 1
                merged_ids.add(str(item.get("id")))
            elif clean_text(existing.get("target")) in {"", src} and target != src:
                existing["target"] = target
                if not clean_text(existing.get("translation_note")):
                    existing["translation_note"] = translation_note_of(item)
                merged_contexts = merge_contexts(
                    existing.get("contexts"), item.get("contexts")
                )
                existing["contexts"] = merged_contexts
                _merge_context_sources_into(existing, item, merged_contexts)
                merged_ids.add(str(item.get("id")))
            else:
                # 条目已存在：译名有变化就更新（不再丢弃修改），语境始终合并。
                updated_fields: list[dict[str, Any]] = []
                old_target = clean_text(existing.get("target"))
                if target and target != old_target:
                    existing["target"] = target
                    updated_fields.append(
                        {"field": "target", "old": old_target, "new": target}
                    )
                note = translation_note_of(item)
                if note and clean_text(existing.get("translation_note")) != note:
                    updated_fields.append(
                        {
                            "field": "translation_note",
                            "old": clean_text(existing.get("translation_note")),
                            "new": note,
                        }
                    )
                    existing["translation_note"] = note
                merged_contexts = merge_contexts(
                    existing.get("contexts"), item.get("contexts")
                )
                existing["contexts"] = merged_contexts
                _merge_context_sources_into(existing, item, merged_contexts)
                if updated_fields:
                    term_updates.append(
                        {
                            "category": category,
                            "src": src,
                            "old": {"target": old_target},
                            "changes": updated_fields,
                        }
                    )
                    merged_ids.add(str(item.get("id")))
                else:
                    skipped.append(
                        {"src": src, "reason": "术语已存在且无变化", "id": str(item.get("id"))}
                    )

        # 第四轮：语境补全。任何草稿（含 pending）命中已有条目时，把它的语境并进去；
        # 只补语境，不动译名、不动状态，因此对已定稿条目也安全。
        for item in all_drafts:
            src = clean_text(item.get("src"))
            contexts = normalize_contexts(item.get("contexts"))
            if not src or not contexts:
                continue
            category = clean_text(item.get("category"))
            if category == "角色":
                target_item = char_index.get(src)
                if target_item is None:
                    # 别称：语境归到所属角色本尊上。
                    related = [
                        clean_text(value)
                        for value in item.get("related") or []
                        if clean_text(value)
                    ]
                    target_item = next(
                        (char_index[name] for name in related if name in char_index), None
                    )
                if target_item is None:
                    continue
            else:
                target_item = term_index.get(src)
                if target_item is None:
                    continue
            old_contexts = normalize_contexts(target_item.get("contexts"))
            merged_contexts = merge_contexts(old_contexts, contexts)
            if merged_contexts != old_contexts:
                target_item["contexts"] = merged_contexts
                contexts_added += 1
            # 语境没变也要补来源：同一句话可能来自多个原稿。
            _merge_context_sources_into(target_item, item, merged_contexts)

        version = str(manifest.get("version") or "1.0.0")
        if bump is not None:
            version = _bump_version(version, bump)
        if note_override:
            notes = note_override
        else:
            notes = f"并入：新增角色 {added_chars}、术语 {added_terms}"
            if skipped:
                notes += f"；跳过 {len(skipped)} 条"
        manifest.update(_release_manifest(manifest, characters, terms, notes))
        manifest["version"] = version
        save_release(characters, terms, manifest, root, bump=True)
        # 发布后副本已消费完，重置；下次进入审定页按新词库重新导入。
        reset_release_draft(root)

        # 已合并的草稿移出 staging；「词库里已存在」这类跳过项同样移出，
        # 否则每次并入都会重复跳过同一条，永远清不掉。
        # 其余跳过原因（关联角色缺失、自指、别称冲突）保留草稿，供人工修正。
        # pending 草稿只是「先入库存档」，尚未审定，必须留在 staging 继续可见。
        cleanup_ids = set(merged_ids)
        for entry in skipped:
            reason = str(entry.get("reason") or "")
            if reason in {"角色已存在", "术语已存在", "别称与角色本名冲突"} or reason.startswith(
                "别称已归属角色"
            ):
                candidate_id = str(entry.get("id") or "")
                if candidate_id:
                    cleanup_ids.add(candidate_id)
        if include_pending:
            pending_ids = {
                str(item.get("id"))
                for item in staging["candidates"]
                if item.get("status") == "pending"
            }
            cleanup_ids -= pending_ids
        if cleanup_ids:
            touched = {
                clean_text(item.get("_batch_file"))
                for item in staging["candidates"]
                if clean_text(item.get("_batch_file"))
            }
            kept = [
                item
                for item in staging["candidates"]
                if str(item.get("id")) not in cleanup_ids
            ]
            _persist_staging(kept, root, touched=touched, bump=False)

        # 改动已写进词库，清空 edits.json，工作区回到干净状态。
        if edit_diff["added"] or edit_diff["updated"] or edit_diff["deleted"]:
            save_edits({}, root)
    return {
        "ok": True,
        "version": version,
        "version_bumped": bump is not None,
        "added_characters": added_chars,
        "added_terms": added_terms,
        "upgraded_characters": upgraded_characters,
        "upgraded_terms": upgraded_terms,
        "contexts_added": contexts_added,
        "skipped": skipped,
        # 历史条目的改动明细：前端据此展示「原来 → 现在」。
        "edited": {
            "added": edit_diff["added"],
            "updated": edit_diff["updated"] + char_updates + term_updates,
            "deleted": edit_diff["deleted"],
        },
        "edited_count": (
            len(edit_diff["added"])
            + len(edit_diff["updated"])
            + len(edit_diff["deleted"])
            + len(char_updates)
            + len(term_updates)
        ),
        "character_count": len(characters),
        "related_count": sum(1 for item in characters if item.get("related")),
        "term_count": len(terms),
        "revision": current_revision(root),
        "manifest": manifest,
    }


def merge_staging_into_release(
    root: str | Path | None = None,
    include_pending: bool = False,
) -> dict[str, Any]:
    """「并入词库」：把草稿搬进 release，不动版本号。

    ``include_pending=True`` 时待审定草稿也一起入库（标记为 pending，
    翻译不采用），便于在词库视图里集中审核。
    """
    return _merge_approved_into_release(None, "", root=root, include_pending=include_pending)


def publish_release(
    bump: str = "patch",
    root: str | Path | None = None,
    include_pending: bool = False,
) -> dict[str, Any]:
    """「并入 + 发版」：搬运草稿并递增版本号。"""
    return _merge_approved_into_release(bump, "", root=root, include_pending=include_pending)


def bump_release_version(
    bump: str = "patch",
    notes: str = "",
    root: str | Path | None = None,
) -> dict[str, Any]:
    """「发版」：只递增版本号并写备注，不改任何词条数据。"""
    if bump not in {"major", "minor", "patch"}:
        raise ValueError("bump 必须为 major、minor 或 patch")
    with _LOCK:
        release = load_release(root)
        characters = release["characters"]
        terms = release["terms"]
        manifest = release["manifest"] or empty_manifest()
        old_version = str(manifest.get("version") or "1.0.0")
        version = _bump_version(old_version, bump)
        text = clean_text(notes) or f"发版 {old_version} → {version}"
        manifest.update(_release_manifest(manifest, characters, terms, text))
        manifest["version"] = version
        save_release(characters, terms, manifest, root, bump=True)
    return {
        "ok": True,
        "version": version,
        "previous_version": old_version,
        "notes": text,
        "character_count": len(characters),
        "term_count": len(terms),
        "revision": current_revision(root),
        "manifest": manifest,
    }


# ---------------------------------------------------------------------------
# translations
# ---------------------------------------------------------------------------


_DOC_NAME_BAD_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def _safe_doc_name(doc_name: str) -> str:
    """把文档名规范成**保留子目录的相对路径**。

    一个源文件一个文档，同名文件可能分布在不同子目录，所以不能只取 basename，
    否则 ``01_角色图鉴/00001_x`` 与 ``05_角色档案/00001_x`` 会撞进同一个产物。
    """
    raw = str(doc_name or "").replace("\\", "/").strip()
    if not raw:
        raise ValueError("doc_name 不能为空")
    parts: list[str] = []
    for segment in raw.split("/"):
        segment = segment.strip()
        if segment in {"", "."}:
            continue
        if segment == "..":
            raise ValueError("doc_name 不能包含 ..")
        segment = re.sub(r"\.json$", "", segment, flags=re.I)
        segment = _DOC_NAME_BAD_RE.sub("_", segment).strip(" .")
        if not segment:
            continue
        parts.append(segment)
    if not parts:
        raise ValueError("doc_name 非法")
    return "/".join(parts)


def _relative_translation_name(doc_name: str) -> str:
    """``01_角色图鉴/00001_ジェリー`` → ``01_角色图鉴/00001_ジェリー_zh.json``"""
    relative = _safe_doc_name(doc_name)
    head, _, tail = relative.rpartition("/")
    filename = f"{tail}{_TRANSLATION_SUFFIX}{_JSON_SUFFIX}"
    return f"{head}/{filename}" if head else filename


def _translation_path(doc_name: str, root: str | Path | None = None) -> Path:
    """工作区稿件路径：翻译过程中的唯一可写副本（运行时数据）。"""
    path = working_translations_dir(root) / _relative_translation_name(doc_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _export_path(doc_name: str, root: str | Path | None = None) -> Path:
    """导出路径：只有确认过的稿子才会写到这里。"""
    path = translations_dir(root) / _relative_translation_name(doc_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _export_artifact_path(
    doc_name: str,
    kind: str = "json",
    root: str | Path | None = None,
) -> Path:
    """成品路径：与**原稿同名同扩展名**，可直接覆盖原文件。"""
    relative = _safe_doc_name(doc_name)
    head, _, tail = relative.rpartition("/")
    filename = f"{tail}.{kind}"
    path = translations_dir(root) / (f"{head}/{filename}" if head else filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _exported_artifact(doc_name: str, root: str | Path | None = None) -> Path | None:
    """已导出的产物：优先找同名成品，兼容旧版 ``_zh.json`` 稿件。"""
    candidates = [
        _export_artifact_path(doc_name, kind, root)
        for kind in ("json", "md", "txt", "html")
    ]
    candidates.append(_export_path(doc_name, root))
    for path in candidates:
        if path.is_file():
            return path
    return None


def _document_summary(document: dict[str, Any]) -> dict[str, Any]:
    summary = summarize_units(document.get("units") or [])
    document.update(summary)
    return summary


def _load_source_lookup(
    source_file: str,
    root: str | Path | None = None,
) -> dict[str, str]:
    if not source_file:
        return {}
    base = get_project_root(root)
    candidate = Path(source_file)
    if not candidate.is_absolute():
        for folder in (input_translate_dir(base), base):
            if (folder / source_file).is_file():
                candidate = folder / source_file
                break
    if not candidate.is_file():
        return {}
    try:
        return {
            str(unit.get("unit_id")): str(unit.get("source") or "")
            for unit in parse_document(candidate)
        }
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"原文解析失败，无法对齐译文：{candidate}：{exc}") from exc


def _prepare_units(
    incoming_units: Iterable[dict[str, Any]],
    source_lookup: dict[str, str],
    matcher: Matcher,
    group_index: int = 0,
) -> list[dict[str, Any]]:
    prepared: list[dict[str, Any]] = []
    for index, raw in enumerate(incoming_units):
        if not isinstance(raw, dict):
            continue
        unit = normalize_unit(raw, index=index, group_index=group_index)
        source = unit["source"] or source_lookup.get(unit["unit_id"], "")
        translation = unit["translation"]
        if raw.get("protection"):
            translation = restore_protected(translation, raw.get("protection"))
        matched = matcher.match(source)
        qa = check_translation(source, translation, matcher)
        provided = clean_text(raw.get("status"))
        if not translation:
            status = "pending"
        elif provided in UNIT_STATUSES:
            status = provided
        elif qa["passed"]:
            status = "pending"
        else:
            status = "warning"
        unit.update(
            {
                "source": source,
                "translation": translation,
                "matched_terms": matched,
                "qa": qa,
                "status": status,
                "updated_at": now_iso(),
            }
        )
        prepared.append(unit)
    return prepared


def save_translation(
    doc_name: str,
    units: Iterable[dict[str, Any]],
    source_file: str = "",
    mode: str = "append",
    task_id: str = "",
    document_profile: dict[str, Any] | None = None,
    groups: list[dict[str, Any]] | None = None,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """保存翻译文档；append 按 unit_id 增量更新，replace 整篇替换。"""
    if mode not in {"append", "replace"}:
        raise ValueError("mode 必须为 append 或 replace")
    safe_name = _safe_doc_name(doc_name)
    path = _translation_path(safe_name, root)
    matcher = Matcher.load(root)
    source_lookup = _load_source_lookup(source_file, root)
    prepared = _prepare_units(units or [], source_lookup, matcher)
    with _LOCK:
        if mode == "append" and path.is_file():
            document = _read_json(path, {})
            if not isinstance(document, dict):
                document = {}
            old_units = [
                item for item in document.get("units") or [] if isinstance(item, dict)
            ]
            by_id = {str(item.get("unit_id")): item for item in old_units}
            order = [str(item.get("unit_id")) for item in old_units]
            for unit in prepared:
                uid = str(unit["unit_id"])
                if uid in by_id:
                    existing = by_id[uid]
                    existing.update(unit)
                else:
                    by_id[uid] = unit
                    order.append(uid)
            merged_units = [by_id[uid] for uid in order if uid in by_id]
            document["units"] = merged_units
        else:
            document = {"units": prepared}
        document.update(
            {
                "doc_name": safe_name,
                "task_id": task_id or document.get("task_id", ""),
                "source_file": source_file or document.get("source_file", ""),
                "updated_at": now_iso(),
            }
        )
        if document_profile is not None:
            document["document_profile"] = document_profile
        if groups is not None:
            document["groups"] = groups
        elif not isinstance(document.get("groups"), list):
            document["groups"] = []
        if not isinstance(document.get("document_profile"), dict):
            document["document_profile"] = {}
        summary = _document_summary(document)
        _write_json(path, document)
        revision = _bump(root)
    return {
        "ok": True,
        "doc_name": safe_name,
        "mode": mode,
        "unit_count": len(document["units"]),
        "saved_units": len(prepared),
        "summary": summary,
        "qa_summary": summary,
        "revision": revision,
    }


class WorkspaceClearedError(FileNotFoundError):
    """工作区稿件已被清理，但导出成品仍在。

    继承 ``FileNotFoundError`` 以兼容既有捕获逻辑，同时带上成品路径，
    让上层能给出「去导出目录拿文件」而不是「文档不存在」的提示。
    """

    def __init__(self, message: str, *, doc_name: str = "", artifact_path: str = "") -> None:
        super().__init__(message)
        self.doc_name = doc_name
        self.artifact_path = artifact_path


def load_translation(doc_name: str, root: str | Path | None = None) -> dict[str, Any]:
    return _read_json(_translation_path(doc_name, root), {})


def load_translation_view(doc_name: str, root: str | Path | None = None) -> dict[str, Any]:
    document = load_translation(doc_name, root)
    if not isinstance(document, dict) or not document:
        # 工作区没有稿件时，先看是否只剩成品：任务队列清理会删中间产物，
        # 但成品仍在 output/translations。这时不该报「不存在」，应告诉调用方
        # 「中间产物已清理、仅剩成品」，由前端提示而不是抛错。
        artifact = _exported_artifact(doc_name, root)
        if artifact is not None:
            raise WorkspaceClearedError(
                f"中间产物已清理，仅剩导出成品：{doc_name}",
                doc_name=_safe_doc_name(doc_name),
                artifact_path=str(artifact),
            )
        raise FileNotFoundError(f"翻译文档不存在：{doc_name}")
    units = [item for item in document.get("units") or [] if isinstance(item, dict)]
    for unit in units:
        status = clean_text(unit.get("status"))
        if status not in UNIT_STATUSES:
            unit["status"] = (
                "warning" if (unit.get("qa") or {}).get("passed") is False else "pending"
            )
    document["units"] = units
    document.setdefault("groups", [])
    document.setdefault("document_profile", {})
    document["doc_name"] = document.get("doc_name") or _safe_doc_name(doc_name)
    document["summary"] = _document_summary(document)
    return document


def _mtime_iso(path: Path) -> str:
    """文件修改时间转 ISO 字符串，供「仅成品」条目排序与展示。"""
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).astimezone().isoformat()
    except OSError:
        return ""


def _exported_only_documents(
    root: str | Path | None = None,
    workspace_names: set[str] | None = None,
) -> list[dict[str, Any]]:
    """扫描 ``output/translations``，找出工作区已没有对应稿件的成品文档。

    任务队列清理会删掉 ``data/runtime/translations`` 里的中间产物，但成品留在
    ``output/translations``。若列表只读工作区，这些文档会凭空消失；若前端还缓存着
    旧条目，点进去就会报「文档不存在」。这里把它们作为「仅成品」条目返回，
    由前端提示中间产物已清理。

    返回的伪文档只带最小字段，``workspace_ready`` 为 ``False``，不含 units。
    """
    base = translations_dir(root)
    if not base.is_dir():
        return []
    known = workspace_names or set()
    rows: list[dict[str, Any]] = []
    for path in sorted(base.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in {".json", ".md", ".txt", ".html"}:
            continue
        if path.name == "manifest.json":
            continue
        rel = path.relative_to(base)
        doc_name = rel.with_suffix("").as_posix()
        if doc_name in known:
            continue
        rows.append(
            {
                "doc_name": doc_name,
                "task_id": "",
                "source_file": "",
                "units": [],
                "groups": [],
                "updated_at": _mtime_iso(path),
                "workspace_ready": False,
                "artifact_path": str(path),
                "artifact_format": path.suffix.lstrip(".").lower(),
            }
        )
        known.add(doc_name)
    return rows


def list_translations(root: str | Path | None = None) -> dict[str, Any]:
    """列出翻译文档。

    两个来源：

    * **工作区**（``data/runtime/translations``）：可逐句复核、编辑、确认的稿件；
    * **仅成品**（``output/translations`` 有产物但工作区已清理）：任务队列清理后
      中间产物被删，成品还在。这类条目在列表里标 ``workspace_ready=False``，
      客户端应提示「中间产物已清理，仅剩成品」，而不是点进去报「文档不存在」。
    """
    base = working_translations_dir(root)
    documents: list[dict[str, Any]] = []
    workspace_names: set[str] = set()
    if base.is_dir():
        for path in sorted(base.rglob("*.json")):
            if path.name == "manifest.json":
                continue
            payload = _read_json(path, {})   # 损坏直接报错，不静默隐藏
            if isinstance(payload, dict) and payload.get("units") is not None:
                documents.append(payload)
                workspace_names.add(str(payload.get("doc_name") or ""))

    # 补充「只有成品」的文档：工作区里没有，但 output/translations 里有产物。
    for artifact in _exported_only_documents(root, workspace_names):
        documents.append(artifact)
    rows = [
        {
            "doc_name": doc.get("doc_name") or Path(doc.get("source_file", "")).stem,
            "task_id": doc.get("task_id", ""),
            "source_file": doc.get("source_file", ""),
            "unit_count": len(doc.get("units") or []),
            "group_count": len(doc.get("groups") or []),
            "translated_count": sum(
                1 for unit in doc.get("units") or [] if clean_text(unit.get("translation"))
            ),
            "confirmed_count": sum(
                1 for unit in doc.get("units") or [] if unit.get("status") == "confirmed"
            ),
            "warning_count": sum(
                1 for unit in doc.get("units") or [] if unit.get("status") == "warning"
            ),
            "pending_count": sum(
                1 for unit in doc.get("units") or [] if unit.get("status") == "pending"
            ),
            "updated_at": doc.get("updated_at", ""),
            "exported": _exported_artifact(doc.get("doc_name") or "", root) is not None,
            # 工作区还有可编辑稿件 → True；只剩成品 → False。
            "workspace_ready": doc.get("workspace_ready", True) is not False,
        }
        for doc in documents
    ]
    rows.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
    return {
        "ok": True,
        "documents": documents,
        "items": rows,
        "total": len(rows),
        "revision": current_revision(root),
    }


def export_translation_document(
    doc_name: str,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """把工作区稿件导出到 ``output/translations``（确认后自动调用）。

    只导出「全部已确认」的稿件；仍有待确认句时拒绝，避免半成品进产物目录。
    产物内容按**原文件结构替换**：JSON 回填字段值，md/txt 按行替换，
    可直接覆盖原稿使用；原稿缺失时才退回写入完整译文文档 JSON。
    """
    source = _translation_path(doc_name, root)
    if not source.is_file():
        raise FileNotFoundError(f"翻译稿件不存在：{_safe_doc_name(doc_name)}")
    document = _read_json(source, {})
    units = [item for item in document.get("units") or [] if isinstance(item, dict)]
    pending = [item for item in units if item.get("status") != "confirmed"]
    if pending:
        return {
            "ok": False,
            "doc_name": _safe_doc_name(doc_name),
            "exported": False,
            "pending_count": len(pending),
            "message": f"还有 {len(pending)} 句未确认，未导出。",
        }

    product = build_translation_product(doc_name, root)
    if product.get("ok"):
        kind = str(product.get("kind") or "json")
        # 产物与**原稿同名同扩展名**，拿到即可直接覆盖原文件。
        target = _export_artifact_path(doc_name, kind, root)
        content = str(product.get("content") or "")
        with _LOCK:
            _write_text(target, content)
        return {
            "ok": True,
            "doc_name": _safe_doc_name(doc_name),
            "exported": True,
            "mode": "replace",
            "path": str(target),
            "pending_count": 0,
            "message": (
                f"已按原文件结构替换并导出："
                f"{target.relative_to(get_project_root(root))}"
            ),
        }

    target = _export_path(doc_name, root)
    with _LOCK:
        _write_json(target, document)
    return {
        "ok": True,
        "doc_name": _safe_doc_name(doc_name),
        "exported": True,
        "mode": "document",
        "path": str(target),
        "pending_count": 0,
        "message": (
            f"原稿不可用（{product.get('message', '')}），已导出译文文档 JSON。"
        ),
    }


def update_translation_profile(
    doc_name: str,
    profile: dict[str, Any],
    root: str | Path | None = None,
) -> bool:
    """只把剧情档案写进译文文档，不动逐句译稿。

    档案的长期归属是译文产物：任务删掉后档案仍应可查，且「翻译对照」的
    档案面板要在翻译开始前就能看到内容。
    """
    if not isinstance(profile, dict):
        return False
    path = _translation_path(doc_name, root)
    if not path.is_file():
        return False
    with _LOCK:
        document = _read_json(path, {})
        if not isinstance(document, dict):
            return False
        document["document_profile"] = profile
        document["updated_at"] = now_iso()
        _write_json(path, document)
    return True


def save_translation_edits(
    doc_name: str,
    updates: Iterable[dict[str, Any]] = (),
    confirm_scope: str = "",
    confirm_unit_ids: Iterable[str] = (),
    group_id: str = "",
    root: str | Path | None = None,
) -> dict[str, Any]:
    """逐句编辑（编辑即确认）/ 单句、整组、整篇确认。"""
    safe_name = _safe_doc_name(doc_name)
    path = _translation_path(safe_name, root)
    if not path.is_file():
        raise FileNotFoundError(f"翻译文档不存在：{safe_name}")
    matcher = Matcher.load(root)
    edited = confirmed = 0
    with _LOCK:
        document = _read_json(path, {})
        if not isinstance(document, dict):
            document = {}
        units = [item for item in document.get("units") or [] if isinstance(item, dict)]
        by_id = {str(item.get("unit_id")): item for item in units}
        for update in updates or []:
            if not isinstance(update, dict):
                continue
            unit = by_id.get(str(update.get("unit_id") or ""))
            if unit is None:
                continue
            source = str(unit.get("source") or "")
            translation = str(update.get("translation") or "").strip()
            unit["translation"] = translation
            unit["matched_terms"] = matcher.match(source)
            unit["qa"] = check_translation(source, translation, matcher)
            unit["status"] = "confirmed"
            unit["updated_at"] = now_iso()
            edited += 1

        wanted = {str(item) for item in confirm_unit_ids or []}
        scope = clean_text(confirm_scope)
        if scope == "group" and group_id:
            for group in document.get("groups") or []:
                if str(group.get("group_id")) == group_id:
                    wanted.update(str(item) for item in group.get("unit_ids") or [])
        for unit in units:
            hit = scope == "all" or (
                scope in {"unit", "group", "units"} and str(unit.get("unit_id")) in wanted
            )
            if hit:
                unit["status"] = "confirmed"
                unit["updated_at"] = now_iso()
                confirmed += 1
        document["units"] = units
        summary = _document_summary(document)
        document["updated_at"] = now_iso()
        _write_json(path, document)
        revision = _bump(root)
    # 整篇确认即视为定稿，自动导出到产物目录。
    exported: dict[str, Any] = {"ok": False, "exported": False}
    if scope == "all" and confirmed:
        exported = export_translation_document(safe_name, root)
    return {
        "ok": True,
        "doc_name": safe_name,
        "edited": edited,
        "confirmed": confirmed,
        "exported": bool(exported.get("exported")),
        "export": exported,
        "summary": summary,
        "revision": revision,
    }


def _escape_html(value: Any) -> str:
    return (
        str(value or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _translation_map(units: Iterable[dict[str, Any]]) -> dict[str, str]:
    """只取有译文的单元，空译文保持原文不动。"""
    return {
        str(unit.get("unit_id", "")): str(unit.get("translation") or "")
        for unit in units
        if clean_text(unit.get("translation"))
    }


def _resolve_source_path(doc_name: str, source_file: str, root: str | Path | None) -> Path | None:
    """定位原稿：优先用文档记录的 source_file，回退按 doc_name 猜扩展名。"""
    base = get_project_root(root)
    candidates: list[Path] = []
    if source_file:
        raw = Path(source_file)
        if raw.is_absolute():
            candidates.append(raw)
        else:
            candidates.append(input_translate_dir(base) / source_file)
            candidates.append(base / source_file)
    if doc_name:
        folder = input_translate_dir(base)
        for suffix in (".json", ".md", ".txt"):
            candidates.append(folder / f"{doc_name}{suffix}")
    for path in candidates:
        if path.is_file():
            return path
    return None


def _backfill_unit_hints(
    units: list[dict[str, Any]],
    path: Path,
) -> list[dict[str, Any]]:
    """给旧稿件补上 ``json_path`` / ``line_no``。

    ``unit_id`` 由 ``parse_document`` 按文档顺序统一编号，同一份原稿重新解析
    得到的编号完全一致，因此可以按 ``unit_id`` 对齐后回填重建线索，
    让改造前生成的译文也能直接产出原结构替换稿，不必重翻。
    """
    if any(unit.get("json_path") or isinstance(unit.get("line_no"), int) for unit in units):
        return units
    try:
        parsed = parse_document(path)
    except (OSError, ValueError, json.JSONDecodeError):
        return units
    hints = {str(item.get("unit_id")): item for item in parsed}
    merged: list[dict[str, Any]] = []
    for unit in units:
        hint = hints.get(str(unit.get("unit_id")))
        if hint:
            unit = {**unit}
            if hint.get("json_path"):
                unit["json_path"] = hint["json_path"]
            if isinstance(hint.get("line_no"), int):
                unit["line_no"] = hint["line_no"]
            if hint.get("kind"):
                unit["kind"] = hint["kind"]
        merged.append(unit)
    return merged


def build_translation_product(
    doc_name: str,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """把译文按**原文件结构**替换回去，产出可直接替换原稿的成品。

    JSON 走 ``rebuild_json`` 逐字段回填，保留全部非翻译字段与键序；
    Markdown / TXT 按 ``line_no`` 逐行替换，保留空行、标题与列表前缀。
    原文缺失或单元缺少重建线索时返回 ``ok: False``，由调用方降级为对照稿。
    """
    document = load_translation_view(doc_name, root)
    source_file = clean_text(document.get("source_file"))
    path = _resolve_source_path(doc_name, source_file, root)
    if path is None:
        return {
            "ok": False,
            "reason": "missing_source",
            "message": "找不到原稿，无法按原结构替换；只能导出对照稿。",
        }
    # 旧稿件没有重建线索，按原稿重新解析后对齐补回。
    units = _backfill_unit_hints(list(document.get("units") or []), path)
    translations = _translation_map(units)
    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            original = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            return {
                "ok": False,
                "reason": "unreadable_source",
                "message": f"原稿无法读取：{exc}",
            }
        if not any(unit.get("json_path") for unit in units):
            return {
                "ok": False,
                "reason": "missing_json_path",
                "message": "译文单元缺少 json_path，无法回填原 JSON。",
            }
        rebuilt = rebuild_json(original, units, translations)
        return {
            "ok": True,
            "kind": "json",
            "content": json.dumps(rebuilt, ensure_ascii=False, indent=2) + "\n",
            "source_path": str(path),
        }
    if suffix in {".md", ".markdown", ".txt"}:
        try:
            original_text = path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            return {
                "ok": False,
                "reason": "unreadable_source",
                "message": f"原稿无法读取：{exc}",
            }
        if not any(isinstance(unit.get("line_no"), int) for unit in units):
            return {
                "ok": False,
                "reason": "missing_line_no",
                "message": "译文单元缺少行号，无法回填原文本。",
            }
        rebuilt_text = rebuild_text(
            original_text, units, translations, suffix.lstrip(".")
        )
        return {
            "ok": True,
            "kind": suffix.lstrip("."),
            "content": rebuilt_text,
            "source_path": str(path),
        }
    return {
        "ok": False,
        "reason": "unsupported_source",
        "message": f"不支持的原稿类型：{suffix}",
    }


def export_translation(
    doc_name: str,
    fmt: str = "txt",
    root: str | Path | None = None,
) -> dict[str, Any]:
    """导出**原文件替换稿**：保留原结构，只把译文换回原文位置。

    ``fmt`` 决定输出格式；当 fmt 与原稿类型一致时直接产出可覆盖原稿的成品，
    否则（如原稿是 json、要导出 md）退回逐句对照稿。
    """
    fmt = clean_text(fmt).lower() or "txt"
    if fmt not in {"txt", "md", "json", "html"}:
        raise ValueError("format 必须为 txt、md、json 或 html")
    document = load_translation_view(doc_name, root)
    name = _safe_doc_name(doc_name).rpartition("/")[2]
    units = document["units"]
    summary = document.get("summary") or {}

    product = build_translation_product(doc_name, root)
    native = product.get("kind") if product.get("ok") else ""
    native = "md" if native == "markdown" else native

    if product.get("ok") and fmt in {native, "html"}:
        body = str(product.get("content") or "")
        if fmt == "html":
            # HTML 只是给原稿套一层可读外壳，正文仍按原结构替换后的文本。
            escaped = _escape_html(body) if native != "html" else body
            content = (
                '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
                f"<title>{_escape_html(name)}</title></head><body>"
                f"<pre style=\"white-space:pre-wrap;word-break:break-word\">{escaped}</pre>"
                "</body></html>"
            )
        else:
            content = body
        # 成品沿用原稿文件名（含扩展名），下载后可直接覆盖原文件。
        filename = f"{name}.{native}" if native else f"{name}.{fmt}"
        if fmt == "html" and native != "html":
            filename = f"{name}.html"
        return {
            "ok": True,
            "format": fmt,
            "mode": "replace",
            "filename": filename,
            "content": content,
            "unit_count": len(units),
            "summary": summary,
            "source_path": product.get("source_path", ""),
            "revision": current_revision(root),
        }

    # 降级：格式与原稿不一致时，给逐句对照稿，并在返回值里说明原因。
    if fmt == "json":
        content = json.dumps(document, ensure_ascii=False, indent=2)
    elif fmt == "txt":
        blocks = []
        for index, unit in enumerate(units, start=1):
            blocks.append(
                f"#{index} [{unit.get('status', 'pending')}]\n"
                f"原文：{unit.get('source', '')}\n"
                f"译文：{unit.get('translation', '')}"
            )
        content = f"{name}\n{'=' * 40}\n\n" + "\n\n".join(blocks)
    elif fmt == "md":
        rows = "\n".join(
            f"| {index} | {unit.get('source', '')} | {unit.get('translation', '')} | {unit.get('status', '')} |"
            for index, unit in enumerate(units, start=1)
        )
        content = (
            f"# {name}\n\n"
            f"- 单元：{summary.get('unit_count', 0)}"
            f"（已确认 {summary.get('confirmed_count', 0)}"
            f" / 待确认 {summary.get('pending_count', 0)}"
            f" / 有告警 {summary.get('warning_count', 0)}）\n\n"
            "| # | 原文 | 译文 | 状态 |\n| --- | --- | --- | --- |\n" + rows + "\n"
        )
    else:
        rows = "".join(
            f"<tr><td>{index}</td><td>{_escape_html(unit.get('source'))}</td>"
            f"<td>{_escape_html(unit.get('translation'))}</td>"
            f"<td>{_escape_html(unit.get('status'))}</td></tr>"
            for index, unit in enumerate(units, start=1)
        )
        content = (
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            f"<title>{_escape_html(name)}</title></head><body>"
            f"<h1>{_escape_html(name)}</h1>"
            f"<p>已确认 {summary.get('confirmed_count', 0)} / "
            f"待确认 {summary.get('pending_count', 0)} / "
            f"告警 {summary.get('warning_count', 0)}</p>"
            '<table border="1" cellspacing="0">'
            "<thead><tr><th>#</th><th>原文</th><th>译文</th><th>状态</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></body></html>"
        )
    return {
        "ok": True,
        "format": fmt,
        "mode": "compare",
        "filename": f"{name}.{fmt}",
        "content": content,
        "unit_count": len(units),
        "summary": summary,
        "fallback_reason": product.get("reason", ""),
        "fallback_message": product.get("message", ""),
        "revision": current_revision(root),
    }


# ---------------------------------------------------------------------------
# 总览
# ---------------------------------------------------------------------------


_INBOX_SCAN_TTL_SECONDS = 20.0
_INBOX_SCAN_CACHE: dict[str, tuple[float, tuple[int, int]]] = {}
_INBOX_SUFFIXES = {".json", ".md", ".txt"}


def _inbox_scan(folder: Path) -> tuple[int, int]:
    """递归统计收件箱：返回（受支持文件数, 顶层子目录数）。

    两万多个原稿逐个 ``is_file()`` / ``relative_to()`` 在 Windows 上要 20 秒以上，
    而这里的数字只用于页面统计，因此用 ``os.walk`` 一次遍历并缓存 20 秒。
    """
    key = str(folder)
    now = time.monotonic()
    hit = _INBOX_SCAN_CACHE.get(key)
    if hit is not None and now - hit[0] < _INBOX_SCAN_TTL_SECONDS:
        return hit[1]
    if not folder.is_dir():
        result = (0, 0)
        _INBOX_SCAN_CACHE[key] = (now, result)
        return result
    count = 0
    for _root, dirs, files in os.walk(folder):
        dirs[:] = [name for name in dirs if not name.startswith(".")]
        for name in files:
            if name.startswith("."):
                continue
            if os.path.splitext(name)[1].lower() in _INBOX_SUFFIXES:
                count += 1
    dirs_count = sum(
        1
        for child in folder.iterdir()
        if child.is_dir() and not child.name.startswith(".")
    )
    result = (count, dirs_count)
    _INBOX_SCAN_CACHE[key] = (now, result)
    return result


def apply_contexts(
    updates: list[dict[str, Any]],
    root: str | Path | None = None,
) -> dict[str, Any]:
    """批量补语境：只改发布层镜像里的 ``contexts``，不动译名与状态。

    写进 ``data/staging/release-draft.json``；发布时才回写 ``data/release/``。
    """
    if not updates:
        return {"ok": True, "updated": 0, "revision": current_revision(root)}
    with _LOCK:
        draft = load_release_draft(root)
        char_index = {
            clean_text(row.get("canonical")): row for row in draft["characters"]
        }
        term_index = {clean_text(row.get("src")): row for row in draft["terms"]}
        updated = 0
        for entry in updates:
            src = clean_text(entry.get("src"))
            if not src:
                continue
            contexts = normalize_contexts(entry.get("contexts"))
            if not contexts:
                continue
            category = clean_text(entry.get("category"))
            if category == "角色":
                target = char_index.get(src)
            elif category in TERM_DOMAINS:
                target = term_index.get(src)
            else:
                target = char_index.get(src) or term_index.get(src)
            if target is None:
                continue
            merged = merge_contexts(target.get("contexts"), contexts)
            touched = normalize_contexts(merged) != normalize_contexts(target.get("contexts"))
            if touched:
                target["contexts"] = merged
            # 语境没变也要补来源：发布词库不保存 context_sources，
            # 历史行首次刷新时句子往往与基线一致，旧逻辑会直接跳过，
            # 前端就永远显示不出「来源」。
            sources = normalize_context_sources(entry.get("context_sources"), merged)
            if sources:
                kept = normalize_context_sources(
                    target.get("context_sources"), merged or target.get("contexts")
                )
                before = dict(kept)
                kept.update(sources)
                if kept != before:
                    target["context_sources"] = kept
                    touched = True
            if not touched:
                continue
            updated += 1
        if updated:
            save_release_draft(draft, root)
            bump_revision(get_project_root(root))
        return {
            "ok": True,
            "updated": updated,
            "revision": current_revision(root),
        }


def _merge_context_edit(
    edits: dict[str, dict[str, Any]],
    category: str,
    src: str,
    before: dict[str, Any],
    after: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """把一次语境补充并入改动表，与已有改动合并而不是覆盖。

    同一条目可能先被人工改过译名、再被语境匹配补语境；两者是不同字段的
    改动，应当并存。已有改动时保留其 ``before``（相对上游基线的差异），
    只把 ``contexts`` / ``context_sources`` 合进 ``after``。
    """
    key = _edit_key(category, src)
    existing = edits.get(key)
    if not existing:
        edits[key] = {
            "category": category,
            "src": src,
            "action": "update",
            "before": before,
            "after": after,
            "changed_at": now_iso(),
        }
        return edits

    merged_after = dict(existing.get("after") or {})
    merged_after["contexts"] = after.get("contexts") or []
    if after.get("context_sources"):
        merged_after["context_sources"] = after["context_sources"]
    existing["after"] = merged_after
    existing["changed_at"] = now_iso()
    edits[key] = existing
    return edits


def _staging_review_rows(root: str | Path | None = None) -> list[dict[str, Any]]:
    """把待审定草稿转成审定视图行（origin=staging）。

    草稿通常只有几百条，但同样按批次文件指纹缓存，避免每次请求都比对词库。
    """
    return _cache_rows(
        _staging_fingerprint(root), lambda: _build_staging_review_rows(root)
    )


def _build_staging_review_rows(root: str | Path | None = None) -> list[dict[str, Any]]:
    """实际构建草稿审定行（缓存未命中时才调用）。

    额外标出 ``_is_new``：词库基线里没有这条原文，并入后是「新增」。
    前端据此显示「✨ 新词条」，并区分「新增」与「修改」两种改动。
    """
    release = load_release(root)
    edits = load_edits(root)
    char_srcs = {
        clean_text(row.get("canonical")) for row in release["characters"] if row.get("canonical")
    }
    term_srcs = {
        clean_text(row.get("src")) for row in release["terms"] if row.get("src")
    }
    rows: list[dict[str, Any]] = []
    for item in load_staging(root)["candidates"]:
        row = dict(item)
        row["origin"] = "staging"
        row.setdefault("canonical", clean_text(item.get("src")))
        row.setdefault("source_doc", "")
        row.setdefault("task_id", "")
        category = clean_text(item.get("category"))
        src = clean_text(item.get("src"))
        baseline = char_srcs if category == "角色" else term_srcs
        # 基线里没有，且也没被本地改动补过 → 真正的新增。
        row["_is_new"] = bool(src) and src not in baseline and _edit_key(category, src) not in edits
        row["seq"] = len(rows) + 1
        rows.append(row)
    return rows


def _pending_change_summary(root: str | Path | None = None) -> dict[str, int]:
    """「待写入」统计（带缓存）：词库/草稿/改动任一变化才重算。"""
    key = ("pending", _release_fingerprint(root), _staging_fingerprint(root))
    hit = _ROW_CACHE.get(key)
    if hit is not None:
        return hit
    result = _compute_pending_change_summary(root)
    if len(_ROW_CACHE) >= _ROW_CACHE_LIMIT:
        _ROW_CACHE.clear()
    _ROW_CACHE[key] = result
    return result


def _compute_pending_change_summary(root: str | Path | None = None) -> dict[str, int]:
    """统计「并入后词表会变多少」，供「待并入」提示使用。

    三类来源：
      * ``edits.json`` 里的历史条目改动（编辑 / 删除）；
      * 草稿里词库没有的原文 → 新增；
      * 草稿里词库有但内容不同的 → 修改。

    只统计 ``approved`` 草稿；与词库完全一致的计为 ``unchanged``，
    它们并入时会被清理掉但不改变词表。
    """
    release = load_release(root)
    edits = load_edits(root)
    staging = load_staging(root)

    char_index = {
        clean_text(row.get("canonical")): row
        for row in release["characters"]
        if row.get("canonical")
    }
    term_index = {
        clean_text(row.get("src")): row for row in release["terms"] if row.get("src")
    }

    added = updated = deleted = unchanged = 0
    for edit in edits.values():
        if clean_text(edit.get("action")) == "delete":
            deleted += 1
            continue
        # 与词库一致的改动（before == after）不会改变任何内容，不计入。
        # 统计口径必须与实际并入一致，否则会出现「显示有 N 条待写入，
        # 点写入却提示没有需要写入的改动」。
        if _same_payload(edit.get("before"), edit.get("after")):
            continue
        updated += 1

    for item in staging["candidates"]:
        if clean_text(item.get("status")) != "approved":
            continue
        category = clean_text(item.get("category"))
        src = clean_text(item.get("src"))
        if not src:
            continue
        existing = (
            char_index.get(src) if category == "角色" else term_index.get(src)
        )
        if existing is None:
            added += 1
            continue
        if clean_text(existing.get("target")) != clean_text(item.get("target")):
            updated += 1
        else:
            unchanged += 1

    return {
        "added": added,
        "updated": updated,
        "deleted": deleted,
        "unchanged": unchanged,
        "total": added + updated + deleted,
    }


def _row_changed(base: dict[str, Any], row: dict[str, Any]) -> bool:
    for field in ("target", "translation_note", "status", "ambiguous", "ambiguous_reason"):
        if clean_text(str(base.get(field) or "")) != clean_text(
            str(row.get(field) or "")
        ):
            return True
    if list(base.get("related") or []) != list(row.get("related") or []):
        return True
    return False


def _diff_draft_vs_release(
    release: dict[str, Any], draft: dict[str, Any]
) -> dict[str, list[dict[str, Any]]]:
    """发布层镜像相对发布词库的差异，结构同 ``_apply_pending_edits``。

    改过原文的行（带 ``_src_from``）在新旧两边键不同，按「改名」记成一条
    ``updated``，不再拆成「新增 + 删除」——否则「待写入」会把改个名说成
    动了两条，和审定页「变更 1」的口径也对不上。
    """
    diff: dict[str, list[dict[str, Any]]] = {
        "added": [],
        "updated": [],
        "deleted": [],
    }

    def walk(
        base_items: list[dict[str, Any]],
        draft_items: list[dict[str, Any]],
        key_field: str,
        category_of: Any,
    ) -> None:
        base = {
            clean_text(item.get(key_field)): item
            for item in base_items
            if clean_text(item.get(key_field))
        }
        draft_map = {
            clean_text(item.get(key_field)): item
            for item in draft_items
            if clean_text(item.get(key_field))
        }
        # 本地改过原文的行：新键在 draft、旧键在 base，两者要配成一条「改名」。
        # 已删除的行不进这个映射：改名后又删掉，旧原文必须照样算删除。
        renamed = {
            clean_text(row.get("_src_from")): key
            for key, row in draft_map.items()
            if clean_text(row.get("_src_from"))
            and not row.get("_deleted")
            and clean_text(row.get("_src_from")) in base
            and clean_text(row.get("_src_from")) not in draft_map
        }
        for key, row in draft_map.items():
            if row.get("_deleted"):
                continue
            old = base.get(key)
            renamed_key = True
            if old is None:
                # 改名的新键 → 用旧原文的基线比差异。
                old = base.get(clean_text(row.get("_src_from")))
            else:
                renamed_key = False
            if old is None:
                diff["added"].append(
                    {"category": category_of(row), "src": key, "new": row}
                )
            elif renamed_key or _row_changed(old, row):
                # 只改了原文（其余字段没动）也算一条改动，不能被当成无事发生。
                diff["updated"].append(
                    {
                        "category": category_of(row),
                        "src": key,
                        "old": old,
                        "new": row,
                    }
                )
        for key, old in base.items():
            row = draft_map.get(key)
            if key in renamed and row is None:
                # 旧原文已改名为新键（且新行仍在），不算删除。
                continue
            if row is None or row.get("_deleted"):
                diff["deleted"].append(
                    {"category": category_of(old), "src": key, "old": old}
                )

    walk(release["characters"], draft["characters"], "canonical", lambda row: "角色")
    walk(
        release["terms"],
        draft["terms"],
        "src",
        lambda row: clean_text(row.get("domain")) or "机制",
    )
    # 跨大类改分类在两边列表里各出现一次（旧表删、新表增），
    # 合成一条「修改」，避免预览显示成「新增 1 / 删除 1」。
    added: list[dict[str, Any]] = []
    for item in diff["added"]:
        moved = next(
            (
                row
                for row in diff["deleted"]
                if row["src"] == item["src"] and row["category"] != item["category"]
            ),
            None,
        )
        if moved is None:
            added.append(item)
            continue
        diff["deleted"].remove(moved)
        diff["updated"].append(
            {
                "category": item["category"],
                "src": item["src"],
                "old": moved["old"],
                "new": item["new"],
            }
        )
    diff["added"] = added
    return diff


def _draft_base(
    root: str | Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """取发布层镜像作为发布基线（跳过已删除行），并算出相对词库的差异。"""
    draft = load_release_draft(root)
    release = load_release(root)
    characters = [
        dict(item) for item in draft["characters"] if not item.get("_deleted")
    ]
    terms = [dict(item) for item in draft["terms"] if not item.get("_deleted")]
    return characters, terms, _diff_draft_vs_release(release, draft)


def preview_merge(
    root: str | Path | None = None,
    include_pending: bool = False,
) -> dict[str, Any]:
    """预演一次并入：算清会改什么，但不写任何文件。

    实现方式是「深拷贝词库 → 走一遍并入流程 → 只返回 diff」，所以预览
    结果与实际并入完全一致，不会出现「预览说改 A、实际改了 B」。
    """
    characters, terms, diff = _draft_base(root)
    staging_diff = _preview_staging_changes(
        characters, terms, root=root, include_pending=include_pending
    )
    for key in ("added", "updated", "deleted"):
        diff[key].extend(staging_diff[key])
    return {
        "ok": True,
        "edited": diff,
        "edited_count": len(diff["added"]) + len(diff["updated"]) + len(diff["deleted"]),
        "skipped": staging_diff["skipped"],
        "include_pending": bool(include_pending),
        "revision": current_revision(root),
    }


def _preview_staging_changes(
    characters: list[dict[str, Any]],
    terms: list[dict[str, Any]],
    root: str | Path | None = None,
    include_pending: bool = False,
) -> dict[str, Any]:
    """预演草稿并入的效果：新增 / 修改 / 跳过，不落盘。"""
    staging = load_staging(root)
    wanted = {"approved", "pending"} if include_pending else {"approved"}
    char_index = {
        clean_text(row.get("canonical")): row for row in characters if row.get("canonical")
    }
    term_index = {clean_text(row.get("src")): row for row in terms if row.get("src")}

    added: list[dict[str, Any]] = []
    updated: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for item in staging["candidates"]:
        if clean_text(item.get("status")) not in wanted:
            continue
        category = clean_text(item.get("category"))
        src = clean_text(item.get("src"))
        target = clean_text(item.get("target"))
        if not src:
            continue
        if not target:
            skipped.append({"src": src, "reason": "缺少译名 target，未写入"})
            continue
        existing = (
            char_index.get(src) if category == "角色" else term_index.get(src)
        )
        if existing is None:
            added.append(
                {"category": category, "src": src, "new": {"target": target}}
            )
            continue
        old_target = clean_text(existing.get("target"))
        if target and target != old_target:
            updated.append(
                {
                    "category": category,
                    "src": src,
                    "old": {"target": old_target},
                    "changes": [{"field": "target", "old": old_target, "new": target}],
                }
            )
        else:
            skipped.append({"src": src, "reason": "已存在且无变化"})

    return {"added": added, "updated": updated, "deleted": [], "skipped": skipped}


def all_review_rows(
    root: str | Path | None = None, include_deleted: bool = False
) -> list[dict[str, Any]]:
    """取全部审定视图行（草稿在前、历史在后，不分页）。

    ``include_deleted=False`` 时跳过已记删除改动的条目，供语境匹配等批量
    操作使用——已删除的条目不该再补语境。审定列表则传 ``True``，让这些
    条目以「待删除」灰卡的形式留在页面上，用户可以看清并撤销。
    """
    rows = _staging_review_rows(root)
    for row in _release_review_rows(root):
        if row.get("_edit_deleted") and not include_deleted:
            continue
        row["seq"] = len(rows) + 1
        rows.append(row)
    return rows


def data_counts(root: str | Path | None = None) -> dict[str, Any]:
    release = load_release(root)
    staging = load_staging(root)
    translations = list_translations(root)
    task_dir = tasks_dir(root)
    extract_dir = input_extract_dir(root)
    translate_dir = input_translate_dir(root)
    documents = [item for item in translations["items"]]
    totals = summarize_units(
        [unit for doc in translations["documents"] for unit in doc.get("units") or []]
    )
    characters = release["characters"]
    terms = release["terms"]
    to_extract, to_extract_dirs = _inbox_scan(extract_dir)
    to_translate, to_translate_dirs = _inbox_scan(translate_dir)
    return {
        "ok": True,
        "release": {
            "version": release["manifest"].get("version", "1.0.0"),
            "character_count": len(characters),
            "related_count": sum(1 for item in characters if item.get("related")),
            "term_count": len(terms),
            "mechanism_count": sum(1 for item in terms if item.get("domain") == "机制"),
            "proper_noun_count": sum(1 for item in terms if item.get("domain") == "专名"),
        },
        "staging": {
            "total": len(staging["candidates"]),
            "pending": sum(
                1 for item in staging["candidates"] if item.get("status") == "pending"
            ),
            "approved": sum(
                1 for item in staging["candidates"] if item.get("status") == "approved"
            ),
            "ignored": sum(
                1 for item in staging["candidates"] if item.get("status") == "ignored"
            ),
        },
        "translations": {
            "document_count": len(documents),
            "documents": documents,
            **totals,
        },
        "tasks": {
            "file_count": len([path for path in task_dir.glob("*.json") if path.is_file()])
            if task_dir.is_dir()
            else 0
        },
        "inbox": {
            "to_extract": to_extract,
            "to_translate": to_translate,
            "to_extract_dirs": to_extract_dirs,
            "to_translate_dirs": to_translate_dirs,
        },
        "revision": current_revision(root),
    }