"""JSON 数据存取：release 词库、staging 草稿、翻译产物与导出。

约定：

* 所有写入都是同目录临时文件 + ``os.replace`` 的原子写；
* 每次成功的公开写操作只递增一次 ``data/runtime/revision.txt``；
* 绝不再生成静态 ``workspace.html``，前端通过 revision 轮询 JSON API。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import unicodedata
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .matcher import Matcher
from .parser import parse_document, rebuild_json, rebuild_text, restore_protected
from .paths import (
    get_project_root,
    input_extract_dir,
    input_translate_dir,
    release_dir,
    staging_batches_dir,
    tasks_dir,
    translations_dir,
    working_translations_dir,
)
from .qa import check_translation
from .revision import bump_revision, current_revision
from .schema import (
    CANDIDATE_STATUSES,
    CATEGORIES,
    TERM_DOMAINS,
    UNIT_STATUSES,
    as_bool,
    as_string_list,
    clean_text,
    empty_manifest,
    empty_staging,
    now_iso,
    normalize_alias,
    normalize_candidate,
    normalize_character,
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
            "alias_count": sum(len(item.get("aliases") or []) for item in characters),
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


def save_release(
    characters: list[dict[str, Any]],
    terms: list[dict[str, Any]],
    manifest: dict[str, Any],
    root: str | Path | None = None,
    bump: bool = True,
) -> dict[str, Any]:
    base = release_dir(root)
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
        "alias_count": sum(len(item.get("aliases") or []) for item in characters),
        "term_count": len(terms),
        "mechanism_count": sum(1 for item in terms if item.get("domain") == "机制"),
        "proper_noun_count": sum(1 for item in terms if item.get("domain") == "专名"),
        "ambiguous_character_count": sum(
            1 for item in characters if item.get("ambiguous")
        ),
        "ambiguous_term_count": sum(1 for item in terms if item.get("ambiguous")),
        "revision": current_revision(root),
    }


def _character_row(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "category": "角色",
        "src": clean_text(item.get("canonical")),
        "canonical": clean_text(item.get("canonical")),
        "target": clean_text(item.get("target")),
        "aliases": item.get("aliases") or [],
        "alias_count": len(item.get("aliases") or []),
        "ambiguous": bool(item.get("ambiguous")),
        "ambiguous_reason": clean_text(item.get("ambiguous_reason")),
        # 翻译备注：前端词库卡片需要回显，且只注入翻译流程。
        "translation_note": translation_note_of(item),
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
        "aliases": [],
        "alias_count": 0,
        "ambiguous": bool(item.get("ambiguous")),
        "ambiguous_reason": clean_text(item.get("ambiguous_reason")),
        # 翻译备注：前端词库卡片需要回显，且只注入翻译流程。
        "translation_note": translation_note_of(item),
        "status": clean_text(item.get("status")) or "approved",
        "row_id": f"{domain}::{clean_text(item.get('src'))}",
    }


_RELEASE_CATEGORY_ORDER = {"角色": 0, "机制": 1, "专名": 2}


def _sort_release_rows(rows: list[dict[str, Any]], sort: str) -> list[dict[str, Any]]:
    """翻译词库排序。

    所有模式都以「五十音顺序」作为同值时的稳定次序，避免同组内乱序抖动。
    """
    if sort == "target":
        return sorted(
            rows,
            key=lambda row: (
                _sort_key_literal(str(row.get("target") or "")),
                _sort_key_literal(str(row.get("src") or "")),
            ),
        )
    if sort == "status":
        # 未审定排前面，方便先处理；approved 在后。
        return sorted(
            rows,
            key=lambda row: (
                0 if str(row.get("status") or "approved") != "approved" else 1,
                _sort_key_literal(str(row.get("src") or "")),
            ),
        )
    if sort == "category":
        return sorted(
            rows,
            key=lambda row: (
                _RELEASE_CATEGORY_ORDER.get(str(row.get("category") or ""), 9),
                _sort_key_literal(str(row.get("src") or "")),
            ),
        )
    return sorted(rows, key=lambda row: _sort_key_literal(str(row.get("src") or "")))


def list_release_items(
    category: str = "",
    keyword: str = "",
    page: int = 1,
    page_size: int = 100,
    sort: str = "literal",
    status: str = "",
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
    all_rows = _release_review_rows(root)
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
    needle = clean_text(keyword).casefold()
    if needle:
        rows = [
            row
            for row in rows
            if needle in str(row.get("src", "")).casefold()
            or needle in str(row.get("target", "")).casefold()
            or any(
                needle in str(alias.get("src", "")).casefold()
                or needle in str(alias.get("target", "")).casefold()
                for alias in row.get("aliases") or []
            )
        ]
    rows = _sort_release_rows(rows, sort)
    page = max(1, int(page or 1))
    page_size = min(500, max(1, int(page_size or 100)))
    total = len(rows)
    start = (page - 1) * page_size
    release = load_release(root)
    manifest = release["manifest"] or {}
    return {
        "ok": True,
        "sort": sort,
        "items": rows[start : start + page_size],
        "total": total,
        "all_total": len(all_rows),
        "page": page,
        "page_size": page_size,
        "page_count": max(1, (total + page_size - 1) // page_size),
        "counts": category_counts,
        "version": str(manifest.get("version") or ""),
        "updated_at": str(manifest.get("updated_at") or ""),
        "notes": str(manifest.get("notes") or ""),
        "revision": current_revision(root),
    }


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
        for alias in item.get("aliases") or []:
            src = clean_text(alias.get("src"))
            if src in wanted and src not in targets:
                targets[src] = clean_text(alias.get("target")) or target
    for item in release["terms"]:
        src = clean_text(item.get("src"))
        if src in wanted and src not in targets:
            targets[src] = clean_text(item.get("target"))
    return {"ok": True, "targets": targets}


def _alias_conflicts(
    characters: list[dict[str, Any]],
    canonical: str,
    aliases: list[dict[str, str]],
) -> list[str]:
    """别称不得与任何角色本名或其他角色的别称冲突。"""
    conflicts: list[str] = []
    canonical_set = {clean_text(item.get("canonical")) for item in characters}
    alias_owner: dict[str, str] = {}
    for item in characters:
        owner = clean_text(item.get("canonical"))
        for alias in item.get("aliases") or []:
            alias_owner[clean_text(alias.get("src"))] = owner
    for alias in aliases:
        src = alias["src"]
        if src == canonical:
            conflicts.append(f"别称不得与本名相同：{src}")
        elif src in canonical_set:
            conflicts.append(f"别称与已有角色本名冲突：{src}")
        elif src in alias_owner and alias_owner[src] != canonical:
            conflicts.append(f"别称已归属角色「{alias_owner[src]}」：{src}")
    return conflicts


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

        aliases: list[dict[str, str]] = []
        raw_aliases = item.get("aliases")
        if raw_aliases is None:
            raw_aliases = source_item.get("aliases") or []
        for raw in raw_aliases:
            if not isinstance(raw, dict):
                continue
            alias_src = clean_text(raw.get("src"))
            if not alias_src or alias_src == canonical:
                continue
            alias = {
                "src": alias_src,
                "target": clean_text(raw.get("target")) or target,
                "translation_note": translation_note_of(raw)
                or translation_note_of(item)
                or translation_note_of(source_item),
            }
            if alias not in aliases:
                aliases.append(alias)
        for raw in item.get("add_aliases") or []:
            if not isinstance(raw, dict):
                continue
            alias_src = clean_text(raw.get("src"))
            if not alias_src or alias_src == canonical:
                continue
            alias = {
                "src": alias_src,
                "target": clean_text(raw.get("target")) or target,
                "translation_note": translation_note_of(raw)
                or translation_note_of(item)
                or translation_note_of(source_item),
            }
            if alias not in aliases:
                aliases.append(alias)
        remove = {clean_text(value) for value in item.get("remove_aliases") or []}
        if remove:
            aliases = [alias for alias in aliases if alias["src"] not in remove]

        normalized = normalize_character(
            {
                "canonical": canonical,
                "target": target,
                "aliases": aliases,
                "ambiguous": item.get("ambiguous", source_item.get("ambiguous")),
                "ambiguous_reason": item.get(
                    "ambiguous_reason", source_item.get("ambiguous_reason")
                ),
                "translation_note": translation_note_of(item)
                or translation_note_of(source_item),
                "status": item.get("status", source_item.get("status")),
            }
        )
        conflicts = _alias_conflicts(
            [row for row in characters if row is not existing], canonical, normalized["aliases"]
        )
        if conflicts:
            raise ValueError("；".join(dict.fromkeys(conflicts)))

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
                "ambiguous": item.get("ambiguous", merged_source.get("ambiguous")),
                "ambiguous_reason": item.get(
                    "ambiguous_reason", merged_source.get("ambiguous_reason")
                ),
                "translation_note": translation_note_of(item)
                or translation_note_of(merged_source),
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


def save_review_item(
    item: dict[str, Any],
    root: str | Path | None = None,
) -> dict[str, Any]:
    """审定页统一保存：按 ``origin`` 分流到词库或草稿存储。

    历史词库条目若跨大类改分类（角色 ↔ 术语），两种结构不兼容，
    走「删旧 + 建新」迁移：先删除原条目，再以新分类落库。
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
        old_category = clean_text(item.get("old_category")) or category
        crossed = bool(old_category) and old_category != category
        if crossed:
            delete_release_item(
                kind=old_category,
                src=old_src,
                canonical=old_src if old_category == "角色" else "",
                root=root,
            )
        payload: dict[str, Any] = {
            "category": category,
            "target": clean_text(item.get("target")),
            "ambiguous": item.get("ambiguous"),
            "ambiguous_reason": clean_text(item.get("ambiguous_reason")),
            "translation_note": translation_note_of(item),
        }
        if item.get("status"):
            payload["status"] = clean_text(item["status"])
        if category == "角色":
            payload["canonical"] = src
            payload["old_canonical"] = "" if crossed else old_src
            payload["aliases"] = item.get("aliases") or []
        else:
            payload["src"] = src
            payload["old_src"] = "" if crossed else old_src
            payload["domain"] = category
        result = save_release_item(payload, root=root)
        if crossed:
            result["migrated"] = {"from": old_category, "to": category, "src": old_src}
        return result
    candidate_id = clean_text(item.get("id"))
    if not candidate_id:
        raise ValueError("草稿缺少 id")
    updates = [
        {
            "id": candidate_id,
            "category": category,
            "src": src,
            "target": clean_text(item.get("target")),
            "ambiguous": bool(item.get("ambiguous")),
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
    """审定页统一删除：按 ``origin`` 分流。"""
    origin = clean_text(item.get("origin"))
    if origin == "history":
        return delete_release_item(
            kind=clean_text(item.get("category")),
            src=clean_text(item.get("src")),
            canonical=clean_text(item.get("canonical") or item.get("src"))
            if clean_text(item.get("category")) == "角色"
            else "",
            root=root,
        )
    return delete_candidate(clean_text(item.get("id")), root=root)


def save_release_item(
    item: dict[str, Any],
    root: str | Path | None = None,
) -> dict[str, Any]:
    category = clean_text(item.get("category"))
    kind = clean_text(item.get("kind")).lower()
    if category == "角色" or kind in {"character", "char"} or item.get("canonical"):
        return save_release_character(item, root=root)
    if category in TERM_DOMAINS or kind in {"term", "机制", "专名"} or item.get("domain"):
        return save_release_term(item, root=root)
    raise ValueError("无法判断是角色还是术语")


def delete_release_item(
    kind: str = "",
    src: str = "",
    canonical: str = "",
    root: str | Path | None = None,
) -> dict[str, Any]:
    category = clean_text(kind)
    if category == "角色" or canonical:
        return delete_release_character(canonical or src, root=root)
    if category in TERM_DOMAINS or src:
        return delete_release_term(src, root=root)
    raise ValueError("缺少 kind / src / canonical")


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
        index = {(item.get("category"), item.get("src")): item for item in candidates}
        for candidate in normalized:
            src = clean_text(candidate.get("src"))
            if not src:
                skipped_empty += 1
                continue
            key = (candidate.get("category"), src)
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
            if candidate.get("ambiguous"):
                existing["ambiguous"] = True
            if existing.get("ambiguous"):
                existing["ambiguous_reason"] = (
                    existing.get("ambiguous_reason") or candidate.get("ambiguous_reason") or ""
                )
            else:
                existing["ambiguous_reason"] = ""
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


_ALLOWED_UPDATE_FIELDS = {
    "category",
    "src",
    "target",
    "related",
    "ambiguous",
    "ambiguous_reason",
    "translation_note",
    "status",
    "contexts",
    "source_doc",
    "task_id",
}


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
            if "status" in update and clean_text(update["status"]) not in CANDIDATE_STATUSES:
                errors.append(f"非法状态：{update['status']}")
                continue
            if "category" in update and clean_text(update["category"]) not in CATEGORIES:
                errors.append(f"非法分类：{update['category']}")
                continue
            merged = dict(item)
            for field in _ALLOWED_UPDATE_FIELDS:
                if field not in update:
                    continue
                if field == "ambiguous":
                    merged[field] = as_bool(update[field])
                elif field in {"contexts", "related"}:
                    merged[field] = as_string_list(update[field])
                else:
                    merged[field] = clean_text(update[field])
            category = clean_text(merged.get("category"))
            src = clean_text(merged.get("src"))
            if not src:
                errors.append("原文 src 不能为空")
                continue
            if category not in CATEGORIES:
                errors.append(f"非法分类：{category}")
                continue
            if category != "角色":
                merged["related"] = []
            related = [
                value for value in merged.get("related") or [] if value and value != src
            ]
            merged["related"] = related
            if merged.get("ambiguous"):
                merged["ambiguous"] = True
                if not clean_text(merged.get("ambiguous_reason")):
                    errors.append(f"多义词条缺少消歧说明：{src}")
                    continue
            else:
                merged["ambiguous"] = False
                merged["ambiguous_reason"] = ""
            duplicate = next(
                (
                    other
                    for other in candidates
                    if other.get("id") != candidate_id
                    and other.get("category") == category
                    and clean_text(other.get("src")) == src
                ),
                None,
            )
            if duplicate is not None:
                errors.append(f"重复草稿：{src}")
                continue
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


def merge_alias(
    alias_src: str,
    related_character: str,
    target: str = "",
    candidate_id: str = "",
    root: str | Path | None = None,
) -> dict[str, Any]:
    """把简称 / 候选归并到目标角色本尊的 aliases 下。"""
    alias_src = clean_text(alias_src)
    canonical = clean_text(related_character)
    if not alias_src or not canonical:
        raise ValueError("alias_src 与 related_character 不能为空")
    if alias_src == canonical:
        raise ValueError("别称不得与本名相同")
    with _LOCK:
        release = load_release(root)
        characters = release["characters"]
        existing = next(
            (item for item in characters if clean_text(item.get("canonical")) == canonical),
            None,
        )
        if existing is None:
            raise FileNotFoundError(f"目标角色不存在：{canonical}")
        duplicate_owner = next(
            (
                item
                for item in characters
                if any(
                    clean_text(alias.get("src")) == alias_src
                    for alias in item.get("aliases") or []
                )
            ),
            None,
        )
        if duplicate_owner is not None and clean_text(
            duplicate_owner.get("canonical")
        ) != canonical:
            raise ValueError(
                f"别称已归属角色「{duplicate_owner.get('canonical')}」：{alias_src}"
            )
        if any(
            clean_text(item.get("canonical")) == alias_src for item in characters
        ):
            raise ValueError(f"别称与已有角色本名冲突：{alias_src}")
        aliases = [
            alias for alias in existing.get("aliases") or [] if isinstance(alias, dict)
        ]
        candidate_row = next(
            (
                item
                for item in load_staging(root)["candidates"]
                if candidate_id and str(item.get("id")) == candidate_id
            ),
            None,
        )
        if not any(clean_text(alias.get("src")) == alias_src for alias in aliases):
            aliases.append(
                {
                    "src": alias_src,
                    "target": clean_text(target) or clean_text(existing.get("target")),
                    "translation_note": translation_note_of(candidate_row or {}),
                }
            )
        existing["aliases"] = aliases
        manifest = _release_manifest(
            release["manifest"],
            characters,
            release["terms"],
            "",
            f"别称归并：{alias_src} → {canonical}",
        )
        save_release(characters, release["terms"], manifest, root, bump=True)
        removed = 0
        if candidate_id:
            staging = load_staging(root)
            touched = {
                clean_text(item.get("_batch_file"))
                for item in staging["candidates"]
                if clean_text(item.get("_batch_file"))
            }
            before = len(staging["candidates"])
            kept = [
                item for item in staging["candidates"] if str(item.get("id")) != candidate_id
            ]
            removed = before - len(kept)
            if removed:
                _persist_staging(kept, root, touched=touched, bump=False)
    return {
        "ok": True,
        "alias_src": alias_src,
        "canonical": canonical,
        "aliases": aliases,
        "removed_candidate": removed,
        "revision": current_revision(root),
        "manifest": manifest,
    }


def list_staging(
    status: str = "",
    category: str = "",
    keyword: str = "",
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
        and (
            not needle
            or needle in str(item.get("src", "")).casefold()
            or needle in str(item.get("target", "")).casefold()
            or any(needle in str(context).casefold() for context in item.get("contexts") or [])
        )
    ]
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
        "groups": _group_staging(filtered),
        "revision": current_revision(root),
    }


def _release_review_rows(root: str | Path | None = None) -> list[dict[str, Any]]:
    """把翻译词库的已发布条目转成审定视图行（origin=history）。"""
    release = load_release(root)
    rows: list[dict[str, Any]] = []
    for item in release["characters"]:
        row = _character_row(item)
        row.update(
            {
                "id": f"rel::{row['row_id']}",
                "origin": "history",
                "related": [],
                "contexts": [],
                "source_doc": "",
                "task_id": "",
            }
        )
        rows.append(row)
    for item in release["terms"]:
        row = _term_row(item)
        row.update(
            {
                "id": f"rel::{row['row_id']}",
                "origin": "history",
                "related": [],
                "contexts": [],
                "source_doc": "",
                "task_id": "",
            }
        )
        rows.append(row)
    return rows


def _sort_key_literal(text: str) -> tuple[str, str]:
    """字面排序键：片假名折成平假名，让五十音顺序连贯，再按码位比较。"""
    raw = clean_text(text)
    folded = "".join(
        chr(ord(char) - 0x60) if "\u30a1" <= char <= "\u30f6" else char
        for char in unicodedata.normalize("NFKC", raw)
    )
    return (folded.casefold(), raw.casefold())


def list_review_items(
    status: str = "",
    category: str = "",
    keyword: str = "",
    origin: str = "",
    sort: str = "extract",
    page: int = 1,
    page_size: int = 100,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """提炼审定统一视图：历史词库（release）+ 新提炼（staging）。

    两套存储字段不同，这里统一成审定卡片结构，用 ``origin`` 区分来源：
    ``history`` = 已发布词库，``staging`` = 待审定草稿。
    """
    if sort not in {"extract", "literal"}:
        raise ValueError(f"不支持的排序方式：{sort}")
    staging_items = load_staging(root)["candidates"]
    rows: list[dict[str, Any]] = []
    for item in staging_items:
        row = dict(item)
        row["origin"] = "staging"
        row.setdefault("canonical", clean_text(item.get("src")))
        row.setdefault("aliases", [])
        row.setdefault("alias_count", 0)
        row.setdefault("source_doc", "")
        row.setdefault("task_id", "")
        row["seq"] = len(rows) + 1
        rows.append(row)
    history_rows = _release_review_rows(root)
    for row in history_rows:
        row["seq"] = len(rows) + 1
    rows.extend(history_rows)

    needle = clean_text(keyword).casefold()
    filtered = [
        row
        for row in rows
        if (not status or row.get("status") == status)
        and (not category or row.get("category") == category)
        and (not origin or row.get("origin") == origin)
        and (
            not needle
            or needle in str(row.get("src", "")).casefold()
            or needle in str(row.get("target", "")).casefold()
            or needle in str(row.get("translation_note", "")).casefold()
            or any(
                needle in str(alias.get("src", "")).casefold()
                for alias in row.get("aliases") or []
                if isinstance(alias, dict)
            )
            or any(needle in str(context).casefold() for context in row.get("contexts") or [])
        )
    ]

    status_counts = Counter(str(row.get("status") or "") for row in rows)
    category_counts = Counter(str(row.get("category") or "") for row in rows)
    origin_counts = Counter(str(row.get("origin") or "") for row in rows)
    staging_status = Counter(str(row.get("status") or "") for row in staging_items)

    if sort == "literal":
        filtered.sort(key=lambda row: _sort_key_literal(str(row.get("src") or "")))
    else:
        filtered.sort(key=lambda row: int(row.get("seq") or 0))

    page = max(1, int(page or 1))
    page_size = min(500, max(1, int(page_size or 100)))
    total = len(filtered)
    start = (page - 1) * page_size
    return {
        "ok": True,
        "sort": sort,
        "items": filtered[start : start + page_size],
        "total": len(rows),
        "filtered": total,
        "page": page,
        "page_size": page_size,
        "page_count": max(1, (total + page_size - 1) // page_size),
        "counts": {
            "all": len(rows),
            "pending": status_counts.get("pending", 0),
            "approved": status_counts.get("approved", 0),
            "ignored": status_counts.get("ignored", 0),
        },
        "staging_counts": {
            "pending": staging_status.get("pending", 0),
            "approved": staging_status.get("approved", 0),
            "ignored": staging_status.get("ignored", 0),
        },
        "origins": {
            "history": origin_counts.get("history", 0),
            "staging": origin_counts.get("staging", 0),
        },
        "categories": {
            "角色": category_counts.get("角色", 0),
            "机制": category_counts.get("机制", 0),
            "专名": category_counts.get("专名", 0),
        },
        "groups": _group_staging([row for row in filtered if row.get("origin") == "staging"]),
        "revision": current_revision(root),
    }


def _group_staging(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    for item in items:
        category = str(item.get("category") or "")
        if category == "角色":
            related = item.get("related") or []
            key = f"char::{related[0] if related else item.get('src')}"
            label = str(related[0]) if related else str(item.get("src") or "")
        else:
            key = f"term::{category}"
            label = f"{category}词"
        bucket = buckets.setdefault(
            key, {"key": key, "label": label, "category": category, "items": []}
        )
        bucket["items"].append(item)
    groups = list(buckets.values())
    for group in groups:
        group["count"] = len(group["items"])
        group["pending_count"] = sum(
            1 for item in group["items"] if item.get("status") == "pending"
        )
    groups.sort(key=lambda group: (-group["pending_count"], group["label"]))
    return groups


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
        characters = release["characters"]
        terms = release["terms"]
        manifest = release["manifest"] or empty_manifest()
        staging = load_staging(root)
        wanted = {"approved", "pending"} if include_pending else {"approved"}
        approved = [
            item for item in staging["candidates"] if item.get("status") in wanted
        ]
        char_index = {
            clean_text(item.get("canonical")): item
            for item in characters
            if clean_text(item.get("canonical"))
        }
        term_index = {clean_text(item.get("src")): item for item in terms}
        alias_owner: dict[str, str] = {}
        for item in characters:
            owner = clean_text(item.get("canonical"))
            for alias in item.get("aliases") or []:
                alias_owner[clean_text(alias.get("src"))] = owner

        added_chars = added_aliases = added_terms = 0
        # 「含待审定」并入过的 pending 条目，在草稿获批后原地升级，不重复计数。
        upgraded_characters = upgraded_terms = 0
        skipped: list[dict[str, str]] = []
        merged_ids: set[str] = set()
        # 被跳过的草稿也要移出 staging：词库里已有同名条目，留着只会每次并入重复跳过。
        dropped_ids: set[str] = set()

        # 第一轮：角色本名（related 去掉自指后为空）。
        canonical_items: list[dict[str, Any]] = []
        alias_items: list[dict[str, Any]] = []
        for item in approved:
            if clean_text(item.get("category")) != "角色":
                continue
            src = clean_text(item.get("src"))
            related = [
                value
                for value in item.get("related") or []
                if clean_text(value) and clean_text(value) != src
            ]
            if related:
                alias_items.append(item)
            else:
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
                        "aliases": [],
                        "ambiguous": item.get("ambiguous"),
                        "ambiguous_reason": item.get("ambiguous_reason"),
                        "translation_note": translation_note_of(item),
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
                upgraded_characters += 1
                merged_ids.add(str(item.get("id")))
            elif clean_text(existing.get("target")) in {"", src} and target != src:
                existing["target"] = target
                if not clean_text(existing.get("translation_note")):
                    existing["translation_note"] = translation_note_of(item)
                merged_ids.add(str(item.get("id")))
            else:
                skipped.append({"src": src, "reason": "角色已存在", "id": str(item.get("id"))})

        # 第二轮：别称 / 组合归并到已存在的目标角色本尊。
        for item in alias_items:
            src = clean_text(item.get("src"))
            target = _require_target(item, skipped)
            if not target:
                continue
            related = [
                clean_text(value)
                for value in item.get("related") or []
                if clean_text(value) and clean_text(value) != src
            ]
            parent = next((char_index[name] for name in related if name in char_index), None)
            if parent is None:
                skipped.append({"src": src, "reason": "关联核心本名不存在", "id": str(item.get("id"))})
                continue
            canonical = clean_text(parent.get("canonical"))
            if src == canonical:
                skipped.append({"src": src, "reason": "canonical==alias.src 自指", "id": str(item.get("id"))})
                continue
            owner = alias_owner.get(src)
            if owner is not None and owner != canonical:
                skipped.append({"src": src, "reason": f"别称已归属角色「{owner}」", "id": str(item.get("id"))})
                continue
            aliases = parent.setdefault("aliases", [])
            if any(clean_text(alias.get("src")) == src for alias in aliases):
                merged_ids.add(str(item.get("id")))
                continue
            if src in char_index:
                skipped.append({"src": src, "reason": "别称与角色本名冲突", "id": str(item.get("id"))})
                continue
            aliases.append(
                {
                    "src": src,
                    "target": target,
                    "translation_note": translation_note_of(item),
                }
            )
            alias_owner[src] = canonical
            added_aliases += 1
            merged_ids.add(str(item.get("id")))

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
                        "ambiguous": item.get("ambiguous"),
                        "ambiguous_reason": item.get("ambiguous_reason"),
                        "translation_note": translation_note_of(item),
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
                upgraded_terms += 1
                merged_ids.add(str(item.get("id")))
            elif clean_text(existing.get("target")) in {"", src} and target != src:
                existing["target"] = target
                if not clean_text(existing.get("translation_note")):
                    existing["translation_note"] = translation_note_of(item)
                merged_ids.add(str(item.get("id")))
            else:
                skipped.append({"src": src, "reason": "术语已存在", "id": str(item.get("id"))})

        # 自指消除兜底。
        for character in characters:
            canonical = clean_text(character.get("canonical"))
            character["aliases"] = [
                alias
                for alias in character.get("aliases") or []
                if clean_text(alias.get("src")) and clean_text(alias.get("src")) != canonical
            ]

        version = str(manifest.get("version") or "1.0.0")
        if bump is not None:
            version = _bump_version(version, bump)
        if note_override:
            notes = note_override
        else:
            notes = f"并入：新增角色 {added_chars}、别名 {added_aliases}、术语 {added_terms}"
            if skipped:
                notes += f"；跳过 {len(skipped)} 条"
        manifest.update(_release_manifest(manifest, characters, terms, notes))
        manifest["version"] = version
        save_release(characters, terms, manifest, root, bump=True)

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
    return {
        "ok": True,
        "version": version,
        "version_bumped": bump is not None,
        "added_characters": added_chars,
        "added_aliases": added_aliases,
        "added_terms": added_terms,
        "upgraded_characters": upgraded_characters,
        "upgraded_terms": upgraded_terms,
        "skipped": skipped,
        "character_count": len(characters),
        "alias_count": sum(len(item.get("aliases") or []) for item in characters),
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


def load_translation(doc_name: str, root: str | Path | None = None) -> dict[str, Any]:
    return _read_json(_translation_path(doc_name, root), {})


def load_translation_view(doc_name: str, root: str | Path | None = None) -> dict[str, Any]:
    document = load_translation(doc_name, root)
    if not isinstance(document, dict) or not document:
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


def list_translations(root: str | Path | None = None) -> dict[str, Any]:
    """列出工作区稿件（含未确认）；是否已导出由 ``exported`` 标记。"""
    base = working_translations_dir(root)
    documents: list[dict[str, Any]] = []
    if base.is_dir():
        for path in sorted(base.rglob("*.json")):
            if path.name == "manifest.json":
                continue
            payload = _read_json(path, {})   # 损坏直接报错，不静默隐藏
            if isinstance(payload, dict) and payload.get("units") is not None:
                documents.append(payload)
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


def _inbox_scan(folder: Path) -> tuple[int, int]:
    """递归统计收件箱：返回（受支持文件数, 顶层子目录数）。"""
    if not folder.is_dir():
        return 0, 0
    count = 0
    for path in folder.rglob("*"):
        if not path.is_file():
            continue
        try:
            parts = path.relative_to(folder).parts
        except ValueError:
            parts = (path.name,)
        if any(part.startswith(".") for part in parts):
            continue
        if path.suffix.lower() not in {".json", ".md", ".txt"}:
            continue
        count += 1
    dirs = sum(
        1 for child in folder.iterdir() if child.is_dir() and not child.name.startswith(".")
    )
    return count, dirs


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
            "alias_count": sum(len(item.get("aliases") or []) for item in characters),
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