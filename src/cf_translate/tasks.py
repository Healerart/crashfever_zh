"""task_id 驱动的双线状态机：术语提炼（extract）与正文翻译（translate）。

所有任务持久化在 ``data/tasks/<task_id>.json``，仅做原子 JSON 写入并递增
``data/runtime/revision.txt``；AI 不接触文件路径，只需按步骤提交 JSON。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from . import store
from .dedup import build_units_json, expand_rows
from .extractor import (
    candidates_from_payload,
    normalize_extracted_items,
    read_rule,
    render_extraction_prompt,
    tolerant_json_loads,
)
from .grouping import (
    ANALYSIS_CHUNK_CHARS,
    GROUP_MAX_CHARS,
    GROUP_TARGET_CHARS,
    GROUP_TARGET_UNITS,
    build_analysis_chunks,
    plan_document_flow,
)
from .matcher import Matcher, format_constraints, term_key
from .parser import extract_clean_chunks, parse_document
from .paths import (
    checkups_dir,
    ensure_project_layout,
    get_project_root,
    input_extract_dir,
    input_translate_dir,
    staging_batches_dir,
    tasks_dir,
    runtime_dir,
    translations_dir,
    working_translations_dir,
)
from .prompt_registry import get_prompt_meta, record_injection, render_prompt
from . import profile
from . import profile_align
from .profiles import (
    load_profile_cache,
    register_task,
    release_task,
    save_profile_cache,
    source_sha256,
)
from .qa import check_translation
from .revision import bump_revision, current_revision
from .schema import clean_text, now_iso, translation_note_of
from .style import get_style_guide

_TASK_LOCK = threading.RLock()
TASK_KINDS = ("extract", "translate")

# 任务列表索引：data/tasks 下上万份 JSON，每次列表调用全量解析要 20 秒。
# 按 (mtime_ns, size) 缓存行数据，只重新解析新增/改过的任务文件。
_TASK_INDEX_VERSION = 2
_TASK_INDEX_LOCK = threading.Lock()


def _task_index_path(base: Path, key: str) -> Path:
    folder = runtime_dir(base)
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"tasks-index-{key.strip('-')}.json"


def _load_task_index(base: Path, key: str) -> dict[str, dict[str, Any]]:
    try:
        payload = json.loads(_task_index_path(base, key).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict) or payload.get("version") != _TASK_INDEX_VERSION:
        return {}
    entries = payload.get("entries")
    return entries if isinstance(entries, dict) else {}


def _save_task_index(
    base: Path, key: str, entries: dict[str, dict[str, Any]]
) -> None:
    path = _task_index_path(base, key)
    tmp = path.with_name(f".tasks-index-{key.strip('-')}.{os.getpid()}.tmp")
    try:
        tmp.write_text(
            json.dumps(
                {"version": _TASK_INDEX_VERSION, "entries": entries},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except OSError:
        # 索引只是缓存；写失败不影响列表正确性，下次调用会重建。
        try:
            tmp.unlink()
        except OSError:
            pass


def _cached_task_rows(
    base: Path,
    directory: Path,
    prefix: str,
    build_row: Any,
) -> list[dict[str, Any]]:
    """按文件指纹缓存任务列表行，只解析新增或内容变化的任务 JSON。"""
    if not directory.is_dir():
        return []
    with _TASK_INDEX_LOCK:
        old = _load_task_index(base, prefix)
        entries: dict[str, dict[str, Any]] = {}
        changed = False
        with os.scandir(directory) as scan:
            for item in scan:
                name = item.name
                if not name.startswith(prefix) or not name.endswith(".json"):
                    continue
                try:
                    stat = item.stat()
                except OSError:
                    continue
                stamp = [stat.st_mtime_ns, stat.st_size]
                hit = old.get(name)
                if (
                    isinstance(hit, dict)
                    and hit.get("stamp") == stamp
                    and isinstance(hit.get("row"), dict)
                ):
                    entries[name] = hit
                    continue
                try:
                    task = json.loads(
                        Path(item.path).read_text(encoding="utf-8")
                    )
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(task, dict):
                    continue
                entries[name] = {"stamp": stamp, "row": build_row(task)}
                changed = True
        if set(old) != set(entries):
            changed = True
        if changed:
            _save_task_index(base, prefix, entries)
        return [entry["row"] for entry in entries.values()]


def _extract_task_row(task: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": task.get("task_id"),
        "kind": "extract",
        "status": task.get("status"),
        "created_at": task.get("created_at"),
        "updated_at": task.get("updated_at"),
        "task_name": task.get("task_name")
        or task.get("document_name")
        or "",
        "source_files": task.get("source_files") or [],
        "report_files": _json_report_files(task),
        "match_summary": task.get("match_summary") or {},
        "total_chunks": len(task.get("chunks") or []),
        "candidate_total": task.get("candidate_total", 0),
        "translate_copy": task.get("translate_copy") or {},
        "progress": _extract_progress(task),
    }


def _translate_task_row(task: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": task.get("task_id"),
        "kind": "translate",
        "status": task.get("status"),
        "created_at": task.get("created_at"),
        "updated_at": task.get("updated_at"),
        "source_files": task.get("source_files") or [],
        "document_name": task.get("document_name"),
        "report_files": _json_report_files(task),
        "approved_unique": int(
            (task.get("match_summary") or {}).get("approved_unique", 0)
        ),
        "approved_hits": int(
            (task.get("match_summary") or {}).get("approved_hits", 0)
        ),
        "group_count": len(task.get("groups") or []),
        "unit_count": len(task.get("units") or []),
        "progress": _translate_progress(task),
    }
TRANSLATE_PHASES = ("profiling", "translating", "completed")


# ---------------------------------------------------------------- 基础存取


def _new_task_id(prefix: str, root: str | Path | None = None) -> str:
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    # 64 位随机后缀，并在项目内做一次存在性检查，避免极端同名覆盖。
    for _ in range(100):
        candidate = f"{prefix}-{stamp}-{secrets.token_hex(8)}"
        if not _task_path(candidate, root).exists():
            return candidate
    raise RuntimeError("无法生成唯一的 task_id")


def _task_path(task_id: str, root: str | Path | None = None) -> Path:
    safe = clean_text(task_id)
    if not safe or "/" in safe or "\\" in safe or ".." in safe:
        raise ValueError("非法 task_id")
    return tasks_dir(root) / f"{safe}.json"


def _read_task(task_id: str, root: str | Path | None = None) -> dict[str, Any]:
    path = _task_path(task_id, root)
    if not path.is_file():
        raise FileNotFoundError(f"任务不存在：{task_id}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"任务文件损坏：{path.name}") from error
    if not isinstance(data, dict):
        raise ValueError(f"任务文件格式错误：{path.name}")
    return data


def _write_task(task: dict[str, Any], root: str | Path | None = None) -> int:
    base = get_project_root(root)
    ensure_project_layout(base)
    task["updated_at"] = now_iso()
    path = _task_path(str(task["task_id"]), base)
    temp = path.with_name(f".{path.name}.{secrets.token_hex(3)}.tmp")
    payload = json.dumps(task, ensure_ascii=False, indent=2)
    temp.write_text(payload + "\n", encoding="utf-8")
    temp.replace(path)
    return bump_revision(base)


def _collect_source_files(folder: Path) -> list[Path]:
    return [
        path
        for path in sorted(folder.rglob("*"))
        if path.is_file()
        and path.suffix.lower() in {".json", ".md", ".markdown", ".txt"}
        and not path.name.startswith(".")
        and not any(part.startswith(".") for part in path.relative_to(folder).parts)
    ]


def _resolve_files(
    names: str | Iterable[str] | None,
    folder: Path,
    root: str | Path | None = None,
    default_folder: Path | None = None,
) -> list[Path]:
    base = get_project_root(root)
    default_folder = default_folder or folder
    if names is None or names == "" or names == []:
        folder.mkdir(parents=True, exist_ok=True)
        files = _collect_source_files(default_folder)
        if not files:
            raise ValueError(f"{default_folder} 下没有可处理的 .txt/.md/.json 原文")
        return files
    if isinstance(names, str):
        names = [names]
    files: list[Path] = []
    for name in names:
        text = str(name or "").strip()
        if not text:
            continue
        candidate = Path(text)
        if candidate.is_absolute():
            if candidate.is_dir():
                files.extend(_collect_source_files(candidate))
                continue
            if not candidate.is_file():
                raise FileNotFoundError(text)
            files.append(candidate)
            continue
        for base_folder in (folder, default_folder, base):
            candidate = base_folder / text
            if candidate.is_dir():
                nested = _collect_source_files(candidate)
                if not nested:
                    raise ValueError(f"子目录内没有可处理的原文：{text}")
                files.extend(nested)
                break
            if candidate.is_file():
                files.append(candidate)
                break
        else:
            raise FileNotFoundError(f"找不到原文：{text}")
    if not files:
        raise ValueError("source_files 不能为空")
    unique: list[Path] = []
    seen: set[str] = set()
    for path in files:
        key = str(path.resolve())
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def _rel_name(path: Path, folder: Path) -> str:
    try:
        return path.resolve().relative_to(folder.resolve()).as_posix()
    except ValueError:
        return path.name


def derive_document_name(files: list[Path], folder: Path) -> str:
    """单文件取去后缀文件名；多文件若同属一个顶层子目录则取目录名。"""
    if len(files) == 1:
        return clean_text(Path(files[0]).stem)
    rels = [_rel_name(path, folder) for path in files]
    heads = {rel.split("/", 1)[0] for rel in rels if "/" in rel}
    if len(heads) == 1 and all("/" in rel for rel in rels):
        return clean_text(next(iter(heads)))
    return ""


# ---------------------------------------------------------------- 命中报告

_SAFE_REPORT_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def safe_report_name(name: str, fallback: str = "task") -> str:
    text = _SAFE_REPORT_RE.sub("_", clean_text(name) or fallback)
    text = " ".join(text.split()).strip(" .")
    return (text or fallback)[:80]


def _approved_hit_rows(texts: list[str], matcher: Matcher) -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for text in texts:
        for match in matcher.match(text):
            key = str(match.get("key") or term_key(match))
            if not key:
                continue
            row = rows.get(key)
            if row is None:
                row = {
                    "key": key,
                    "src": match.get("src"),
                    "target": match.get("target"),
                    "kind": match.get("kind"),
                    "category": match.get("category") or match.get("domain"),
                    "canonical": match.get("canonical") or "",
                    "character_target": match.get("character_target") or "",
                    "ambiguous": bool(match.get("ambiguous")),
                    "ambiguous_reason": match.get("ambiguous_reason") or "",
                    "translation_note": match.get("translation_note") or "",
                    "count": 0,
                }
                rows[key] = row
            row["count"] += 1
    return sorted(rows.values(), key=lambda row: (-int(row["count"]), str(row["src"])))


def _staging_hit_rows(texts: list[str], base: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in store.load_staging(base)["candidates"]:
        src = clean_text(item.get("src"))
        if not src or len(src) < 2:
            continue
        count = sum(text.count(src) for text in texts)
        if count <= 0:
            continue
        rows.append(
            {
                "id": item.get("id"),
                "src": src,
                "target": clean_text(item.get("target")),
                "category": clean_text(item.get("category")),
                "status": clean_text(item.get("status")),
                "count": count,
                "translation_note": translation_note_of(item),
            }
        )
    return sorted(rows, key=lambda row: (-int(row["count"]), str(row["src"])))


def _match_summary(
    approved: list[dict[str, Any]],
    staging: list[dict[str, Any]],
) -> dict[str, int]:
    return {
        "approved_unique": len(approved),
        "approved_hits": sum(int(row["count"]) for row in approved),
        "staging_unique": len(staging),
        "staging_hits": sum(int(row["count"]) for row in staging),
    }


def _json_report_files(task: dict[str, Any]) -> dict[str, str]:
    """只暴露 JSON 报告路径，兼容旧任务里遗留的 md 字段。"""
    files = task.get("report_files") or {}
    json_path = clean_text(files.get("json")) if isinstance(files, dict) else ""
    return {"json": json_path} if json_path else {}


def _write_report_files(
    task: dict[str, Any], kind: str, report: dict[str, Any], base: Path
) -> dict[str, str]:
    folder = checkups_dir(base)
    folder.mkdir(parents=True, exist_ok=True)
    stem = safe_report_name(
        report.get("document_name") or report.get("task_name") or task.get("task_id"),
        fallback=str(task.get("task_id") or "task"),
    )
    task_id = str(task.get("task_id") or "task")
    json_path = folder / f"{kind}_{stem}_{task_id}.json"
    # 命中报告只保留 JSON，不再生成重复的 Markdown 副本。
    (folder / f"{kind}_{stem}_{task_id}.md").unlink(missing_ok=True)
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {"json": str(json_path)}


def _build_extract_report(
    task: dict[str, Any], texts: list[str], base: Path
) -> dict[str, Any]:
    # 提炼报告与参考词库同口径：按原文半角/全角区分。
    matcher = Matcher.load(base, fold_width=False)
    approved = _approved_hit_rows(texts, matcher)
    staging = _staging_hit_rows(texts, base)
    ambiguous = [
        {
            "src": row["src"],
            "target": row["target"],
            "reason": row["ambiguous_reason"],
        }
        for row in approved
        if row["ambiguous"]
    ]
    notes = [
        {
            "src": row["src"],
            "target": row["target"],
            "translation_note": row["translation_note"],
        }
        for row in approved
        if row["translation_note"]
    ]
    documents = [
        {
            "source_file": str(chunk.get("source_doc") or ""),
            "chunk_id": str(chunk.get("chunk_id") or ""),
            "text": str(chunk.get("text") or ""),
        }
        for chunk in task.get("chunks") or []
        if str(chunk.get("text") or "").strip()
    ]
    return {
        "task_id": task.get("task_id"),
        "kind": "extract",
        "task_name": task.get("task_name") or task.get("document_name") or "",
        "document_name": task.get("document_name") or task.get("task_name") or "",
        "source_files": task.get("source_files") or [],
        "documents": documents,
        "generated_at": now_iso(),
        "match_summary": _match_summary(approved, staging),
        "approved_terms": approved,
        "staging_terms": staging,
        "ambiguous": ambiguous,
        "translation_notes": notes,
    }


def _build_translate_report(
    task: dict[str, Any], texts: list[str], base: Path
) -> dict[str, Any]:
    matcher = Matcher.load(base)
    approved = _approved_hit_rows(texts, matcher)
    ambiguous = [
        {
            "src": row["src"],
            "target": row["target"],
            "reason": row["ambiguous_reason"],
        }
        for row in approved
        if row["ambiguous"]
    ]
    notes = [
        {
            "src": row["src"],
            "target": row["target"],
            "translation_note": row["translation_note"],
        }
        for row in approved
        if row["translation_note"]
    ]
    # 报告只带翻译分组，不再塞整篇原文：同组内容与翻译阶段看到的上下文一致，
    # 页面也能按组折叠，避免一打开就是几十万字。
    groups: list[dict[str, Any]] = []
    group_total = len(task.get("groups") or [])
    for index, group in enumerate(task.get("groups") or []):
        text = str(group.get("text") or "").strip()
        if not text:
            continue
        groups.append(
            {
                "group_id": str(group.get("group_id") or ""),
                "index": int(group.get("index", index)),
                "part": int(group.get("part") or index + 1),
                "part_count": int(group.get("part_count") or group_total),
                "unit_count": int(
                    group.get("unit_count") or len(group.get("unit_ids") or [])
                ),
                "char_count": int(group.get("char_count") or len(text)),
                "source_file": str(group.get("source_doc") or ""),
                "text": text,
            }
        )
    return {
        "task_id": task.get("task_id"),
        "kind": "translate",
        "task_name": task.get("task_name") or task.get("document_name") or "",
        "document_name": task.get("document_name") or task.get("task_name") or "",
        "source_files": task.get("source_files") or [],
        "groups": groups,
        "generated_at": now_iso(),
        "match_summary": _match_summary(approved, []),
        "approved_terms": approved,
        "staging_terms": [],
        "ambiguous": ambiguous,
        "translation_notes": notes,
    }


def _ensure_translation_skeleton(task: dict[str, Any], base: Path) -> str:
    """译文文档不存在时写入初始骨架（空译文 + 命中 + 分组 + task_id）。"""
    doc_name = clean_text(task.get("document_name")) or str(task.get("task_id"))
    safe_name = store._safe_doc_name(doc_name)
    path = store._translation_path(safe_name, base)
    if path.is_file():
        return ""
    units = task.get("units") or []
    store.save_translation(
        doc_name,
        [
            {"unit_id": unit.get("unit_id"), "source": unit.get("source", "")}
            for unit in units
            if unit.get("unit_id")
        ],
        source_file="、".join(task.get("source_files") or []),
        mode="replace",
        task_id=str(task.get("task_id") or ""),
        groups=[
            {
                "group_id": group.get("group_id"),
                "index": group.get("index"),
                "unit_ids": group.get("unit_ids") or [],
                "unit_count": group.get("unit_count"),
                "char_count": group.get("char_count"),
            }
            for group in task.get("groups") or []
        ],
        root=base,
    )
    return str(path)


def get_task_report(
    task_id: str,
    fmt: str = "json",
    root: str | Path | None = None,
) -> dict[str, Any]:
    """读取（必要时按任务数据重建）某任务的命中报告。"""
    base = get_project_root(root)
    task = _read_task(task_id, base)
    kind = str(task.get("kind") or "")
    if kind not in {"extract", "translate"}:
        raise ValueError(f"任务类型不支持报告：{task_id}")
    if clean_text(fmt).lower() in {"md", "markdown"}:
        raise ValueError("命中报告仅提供 JSON 格式")
    files = _json_report_files(task)
    json_text = clean_text(files.get("json"))
    json_path = Path(json_text) if json_text else None
    cached: dict[str, Any] | None = None
    if json_path is not None and json_path.is_file():
        try:
            loaded = json.loads(json_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cached = loaded
        except (OSError, json.JSONDecodeError):
            cached = None
    # 旧版翻译报告只有整篇 documents、没有分组 groups：按当前任务数据重建。
    # 提炼报告仍以 documents（切块）为原稿内容，保持不变。
    stale = cached is None
    if not stale and kind == "translate":
        stale = "groups" not in cached or "documents" in cached
    elif not stale:
        stale = "documents" not in cached
    if stale:
        if kind == "extract":
            texts = [str(chunk.get("text") or "") for chunk in task.get("chunks") or []]
            report = _build_extract_report(task, texts, base)
        else:
            texts = [str(unit.get("source") or "") for unit in task.get("units") or []]
            report = _build_translate_report(task, texts, base)
        files = _write_report_files(task, kind, report, base)
        task["report_files"] = files
        task["match_summary"] = report["match_summary"]
        _write_task(task, base)
        json_path = Path(files["json"])
        cached = report
    return {
        "ok": True,
        "task_id": task_id,
        "format": "json",
        "path": str(json_path),
        "report": cached,
    }


def _launch_folder(folder: Path, select: Path | None = None) -> None:
    """在系统文件管理器中打开目录；测试可 monkeypatch 此函数。

    传入 ``select`` 时尝试选中该文件：
    - Windows：``explorer /select,<file>`` 会在资源管理器里高亮该文件；
      直接打开目录（``os.startfile``）无法高亮。
    - macOS：``open -R <file>`` 等价于「在 Finder 中显示」。
    - Linux：多数文件管理器不支持选中，退化为打开所在目录。
    """
    folder = Path(folder)
    target = Path(select) if select else None
    if sys.platform.startswith("win"):
        if target and target.exists():
            # /select 需要反斜杠路径；用 Popen 避免阻塞。
            subprocess.Popen(["explorer", f"/select,{target.resolve()}"])
            return
        os.startfile(str(folder))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        if target and target.exists():
            subprocess.Popen(["open", "-R", str(target)])
            return
        subprocess.Popen(["open", str(folder)])
    else:
        subprocess.Popen(["xdg-open", str(folder)])


def open_export_folder(doc_name: str, root: str | Path | None = None) -> dict[str, Any]:
    """打开某份译稿在 ``output/translations`` 下的导出目录，并尽量选中产物文件。

    与 ``open_report_folder`` 的区别：那个指向体检报告（output/checkups），
    这个指向确认后导出的成品译文，是用户真正要拿走的东西。
    """
    base = get_project_root(root)
    folder = translations_dir(base).resolve()
    if not folder.is_dir():
        raise ValueError("导出目录尚未生成：还没有任何译稿确认导出")
    # 按文档名在同目录下找同名产物（任意扩展名），优先选中它。
    stem = Path(str(doc_name or "")).stem
    selected: Path | None = None
    if stem:
        for candidate in folder.glob(stem + ".*"):
            if candidate.is_file():
                selected = candidate
                break
    _launch_folder(folder, select=selected)
    return {
        "ok": True,
        "doc_name": doc_name,
        "path": str(folder),
        "selected": str(selected) if selected else "",
        "message": f"已在文件管理器中打开：{folder}",
    }


def open_report_folder(task_id: str, root: str | Path | None = None) -> dict[str, Any]:
    """打开任务 JSON 报告所在的 output/checkups 目录，并尽量选中该报告。"""
    base = get_project_root(root)
    report = get_task_report(task_id, root=base)
    path = Path(str(report.get("path") or "")).resolve()
    folder = path.parent
    allowed = checkups_dir(base).resolve()
    if folder != allowed and allowed not in folder.parents:
        raise ValueError("报告路径不在 output/checkups 内")
    _launch_folder(folder, select=path if path.is_file() else None)
    return {
        "ok": True,
        "task_id": task_id,
        "path": str(folder),
        "selected": str(path) if path.is_file() else "",
        "message": f"已在文件管理器中打开：{folder}",
    }


def directory_hint(source_files: Any, folder: Path) -> str:
    """若调用方直接传入子目录名，用目录名作为任务/文档名。"""
    if isinstance(source_files, str) and source_files.strip():
        candidate = folder / source_files.strip()
        if candidate.is_dir():
            return clean_text(Path(source_files.strip().rstrip("/\\")).name)
    return ""


def _progress_percent(done: int, total: int) -> int:
    if total <= 0:
        return 100
    return max(0, min(100, int(round(done * 100 / total))))


# ---------------------------------------------------------------- 提炼任务


def _copy_extracted_sources_to_translate(
    task: dict[str, Any], base: Path
) -> dict[str, Any]:
    """把提炼完成的原稿复制到翻译收件箱，保留相对目录结构。"""
    extract_root = input_extract_dir(base).resolve()
    translate_root = input_translate_dir(base).resolve()
    copied: list[str] = []
    skipped: list[str] = []
    missing: list[str] = []
    errors: list[dict[str, str]] = []
    for relative in task.get("source_files") or []:
        rel_path = Path(str(relative))
        if rel_path.is_absolute() or ".." in rel_path.parts:
            missing.append(str(relative))
            continue
        source = (extract_root / rel_path).resolve()
        target = (translate_root / rel_path).resolve()
        if extract_root not in source.parents and source != extract_root:
            missing.append(str(relative))
            continue
        if translate_root not in target.parents and target != translate_root:
            missing.append(str(relative))
            continue
        if not source.is_file():
            missing.append(str(relative))
            continue
        if target.exists():
            skipped.append(str(relative))
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        except OSError as exc:
            errors.append({"file": str(relative), "error": str(exc)})
            continue
        copied.append(str(relative))
    result = {
        "copied": copied,
        "skipped": skipped,
        "missing": missing,
        "errors": errors,
    }
    task["translate_copy"] = result
    return result


def _extract_progress(task: dict[str, Any]) -> dict[str, Any]:
    chunks = task.get("chunks") or []
    total = len(chunks)
    done = sum(1 for chunk in chunks if chunk.get("status") == "submitted")
    claimed = sum(
        1
        for chunk in chunks
        if chunk.get("status") != "submitted" and _claim_is_active(chunk)
    )
    return {
        "total": total,
        "done": done,
        "claimed": claimed,
        "remaining": total - done,
        "percent": _progress_percent(done, total),
        "step_index": int(task.get("step_index") or 0),
        "candidate_total": int(task.get("candidate_total") or 0),
        "phase": "extract" if task.get("status") != "completed" else "completed",
    }


_CLAIM_MIN_TTL = 30
_CLAIM_MAX_TTL = 24 * 3600
_CLAIM_DEFAULT_TTL = 900


def _claim_expiry(value: str) -> datetime | None:
    """解析领取时间；无时区旧值按 UTC 处理。"""
    text = clean_text(value)
    if not text:
        return None
    try:
        expires = datetime.fromisoformat(text)
    except ValueError:
        return None
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires


def _claim_is_active(chunk: dict[str, Any], at: datetime | None = None) -> bool:
    expires = _claim_expiry(chunk.get("claim_expires_at"))
    return bool(expires and expires > (at or datetime.now(timezone.utc)))


def _claim_public(chunk: dict[str, Any]) -> dict[str, Any]:
    # 凭证只走 MCP 的 next→submit 链路，不在管理台/任务详情里回显。
    return {
        "claimed": _claim_is_active(chunk),
        "claimed_at": chunk.get("claimed_at") or "",
        "claim_expires_at": chunk.get("claim_expires_at") or "",
    }


def _clear_claim(chunk: dict[str, Any]) -> None:
    for field in ("claim_token", "claimed_by", "claimed_at", "claim_expires_at"):
        chunk[field] = ""


def init_extract_task(
    source_files: str | Iterable[str] | None = None,
    max_chunk_chars: int = 3000,
    root: str | Path | None = None,
    recursive: bool = True,
    task_name: str = "",
    output_report: bool = True,
) -> dict[str, Any]:
    """按文件批量建任务：**一个文件一个任务**，任务之间完全隔离。

    与 ``init_translate_task`` 一致：传目录时展开成目录内的每个文件，各自
    独立建任务。多文件返回 ``tasks`` / ``task_ids``；单文件额外平铺首个任务
    的字段，保持旧形状。
    """
    base = get_project_root(root)
    ensure_project_layout(base)
    folder = input_extract_dir(base)
    files = _resolve_files(
        source_files,
        folder,
        base,
        default_folder=folder if recursive else folder,
    )
    if not files:
        raise ValueError("未指定任何原文文件")
    created = [
        _init_single_extract_task(
            path,
            folder=folder,
            base=base,
            max_chunk_chars=max_chunk_chars,
            task_name=task_name if len(files) == 1 else "",
            output_report=output_report,
        )
        for path in files
    ]
    first = created[0]
    payload: dict[str, Any] = {
        "ok": True,
        "task_count": len(created),
        "tasks": created,
        "task_ids": [item["task_id"] for item in created],
        "revision": first["revision"],
    }
    if len(created) == 1:
        payload.update({k: v for k, v in first.items() if k != "revision"})
    return payload


def _extraction_matcher(base: Path) -> Matcher:
    """提炼参考词：已发布 approved + 草稿层全部待确认条目。

    翻译用的 ``Matcher.load`` 仍只读 approved 发布库；这里单独构建，
    避免草稿词污染正文翻译约束。
    """
    release = store.load_release(base)
    characters = [
        dict(item)
        for item in release["characters"]
        if clean_text(item.get("status") or "approved") == "approved"
    ]
    terms = [
        dict(item)
        for item in release["terms"]
        if clean_text(item.get("status") or "approved") == "approved"
    ]
    for item in store.load_staging(base)["candidates"]:
        entry = dict(item)
        entry["status"] = "approved"
        category = clean_text(entry.get("category"))
        if category == "角色":
            entry["canonical"] = clean_text(entry.get("src"))
            characters.append(entry)
        else:
            entry["src"] = clean_text(entry.get("src"))
            entry["domain"] = category or "专名"
            terms.append(entry)
    # 提炼阶段：参考词库按原文半角/全角区分，不折叠宽度。
    return Matcher(characters=characters, terms=terms, fold_width=False)


def _init_single_extract_task(
    path: Path,
    *,
    folder: Path,
    base: Path,
    max_chunk_chars: int = 3000,
    task_name: str = "",
    output_report: bool = True,
) -> dict[str, Any]:
    """单个源文件建一个提炼任务；任务名默认取文件相对路径去扩展名。"""
    relative = _rel_name(path, folder)
    derived_name = clean_text(task_name) or relative.rsplit(".", 1)[0]
    matcher = _extraction_matcher(base)
    chunks: list[dict[str, Any]] = []
    for chunk in extract_clean_chunks(path, max_chunk_chars=max_chunk_chars):
        chunk["source_doc"] = relative
        chunk["reference_terms"] = _reference_rows(chunk["text"], matcher)
        chunk["status"] = "pending"
        chunk["submitted_at"] = ""
        chunk["accepted"] = 0
        chunk["merged"] = 0
        chunk["rejected"] = 0
        chunk["claim_token"] = ""
        chunk["claimed_by"] = ""
        chunk["claimed_at"] = ""
        chunk["claim_expires_at"] = ""
        chunks.append(chunk)
    if not chunks:
        raise ValueError(f"原文中没有可提炼的文本：{relative}")
    for index, chunk in enumerate(chunks, start=1):
        chunk["chunk_id"] = f"chunk_{index:04d}"
    task = {
        "task_id": _new_task_id("ext", base),
        "kind": "extract",
        "status": "in_progress",
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "task_name": derived_name,
        "document_name": derived_name,
        "source_files": [relative],
        "max_chunk_chars": int(max_chunk_chars),
        "chunks": chunks,
        "step_index": 0,
        "candidate_total": 0,
        "prompt_key": "term_extraction",
        "report_files": {},
        "match_summary": {},
    }
    report: dict[str, Any] | None = None
    if output_report:
        report = _build_extract_report(
            task, [str(chunk.get("text") or "") for chunk in chunks], base
        )
        task["report_files"] = _write_report_files(task, "extract", report, base)
        task["match_summary"] = report["match_summary"]
    revision = _write_task(task, base)
    return {
        "ok": True,
        "task_id": task["task_id"],
        "kind": "extract",
        "status": task["status"],
        "task_name": task["task_name"],
        "document_name": task["document_name"],
        "source_files": task["source_files"],
        "total_chunks": len(chunks),
        "progress": _extract_progress(task),
        "report_files": task["report_files"],
        "match_summary": task["match_summary"],
        "match_report": report,
        "chunks_summary": [
            {
                "chunk_id": chunk["chunk_id"],
                "source_doc": chunk["source_doc"],
                "char_count": chunk["char_count"],
                "reference_terms": chunk["reference_terms"],
                "reference_count": len(chunk["reference_terms"]),
            }
            for chunk in chunks
        ],
        "revision": revision,
    }


def _reference_rows(text: str, matcher: Matcher) -> list[dict[str, Any]]:
    from .extractor import reference_for_text

    return reference_for_text(text, matcher)


def get_extract_task(task_id: str, root: str | Path | None = None) -> dict[str, Any]:
    task = _read_task(task_id, root)
    if task.get("kind") != "extract":
        raise ValueError(f"不是术语提炼任务：{task_id}")
    return {
        "ok": True,
        "task_id": task["task_id"],
        "kind": "extract",
        "status": task.get("status"),
        "task_name": task.get("task_name") or task.get("document_name") or "",
        "document_name": task.get("document_name") or task.get("task_name") or "",
        "report_files": _json_report_files(task),
        "match_summary": task.get("match_summary") or {},
        "created_at": task.get("created_at"),
        "updated_at": task.get("updated_at"),
        "source_files": task.get("source_files") or [],
        "progress": _extract_progress(task),
        "chunks": [
            {
                "chunk_id": chunk.get("chunk_id"),
                "source_doc": chunk.get("source_doc"),
                "char_count": chunk.get("char_count"),
                "status": chunk.get("status"),
                "reference_terms": chunk.get("reference_terms") or [],
                "accepted": chunk.get("accepted", 0),
                "merged": chunk.get("merged", 0),
                "rejected": chunk.get("rejected", 0),
                "claim": _claim_public(chunk),
                "text": chunk.get("text", ""),
            }
            for chunk in task.get("chunks") or []
        ],
        "candidate_total": task.get("candidate_total", 0),
        "translate_copy": task.get("translate_copy") or {},
    }


def list_extract_tasks(root: str | Path | None = None) -> dict[str, Any]:
    base = get_project_root(root)
    tasks = _cached_task_rows(
        base, tasks_dir(base), "ext-", _extract_task_row
    )
    # updated_at 相同的任务（同一批提交）用 task_id 兜底，保证列表顺序稳定，
    # 游标分页不会因为同秒任务而错位。
    tasks.sort(
        key=lambda row: (str(row.get("updated_at") or ""), str(row.get("task_id") or "")),
        reverse=True,
    )
    return {"tasks": tasks, "count": len(tasks)}


def next_extract_step(
    task_id: str,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """领取下一个待提炼切块。

    服务端自动挑一个未被有效领取的切块，返回 ``claim_token`` 作为唯一归属凭证；
    提交时原样回传即可，不需要任何调用方身份参数。领取有 TTL，过期后该切块
    重新进入可领取队列。
    """
    base = get_project_root(root)
    ttl = _CLAIM_DEFAULT_TTL
    with _TASK_LOCK:
        task = _read_task(task_id, base)
        if task.get("kind") != "extract":
            raise ValueError(f"不是术语提炼任务：{task_id}")
        if task.get("status") == "completed":
            return {
                "ok": True,
                "task_id": task_id,
                "status": "completed",
                "progress": _extract_progress(task),
                "message": "全部切块已提炼完成，可进入候选审核与发布。",
            }
        chunks = task.get("chunks") or []
        if not chunks or all(
            chunk.get("status") == "submitted" for chunk in chunks
        ):
            task["status"] = "completed"
            task["completed_at"] = now_iso()
            copy_result = _copy_extracted_sources_to_translate(task, base)
            revision = _write_task(task, base)
            return {
                "ok": True,
                "task_id": task_id,
                "status": "completed",
                "progress": _extract_progress(task),
                "translate_copy": copy_result,
                "revision": revision,
                "message": "全部切块已提炼完成。",
            }
        now = datetime.now(timezone.utc)
        start = int(task.get("step_index") or 0)
        start = min(max(start, 0), len(chunks))
        order = list(range(start, len(chunks))) + list(range(0, start))
        selected: int | None = None
        for position in order:
            chunk = chunks[position]
            if chunk.get("status") == "submitted":
                continue
            # 只认「有没有被有效领取」，不关心是谁领的。
            if _claim_is_active(chunk, now):
                continue
            selected = position
            break
        if selected is None:
            return {
                "ok": True,
                "task_id": task_id,
                "status": "waiting",
                "progress": _extract_progress(task),
                "message": "当前所有待提炼切块均已被领取，请稍后重试。",
                "retry_after": 5,
            }
        chunk = chunks[selected]
        token = secrets.token_hex(8)
        chunk["claim_token"] = token
        chunk["claimed_at"] = now_iso()
        chunk["claim_expires_at"] = (
            now + timedelta(seconds=ttl)
        ).isoformat(timespec="seconds")
        task["step_index"] = selected
        if task.get("status") != "completed":
            task["status"] = "in_progress"
        revision = _write_task(task, base)
        progress = _extract_progress(task)
    prompt = render_extraction_prompt(
        chunk.get("text", ""),
        chunk.get("reference_terms") or [],
        base,
        template=read_rule("term_extraction.md", base),
    )
    injection = record_injection(
        "extract",
        "term_extraction",
        "next_extract_step",
        prompt,
        base,
        meta={
            "task_id": task_id,
            "chunk_id": chunk.get("chunk_id"),
            "step_index": selected,
            "source_doc": chunk.get("source_doc"),
        },
    )
    return {
        "ok": True,
        "task_id": task_id,
        "status": task.get("status"),
        "step_index": selected,
        "chunk_id": chunk.get("chunk_id"),
        "chunk": {
            "chunk_id": chunk.get("chunk_id"),
            "source_doc": chunk.get("source_doc"),
            "char_count": chunk.get("char_count"),
            "text": chunk.get("text", ""),
            "reference_terms": chunk.get("reference_terms") or [],
        },
        "claim": {
            "token": token,
            "expires_at": chunk.get("claim_expires_at"),
        },
        "claim_token": token,
        "claim_expires_at": chunk.get("claim_expires_at"),
        "progress": progress,
        "revision": revision,
        "prompt_key": "term_extraction",
        "rules_path": "rules/term_extraction.md",
        "output_contract": get_prompt_meta("term_extraction")["output_contract"],
        "prompt": prompt,
        "injection": {
            "id": injection["id"],
            "chars": injection["chars"],
            "at": injection["at"],
        },
    }


def submit_extract_step(
    task_id: str,
    items: Any,
    raw_response: str = "",
    force: bool = False,
    root: str | Path | None = None,
    claim_token: str = "",
) -> dict[str, Any]:
    """提交当前块提炼结果：自动抓 contexts + 三道噪音门禁 + 增量入 staging。"""
    base = get_project_root(root)
    payload = tolerant_json_loads(items) if isinstance(items, str) else items
    rows = candidates_from_payload(payload)
    with _TASK_LOCK:
        task = _read_task(task_id, base)
        if task.get("kind") != "extract":
            raise ValueError(f"不是术语提炼任务：{task_id}")
        if task.get("status") == "completed":
            return {
                "ok": True,
                "task_id": task_id,
                "status": "completed",
                "progress": _extract_progress(task),
                "message": "任务已完成，无需继续提交。",
            }
        chunks = task.get("chunks") or []
        token_text = clean_text(claim_token)
        if not token_text:
            raise ValueError(
                "缺少 claim_token：请先调用 next_extract_step 领取切块，再回传它返回的凭证"
            )
        index = next(
            (
                position
                for position, candidate in enumerate(chunks)
                if candidate.get("claim_token") == token_text
                and candidate.get("status") != "submitted"
            ),
            None,
        )
        if index is None:
            raise ValueError("领取凭证无效：切块已提交或已被重新领取，请重新调用 next_extract_step")
        chunk = chunks[index]
        normalized = normalize_extracted_items(
            rows,
            chunk_text=chunk.get("text", ""),
            source_doc=chunk.get("source_doc", ""),
            task_id=task_id,
        )
        # 原文里找不到独立写法的条目先摘出来，作为拒收项报告，
        # 不让幽灵词条（如从 ジェリー 里截出的 リー）进草稿层。
        off_source = [item for item in normalized if item.get("_not_in_source")]
        if off_source:
            normalized = [item for item in normalized if not item.get("_not_in_source")]
        extra_characters: set[str] = set()
        for item in normalized:
            if item.get("category") == "角色":
                extra_characters.add(clean_text(item.get("src")))
                extra_characters.update(
                    clean_text(name) for name in item.get("related") or [] if clean_text(name)
                )
        staging_result = store.append_candidates(
            normalized,
            doc_name=chunk.get("source_doc", ""),
            root=base,
            apply_noise=not force,
            task_id=task_id,
            extra_characters=sorted(extra_characters),
        )
        if off_source:
            staging_result["rejected"] = list(staging_result.get("rejected") or []) + [
                {
                    "src": item.get("src"),
                    "category": item.get("category"),
                    "reason": "原文中未找到该写法（不是独立出现）",
                }
                for item in off_source
            ]
            staging_result["filtered"] = int(staging_result.get("filtered", 0)) + len(off_source)
    chunk["status"] = "submitted"
    chunk["submitted_at"] = now_iso()
    _clear_claim(chunk)
    chunk["accepted"] = int(staging_result.get("added", 0))
    chunk["merged"] = int(staging_result.get("merged", 0))
    chunk["rejected"] = int(staging_result.get("filtered", 0))
    chunk["response_chars"] = len(str(raw_response or ""))
    task["candidate_total"] = int(task.get("candidate_total") or 0) + chunk["accepted"]
    next_index = next(
        (
            position
            for position in range(index + 1, len(chunks))
            if chunks[position].get("status") != "submitted"
        ),
        None,
    )
    if next_index is None:
        remaining = next(
            (
                position
                for position in range(0, index)
                if chunks[position].get("status") != "submitted"
            ),
            None,
        )
        next_index = remaining
    if next_index is None:
        task["step_index"] = len(chunks)
        task["status"] = "completed"
        task["completed_at"] = now_iso()
        copy_result = _copy_extracted_sources_to_translate(task, base)
    else:
        task["step_index"] = next_index
        copy_result = None
    revision = _write_task(task, base)
    return {
        "ok": True,
        "task_id": task_id,
        "status": task.get("status"),
        "chunk_id": chunk.get("chunk_id"),
        "accepted": chunk["accepted"],
        "merged": chunk["merged"],
        "rejected": chunk["rejected"],
        "contexts_saved": sum(len(item.get("contexts") or []) for item in normalized),
        "rejected_items": staging_result.get("rejected") or [],
        "progress": _extract_progress(task),
        "translate_copy": copy_result,
        "next": (
            {"status": "completed"}
            if task.get("status") == "completed"
            else {"step_index": task.get("step_index")}
        ),
        "staging_total": staging_result.get("total", 0),
        "revision": revision,
    }


# ---------------------------------------------------------------- 翻译任务


def _profile_defaults() -> dict[str, Any]:
    return profile.empty_profile()


def _merge_profile(
    profile_doc: dict[str, Any],
    incoming: dict[str, Any],
) -> dict[str, Any]:
    return profile.merge_profiles(profile_doc, incoming)


def _format_known_profile(profile_doc: dict[str, Any] | None) -> str:
    return profile.format_known_profile(profile_doc)


def _normalize_translation_payload(payload: Any) -> list[dict[str, Any]]:
    data = tolerant_json_loads(payload) if isinstance(payload, str) else payload
    if isinstance(data, dict):
        for key in ("units", "translations", "items", "results", "data"):
            value = data.get(key)
            if isinstance(value, list):
                data = value
                break
        else:
            if "unit_id" in data:
                data = [data]
    rows: list[dict[str, Any]] = []
    if isinstance(data, dict):
        for unit_id, translation in data.items():
            rows.append({"unit_id": unit_id, "translation": translation})
        return rows
    for row in data if isinstance(data, list) else []:
        if not isinstance(row, dict):
            continue
        unit_id = clean_text(row.get("unit_id") or row.get("id"))
        translation = row.get("translation")
        if translation is None:
            translation = row.get("tgt") or row.get("target")
        if not unit_id:
            continue
        rows.append({"unit_id": unit_id, "translation": str(translation or "").strip()})
    return rows


def _match_snapshot(
    units: list[dict[str, Any]],
    groups: list[dict[str, Any]],
    matcher: Matcher,
) -> dict[str, Any]:
    by_id = {str(unit.get("unit_id")): unit for unit in units}
    summary: dict[str, dict[str, Any]] = {}
    ambiguous: list[dict[str, Any]] = []
    group_rows: list[dict[str, Any]] = []
    for group in groups:
        unit_rows: list[dict[str, Any]] = []
        for unit_id in group.get("unit_ids") or []:
            unit = by_id.get(str(unit_id)) or {}
            matches = matcher.match(unit.get("source", ""))
            rows: list[dict[str, Any]] = []
            for match in matches:
                key = str(match.get("key") or term_key(match))
                if not key:
                    continue
                bucket = summary.get(key)
                if bucket is None:
                    bucket = {
                        "key": key,
                        "src": match.get("src"),
                        "target": match.get("target"),
                        "kind": match.get("kind"),
                        "category": match.get("category") or match.get("domain"),
                        "canonical": match.get("canonical", ""),
                        "ambiguous": bool(match.get("ambiguous")),
                        "ambiguous_reason": match.get("ambiguous_reason", ""),
                        "translation_note": match.get("translation_note", ""),
                        "count": 0,
                        "methods": [],
                    }
                    summary[key] = bucket
                bucket["count"] += 1
                method = str(match.get("method_label") or match.get("method") or "")
                if method and method not in bucket["methods"]:
                    bucket["methods"].append(method)
                rows.append(
                    {
                        "key": key,
                        "src": match.get("src"),
                        "surface": match.get("surface"),
                        "target": match.get("target"),
                        "kind": match.get("kind"),
                        "category": match.get("category") or match.get("domain"),
                        "start": match.get("start"),
                        "end": match.get("end"),
                        "method": match.get("method"),
                        "method_label": method,
                        "ambiguous": bool(match.get("ambiguous")),
                    }
                )
                if match.get("ambiguous"):
                    marker = (str(match.get("src")), str(match.get("target")))
                    if not any(
                        (row.get("src"), row.get("target")) == marker for row in ambiguous
                    ):
                        ambiguous.append(
                            {
                                "src": match.get("src"),
                                "target": match.get("target"),
                                "reason": match.get("ambiguous_reason", ""),
                            }
                        )
            unit_rows.append(
                {
                    "unit_id": unit_id,
                    "source": unit.get("source", ""),
                    "matches": rows,
                }
            )
        group_rows.append(
            {
                "group_id": group.get("group_id"),
                "index": group.get("index"),
                "units": unit_rows,
            }
        )
    terms = sorted(
        summary.values(),
        key=lambda row: (-int(row.get("count", 0)), str(row.get("src", ""))),
    )
    counts = {"角色": 0, "关联角色": 0, "机制": 0, "专名": 0}
    for row in terms:
        if row.get("kind") == "character":
            count = int(row["count"])
            counts["角色"] += count
            # 关联角色是叠加统计：只有自身 related 非空的角色才计入。
            if row.get("related"):
                counts["关联角色"] += count
        elif row.get("category") == "专名":
            counts["专名"] += int(row["count"])
        else:
            counts["机制"] += int(row["count"])
    return {
        "terms": terms,
        "unique_count": len(terms),
        "total_occurrences": sum(int(row["count"]) for row in terms),
        "category_counts": counts,
        "ambiguous": ambiguous,
        "groups": group_rows,
    }


def _next_action_hint(task: dict[str, Any], analysis_chunks: list[dict[str, Any]]) -> str:
    """给调用方的一句话指引：这份文件能不能直接翻译。

    档案是翻译的前置输入（基调、角色口吻、人物关系都会拼进翻译提示词），
    没提炼就开始翻，译文会缺少统一口径，事后补档案也追不回来。
    """
    if not task.get("document_profile_enabled"):
        return "本文档不需要提炼档案，可直接翻译：调用 next_translate_step 领取译文分组。"
    if task.get("profile_cache_hit"):
        return "已命中该文件的历史档案缓存，跳过提炼：调用 next_translate_step 领取译文分组。"
    chunks = task.get("analysis_chunks") or analysis_chunks or []
    total = len(chunks)
    if any(not chunk.get("profile_done") for chunk in chunks):
        return (
            f"本文档尚未提炼档案，请先提炼：调用 next_translate_step 会返回 document_profile 提示词，"
            f"逐块分析并提交 profile（共 {total} 块）；全部分块完成前不接受译文提交。"
        )
    return "档案已提炼完毕，可直接翻译：调用 next_translate_step 领取译文分组。"


def _translate_progress(task: dict[str, Any]) -> dict[str, Any]:
    groups = task.get("groups") or []
    analysis = task.get("analysis_chunks") or groups
    profile_enabled = bool(task.get("document_profile_enabled"))
    total = (len(analysis) if profile_enabled else 0) + len(groups)
    done = 0
    if profile_enabled:
        done += sum(1 for chunk in analysis if chunk.get("profile_done"))
    done += sum(1 for group in groups if group.get("translate_done"))
    units = task.get("units") or []
    status = task.get("status")
    remaining = max(total - done, 0)
    if status == "profiling":
        # 档案阶段是串行的：只要有一个分析块被领取，整条任务就不再对外发放。
        claimed = 1 if _task_claim_active(task, "profiling") else 0
    elif status == "translating":
        claimed = sum(
            1 for group in groups if not group.get("translate_done") and _claim_is_active(group)
        )
    else:
        claimed = 0
    claimed = min(claimed, remaining)
    return {
        "total_steps": total,
        "done_steps": done,
        "remaining_steps": remaining,
        "claimed_steps": claimed,
        "percent": _progress_percent(done, total),
        "phase": status,
        "unit_count": len(units),
        "translated_count": sum(1 for unit in units if clean_text(unit.get("translation"))),
        "confirmed_count": sum(1 for unit in units if unit.get("status") == "confirmed"),
        "pending_count": sum(1 for unit in units if unit.get("status") == "pending"),
        "warning_count": sum(1 for unit in units if unit.get("status") == "warning"),
        "group_count": len(groups),
        "profile_index": task.get("profile_index", 0),
        "translate_index": task.get("translate_index", 0),
    }


def _unit_rows(task: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for unit in task.get("units") or []:
        rows.append(
            {
                "unit_id": unit.get("unit_id"),
                "source": unit.get("source", ""),
                "translation": unit.get("translation", ""),
                "status": unit.get("status", "pending"),
                "qa": unit.get("qa") or {},
                "source_doc": unit.get("source_doc", ""),
            }
        )
    return rows


def _groups_meta(task: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "group_id": group.get("group_id"),
            "index": group.get("index"),
            "unit_ids": group.get("unit_ids") or [],
            "unit_count": group.get("unit_count"),
            "char_count": group.get("char_count"),
            "status": group.get("status", "pending"),
            "profile_done": bool(group.get("profile_done")),
            "translate_done": bool(group.get("translate_done")),
            "claimed": _claim_is_active(group),
            "claim_expires_at": group.get("claim_expires_at") or "",
        }
        for group in task.get("groups") or []
    ]


def _chunks_meta(task: dict[str, Any]) -> list[dict[str, Any]]:
    """分析块元信息（不含正文，避免任务视图膨胀）。"""
    return [
        {
            "chunk_id": chunk.get("chunk_id"),
            "index": chunk.get("index"),
            "unit_count": chunk.get("unit_count"),
            "char_count": chunk.get("char_count"),
            "status": chunk.get("status", "pending"),
            "profile_done": bool(chunk.get("profile_done")),
        }
        for chunk in task.get("analysis_chunks") or []
    ]


def init_translate_task(
    source_files: str | Iterable[str] | None = None,
    root: str | Path | None = None,
    target_units: int = GROUP_TARGET_UNITS,
    target_chars: int = GROUP_TARGET_CHARS,
    max_chars: int = GROUP_MAX_CHARS,
    task_name: str = "",
    output_report: bool = True,
) -> dict[str, Any]:
    """按文件批量建任务：**一个文件一个任务**，任务之间完全隔离。

    每个文件独立切分、独立分析、独立翻译，档案不跨文件合并。
    传入多个文件时返回 ``tasks`` 列表；只传一个文件时额外平铺首个任务的字段，
    保持单文件调用的旧形状。
    """
    base = get_project_root(root)
    ensure_project_layout(base)
    folder = input_translate_dir(base)
    files = _resolve_files(
        source_files,
        folder,
        base,
        default_folder=folder,
    )
    if not files:
        raise ValueError("未指定任何原文文件")
    created = [
        _init_single_translate_task(
            path,
            folder=folder,
            base=base,
            target_units=target_units,
            target_chars=target_chars,
            max_chars=max_chars,
            task_name=task_name if len(files) == 1 else "",
            output_report=output_report,
        )
        for path in files
    ]
    first = created[0]
    payload = {
        "ok": True,
        "task_count": len(created),
        "tasks": created,
        "task_ids": [item["task_id"] for item in created],
        "revision": first["revision"],
    }
    if len(created) == 1:
        payload.update({k: v for k, v in first.items() if k != "revision"})
    return payload


def _init_single_translate_task(
    path: Path,
    *,
    folder: Path,
    base: Path,
    target_units: int,
    target_chars: int,
    max_chars: int,
    task_name: str,
    output_report: bool,
) -> dict[str, Any]:
    """为单个文件建一个独立任务：切分保护 + 分块 + 已批准术语命中报告。"""
    relative = _rel_name(path, folder)
    units: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for unit in parse_document(path):
        unit_id = str(unit.get("unit_id") or "")
        if not unit_id or unit_id in seen_ids:
            continue
        seen_ids.add(unit_id)
        unit["source_doc"] = relative
        unit["translation"] = ""
        unit["status"] = "pending"
        unit["qa"] = {}
        units.append(unit)
    if not units:
        raise ValueError(f"原文中没有可翻译的文本：{relative}")
    sha = source_sha256(path)
    flow = plan_document_flow(
        units,
        target_units=target_units,
        target_chars=target_chars,
        max_chars=max_chars,
    )
    groups = []
    for group in flow["groups"]:
        item = dict(group)
        item["profile_done"] = not flow["document_profile_enabled"]
        item["translate_done"] = False
        item["status"] = "pending"
        item["qa_rejected"] = False
        _clear_claim(item)
        groups.append(item)
    # 分析块与翻译组解耦：分析按字数粗切（约 4 万字/块），翻译组按字数均衡切分。
    analysis_chunks = build_analysis_chunks(units, ANALYSIS_CHUNK_CHARS)
    for item in analysis_chunks:
        item["profile_done"] = not flow["document_profile_enabled"]
    matcher = Matcher.load(base)
    snapshot = _match_snapshot(units, groups, matcher)
    # 文档名用**源文件相对路径**（去掉扩展名）：同目录/跨目录同名文件都不会互相覆盖。
    document_name = clean_text(task_name) or Path(relative).with_suffix("").as_posix()

    # 命中档案缓存则直接跳过分析阶段：改名不改内容的文件不必重跑。
    cached = load_profile_cache(sha, base) if sha else None
    cached_profile = (cached or {}).get("profile")
    # 契约版本不符的旧缓存直接失效：结构变了，旧档案不可用。
    cache_hit = bool(
        isinstance(cached_profile, dict)
        and cached.get("completed")
        and int(cached.get("profile_version") or 0) == profile.PROFILE_VERSION
        and flow["document_profile_enabled"]
    )
    if cache_hit:
        for group in groups:
            group["profile_done"] = True
        for item in analysis_chunks:
            item["profile_done"] = True

    task = {
        "task_id": _new_task_id("tr", base),
        "kind": "translate",
        "status": "translating" if cache_hit or not flow["document_profile_enabled"] else "profiling",
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "task_name": clean_text(task_name) or document_name or "",
        "source_files": [relative],
        "document_name": document_name or "",
        "document_profile_enabled": bool(flow["document_profile_enabled"]),
        "document_profile": dict(cached_profile) if cache_hit else _profile_defaults(),
        "source_sha256": sha,
        "profile_cache_hit": cache_hit,
        "groups": groups,
        "analysis_chunks": analysis_chunks,
        "units": units,
        "profile_index": (
            len(analysis_chunks)
            if cache_hit
            else (0 if flow["document_profile_enabled"] else -1)
        ),
        "translate_index": 0,
        "snapshot": snapshot,
        "report_files": {},
        "match_summary": {},
        "translation_doc": "",
    }
    if not task["document_name"]:
        task["document_name"] = task["task_id"]
    if not task["task_name"]:
        task["task_name"] = task["document_name"]
    report: dict[str, Any] | None = None
    if output_report:
        report = _build_translate_report(
            task, [str(unit.get("source") or "") for unit in units], base
        )
        task["report_files"] = _write_report_files(task, "translate", report, base)
        task["match_summary"] = report["match_summary"]
    task["translation_doc"] = _ensure_translation_skeleton(task, base)
    if cache_hit:
        # 命中也要登记：这个任务同样「占用」了这份缓存。
        register_task(sha, str(task["task_id"]), base)
    revision = _write_task(task, base)
    return {
        "ok": True,
        "task_id": task["task_id"],
        "kind": "translate",
        "status": task["status"],
        "task_name": task["task_name"],
        "source_files": task["source_files"],
        "document_name": task["document_name"],
        "report_files": task["report_files"],
        "match_summary": task["match_summary"],
        "approved_unique": int(task["match_summary"].get("approved_unique", 0)),
        "approved_hits": int(task["match_summary"].get("approved_hits", 0)),
        "translation_doc": task["translation_doc"],
        "group_count": len(groups),
        "unit_count": len(units),
        "document_profile_enabled": task["document_profile_enabled"],
        "profile_cache_hit": bool(task.get("profile_cache_hit")),
        # 明确告知「下一步是提炼还是直接翻译」：状态字段本身不够，
        # 调用方常常直接开始翻第一组，到提交时才被拒。
        "profile_required": bool(task["document_profile_enabled"])
        and not bool(task.get("profile_cache_hit")),
        "profile_chunks": len(analysis_chunks),
        "profile_done": sum(1 for chunk in analysis_chunks if chunk.get("profile_done")),
        "next_action": _next_action_hint(task, analysis_chunks),
        "progress": _translate_progress(task),
        "snapshot": _snapshot_view(snapshot),
        "revision": revision,
    }


def _snapshot_view(snapshot: dict[str, Any]) -> dict[str, Any]:
    groups = snapshot.get("groups") or []
    return {
        "terms": snapshot.get("terms") or [],
        "unique_count": snapshot.get("unique_count", 0),
        "total_occurrences": snapshot.get("total_occurrences", 0),
        "category_counts": snapshot.get("category_counts") or {},
        "ambiguous": snapshot.get("ambiguous") or [],
        "groups": [
            {
                "group_id": group.get("group_id"),
                "index": group.get("index"),
                "hit_units": sum(
                    1
                    for unit in group.get("units") or []
                    if unit.get("matches")
                ),
                "unit_count": len(group.get("units") or []),
            }
            for group in groups
        ],
    }


def get_translate_task(task_id: str, root: str | Path | None = None) -> dict[str, Any]:
    task = _read_task(task_id, root)
    if task.get("kind") != "translate":
        raise ValueError(f"不是翻译任务：{task_id}")
    return {
        "ok": True,
        "task_id": task["task_id"],
        "kind": "translate",
        "status": task.get("status"),
        "created_at": task.get("created_at"),
        "updated_at": task.get("updated_at"),
        "source_files": task.get("source_files") or [],
        "document_name": task.get("document_name"),
        "report_files": _json_report_files(task),
        "approved_unique": int(
            (task.get("match_summary") or {}).get("approved_unique", 0)
        ),
        "approved_hits": int((task.get("match_summary") or {}).get("approved_hits", 0)),
        "document_profile_enabled": bool(task.get("document_profile_enabled")),
        "document_profile": task.get("document_profile") or _profile_defaults(),
        "groups": _groups_meta(task),
        "analysis_chunks": _chunks_meta(task),
        "units": _unit_rows(task),
        "progress": _translate_progress(task),
        "snapshot": task.get("snapshot") or {},
    }


def list_translate_tasks(root: str | Path | None = None) -> dict[str, Any]:
    base = get_project_root(root)
    tasks = _cached_task_rows(
        base, tasks_dir(base), "tr-", _translate_task_row
    )
    # updated_at 相同的任务（同一批提交）用 task_id 兜底，保证列表顺序稳定，
    # 游标分页不会因为同秒任务而错位。
    tasks.sort(
        key=lambda row: (str(row.get("updated_at") or ""), str(row.get("task_id") or "")),
        reverse=True,
    )
    return {"tasks": tasks, "count": len(tasks)}


def _task_claim_active(
    task: dict[str, Any], phase: str, at: datetime | None = None
) -> bool:
    """任务级领取（profiling）是否仍被占用。"""
    claim = task.get("claim") or {}
    if claim.get("phase") != phase:
        return False
    return _claim_is_active({"claim_expires_at": claim.get("expires_at")}, at)


def _claim_task_phase(
    task: dict[str, Any], phase: str, ttl: int, token: str = ""
) -> str:
    """占用整个档案阶段；``token`` 为空时新发一个凭证。"""
    now = datetime.now(timezone.utc)
    token = clean_text(token) or secrets.token_hex(8)
    task["claim"] = {
        "phase": phase,
        "token": token,
        "claimed_at": now.isoformat(timespec="seconds"),
        "expires_at": (now + timedelta(seconds=ttl)).isoformat(timespec="seconds"),
    }
    return token


def _claim_group(group: dict[str, Any], ttl: int, token: str = "") -> str:
    """占用一个翻译分组；``token`` 为空时新发一个凭证。"""
    now = datetime.now(timezone.utc)
    token = clean_text(token) or secrets.token_hex(8)
    group["claim_token"] = token
    group["claimed_at"] = now.isoformat(timespec="seconds")
    group["claim_expires_at"] = (now + timedelta(seconds=ttl)).isoformat(
        timespec="seconds"
    )
    return token


def _translate_waiting(
    task_id: str, status: str, progress: dict[str, Any]
) -> dict[str, Any]:
    phase = "profile" if status == "profiling" else "translate"
    return {
        "ok": True,
        "task_id": task_id,
        "status": "waiting",
        "phase": phase,
        "retry_after": 5,
        "progress": progress,
        "message": "当前阶段已被领取，请稍后重试。",
    }


def _claim_translate_step(
    task_id: str, base: Path, ttl: int, claim_token: str = ""
) -> dict[str, Any]:
    """按任务当前阶段领取：档案阶段单持有，翻译阶段按组分配。

    归属只认 ``claim_token``——续领同一档案阶段或同一组时回传它，
    不传视为新领取者。返回 ``{"task": 最新任务, "payload": 结果或 None}``。
    """
    with _TASK_LOCK:
        task = _read_task(task_id, base)
        if task.get("kind") != "translate":
            raise ValueError(f"不是翻译任务：{task_id}")
        status = task.get("status")
        progress = _translate_progress(task)
        if status == "completed":
            return {
                "task": task,
                "payload": {
                    "ok": True,
                    "task_id": task_id,
                    "status": "completed",
                    "progress": progress,
                    "message": "任务已完成。",
                },
            }
        now = datetime.now(timezone.utc)
        token_text = clean_text(claim_token)
        if status == "profiling":
            claim = task.get("claim") or {}
            if _task_claim_active(task, status, now):
                # 档案阶段由同一凭证持有整段；没有凭证或凭证不符一律等待。
                if not token_text or token_text != clean_text(claim.get("token")):
                    return {
                        "task": task,
                        "payload": _translate_waiting(task_id, status, progress),
                    }
                claim["expires_at"] = (
                    now + timedelta(seconds=ttl)
                ).isoformat(timespec="seconds")
                task["claim"] = claim
                _write_task(task, base)
                return {"task": task, "payload": None}
            _claim_task_phase(task, status, ttl)
            _write_task(task, base)
            return {"task": task, "payload": None}
        if status == "translating":
            groups = task.get("groups") or []
            selected: int | None = None
            if token_text:
                for position, group in enumerate(groups):
                    if (
                        group.get("claim_token") == token_text
                        and not group.get("translate_done")
                    ):
                        selected = position
                        break
                if selected is None:
                    raise ValueError("领取凭证无效：分组已提交或已被重新领取")
            else:
                start = int(task.get("translate_index") or 0)
                start = min(max(start, 0), len(groups))
                order = list(range(start, len(groups))) + list(range(0, start))
                for position in order:
                    group = groups[position]
                    if group.get("translate_done"):
                        continue
                    if _claim_is_active(group, now):
                        continue
                    selected = position
                    break
                if selected is None:
                    return {
                        "task": task,
                        "payload": _translate_waiting(task_id, status, progress),
                    }
            _claim_group(groups[selected], ttl, token_text)
            task["translate_index"] = selected
            _write_task(task, base)
            return {"task": task, "payload": None}
    return {"task": task, "payload": None}


def _quick_term_rows(matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把命中结果压成去重的术语行：同一 src/target/kind 只留一条。"""
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for match in matches:
        key = (
            str(match.get("kind", "")),
            str(match.get("src", "")),
            str(match.get("target", "")),
        )
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "src": match.get("src"),
                "target": match.get("target"),
                "kind": match.get("kind"),
                "category": match.get("category") or match.get("domain"),
                "ambiguous": bool(match.get("ambiguous")),
                "ambiguous_reason": match.get("ambiguous_reason", ""),
                "translation_note": match.get("translation_note", ""),
            }
        )
    return rows


def quick_translate(
    text: str,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """快速翻译模式：整段文本原样入提示词，不切句、不建任务、不落盘。

    与 ``next_translate_step`` 共用术语与文风两件拼装件，但**不参与单元切分**：
    原文整段交给模型，译文也整段回来。返回里带回完整原文，便于调用方直接对接。
    """
    base = get_project_root(root)
    raw = str(text or "")
    if not raw.strip():
        raise ValueError("待翻译文本为空")
    matcher = Matcher.load(base)
    matches = matcher.match(raw)
    terms_text = format_constraints(matches)
    prompt = render_prompt(
        "translation_quick",
        {
            "style_guide": get_style_guide(base),
            "terms": terms_text,
            "text": raw,
        },
        base,
    )
    return {
        "ok": True,
        "prompt_key": "translation_quick",
        "rules_path": "rules/translation_quick.md",
        "output_contract": get_prompt_meta("translation_quick")["output_contract"],
        "char_count": len(raw),
        "terms": _quick_term_rows(matches),
        "terms_text": terms_text,
        "text": raw,
        "prompt": prompt,
    }


def next_translate_step(
    task_id: str,
    root: str | Path | None = None,
    claim_token: str = "",
) -> dict[str, Any]:
    """按任务当前阶段领取下一块工作。

    - ``profiling``：整段档案由同一 ``claim_token`` 持有；被占时返回 ``waiting``，
      持有人在每次调用时回传该 token 续领并续期；
    - ``translating``：按组领取，组被有效领取时跳过；回传组 token 可续领同一组；
    - 服务端自动调度，不需要任何调用方身份参数。
    """
    base = get_project_root(root)
    ttl = _CLAIM_DEFAULT_TTL
    task: dict[str, Any] = {}
    for _ in range(3):
        outcome = _claim_translate_step(task_id, base, ttl, claim_token)
        task = outcome["task"]
        if outcome["payload"] is not None:
            return outcome["payload"]
        status = task.get("status")
        if status in {"profiling", "translating"}:
            break
        if status == "completed":
            return {
                "ok": True,
                "task_id": task_id,
                "status": "completed",
                "progress": _translate_progress(task),
                "message": "任务已完成。",
            }
        raise ValueError(f"未知任务状态：{status}")
    else:
        raise ValueError("任务状态在领取过程中反复变化，请稍后重试")
    status = task.get("status")
    progress = _translate_progress(task)
    matcher = Matcher.load(base)
    if status == "profiling":
        chunks = task.get("analysis_chunks") or task.get("groups") or []
        index = int(task.get("profile_index") or 0)
        if index < 0 or index >= len(chunks):
            raise ValueError("profile 分析块索引越界")
        group = chunks[index]
        known_profile = _format_known_profile(task.get("document_profile"))
        prompt = render_prompt(
            "document_profile",
            {"chunk_text": group.get("text", ""), "known_profile": known_profile},
            base,
        )
        injection = record_injection(
            "translate",
            "document_profile",
            "next_translate_step",
            prompt,
            base,
            meta={"task_id": task_id, "group_id": group.get("group_id")},
        )
        return {
            "ok": True,
            "task_id": task_id,
            "status": status,
            "phase": "profile",
            "group": {
                "group_id": group.get("group_id"),
                "index": group.get("index"),
                "unit_count": group.get("unit_count"),
                "char_count": group.get("char_count"),
                "text": group.get("text", ""),
            },
            "profile_index": index,
            "document_profile": task.get("document_profile") or _profile_defaults(),
            "claim_token": (task.get("claim") or {}).get("token", ""),
            "claim_expires_at": (task.get("claim") or {}).get("expires_at", ""),
            "progress": progress,
            "prompt_key": "document_profile",
            "rules_path": "rules/document_profile.md",
            "output_contract": get_prompt_meta("document_profile")["output_contract"],
            "prompt": prompt,
            "injection": {
                "id": injection["id"],
                "chars": injection["chars"],
                "at": injection["at"],
            },
        }
    if status == "translating":
        groups = task.get("groups") or []
        index = int(task.get("translate_index") or 0)
        if index < 0 or index >= len(groups):
            raise ValueError("翻译分组索引越界")
        group = groups[index]
        by_id = {str(unit.get("unit_id")): unit for unit in task.get("units") or []}
        group_units = [
            by_id[str(unit_id)]
            for unit_id in group.get("unit_ids") or []
            if str(unit_id) in by_id
        ]
        matches = matcher.match(group.get("text", ""))
        terms_text = format_constraints(matches)
        # 只在构造提示词时去重：同一原文只出现一次，以 unit_id + source 的 JSON 给出，
        # 模型原样回填 unit_id，再按原文铺回同名单元。
        units_json, _valid_ids = build_units_json(group_units)
        style_guide = get_style_guide(base)
        # 档案按本组原文裁剪：只给本组出现的角色，去掉全篇时间线（避免剧透）。
        # 档案里的 characters[].name 用日文原文写法，因此这里取 src 而不是 canonical：
        # canonical 是中文译名，与档案里的名字对不上，会导致角色被错误裁掉。
        matched_names = {
            str(match.get("src") or "")
            for match in matches
            if match.get("kind") == "character"
        }
        profile_text = json.dumps(
            profile.profile_for_group(
                task.get("document_profile") or {},
                group.get("text", ""),
                matched_names,
            ),
            ensure_ascii=False,
            indent=2,
        )
        prompt = render_prompt(
            "translation",
            {
                "style_guide": style_guide,
                "document_profile": profile_text,
                "terms": terms_text,
                "units": units_json,
            },
            base,
        )
        injection = record_injection(
            "translate",
            "translation",
            "next_translate_step",
            prompt,
            base,
            meta={
                "task_id": task_id,
                "group_id": group.get("group_id"),
                "unit_count": len(group_units),
            },
        )
        return {
            "ok": True,
            "task_id": task_id,
            "status": status,
            "phase": "translate",
            "group": {
                "group_id": group.get("group_id"),
                "index": group.get("index"),
                "unit_count": group.get("unit_count"),
            },
            "translate_index": index,
            "claim_token": group.get("claim_token", ""),
            "claim_expires_at": group.get("claim_expires_at", ""),
            "units": [
                {
                    "unit_id": unit.get("unit_id"),
                    "source": unit.get("source", ""),
                    "matches": [
                        {
                            "src": match.get("src"),
                            "target": match.get("target"),
                            "kind": match.get("kind"),
                            "category": match.get("category") or match.get("domain"),
                            "start": match.get("start"),
                            "end": match.get("end"),
                            "method_label": match.get("method_label"),
                            "ambiguous": bool(match.get("ambiguous")),
                            }
                        for match in matcher.match(unit.get("source", ""))
                    ],
                }
                for unit in group_units
            ],
            "terms": terms_text,
            "document_profile": task.get("document_profile") or _profile_defaults(),
            "style_guide": style_guide,
            "progress": progress,
            "prompt_key": "translation",
            "rules_path": "rules/translation.md",
            "output_contract": get_prompt_meta("translation")["output_contract"],
            "prompt": prompt,
            "injection": {
                "id": injection["id"],
                "chars": injection["chars"],
                "at": injection["at"],
            },
        }
    raise ValueError(f"未知任务状态：{status}")


def submit_profile_step(
    task_id: str,
    profile: Any,
    raw_response: str = "",
    root: str | Path | None = None,
    claim_token: str = "",
) -> dict[str, Any]:
    """增量合并单个剧情组的 document_profile，并推进到下一组/翻译阶段。"""
    base = get_project_root(root)
    payload = tolerant_json_loads(profile) if isinstance(profile, str) else profile
    if isinstance(payload, dict) and isinstance(payload.get("document_profile"), dict):
        payload = payload["document_profile"]
    if not isinstance(payload, dict):
        raise ValueError("profile 必须是 JSON 对象")
    with _TASK_LOCK:
        task = _read_task(task_id, base)
        if task.get("kind") != "translate":
            raise ValueError(f"不是翻译任务：{task_id}")
        if task.get("status") != "profiling":
            raise ValueError(f"当前状态 {task.get('status')} 不接受 profile 提交")
        claim = task.get("claim") or {}
        if not clean_text(claim_token) or clean_text(claim_token) != clean_text(
            claim.get("token")
        ):
            raise ValueError(
                "领取凭证无效：请先调用 next_translate_step 领取档案块，再回传它返回的 claim_token"
            )
        chunks = task.get("analysis_chunks") or task.get("groups") or []
        index = int(task.get("profile_index") or 0)
        if index < 0 or index >= len(chunks):
            raise ValueError("profile 分析块索引越界")
        incoming = {
            "story_theme": payload.get("story_theme", ""),
            "narrative_focus": payload.get("narrative_focus", ""),
            "characters": payload.get("characters") or [],
            "relations": payload.get("relations") or [],
        }
        # 落盘前把角色名对齐到原文写法：模型偶尔会把 name / relations 的方括号
        # 实体写成中文译名，而这两个字段后续要跟术语表和本组原文匹配，
        # 写成译名会导致角色被裁掉。只在本篇原文里确实出现该原文名时才替换。
        incoming = profile_align.align_profile_names(
            incoming,
            profile_align.collect_source_text(task.get("units") or []),
            profile_align.build_reverse_index(store.load_release(base)),
        )
        task["document_profile"] = _merge_profile(
            task.get("document_profile") or _profile_defaults(), incoming
        )
        group = chunks[index]
        group["profile_done"] = True
        group["status"] = "profile_submitted"
        group["profile_raw_chars"] = len(str(raw_response or ""))
        _clear_claim(group)
        # 档案阶段串行：任务级占用保留到阶段结束或 TTL 到期，
        # 不随单块提交释放，避免同一篇档案被多个代理交替接管。
        next_index = next(
            (
                position
                for position in range(index + 1, len(chunks))
                if not chunks[position].get("profile_done")
            ),
            None,
        )
        if next_index is None:
            next_index = next(
                (
                    position
                    for position in range(0, index)
                    if not chunks[position].get("profile_done")
                ),
                None,
            )
        if next_index is None:
            task["status"] = "translating"
            task["profile_index"] = len(chunks)
            task["translate_index"] = 0
            # 档案阶段结束：释放任务级占用，翻译阶段改用分组领取。
            task["claim"] = {}
        else:
            task["profile_index"] = next_index
        # 每完成一块就落一次缓存，中断后重跑能接着已有档案。
        total_chunks = len(chunks)
        done_chunks = sum(1 for row in chunks if row.get("profile_done"))
        save_profile_cache(
            str(task.get("source_sha256") or ""),
            source_path=str((task.get("source_files") or [""])[0]),
            profile=task.get("document_profile") or {},
            chunks_done=done_chunks,
            chunks_total=total_chunks,
            task_id=str(task.get("task_id") or ""),
            root=base,
        )
        # 档案同步落进译文产物：任务删掉也能查，翻译开始前的档案面板也有内容。
        store.update_translation_profile(
            task.get("document_name") or task_id,
            task.get("document_profile") or {},
            base,
        )
        revision = _write_task(task, base)
        return {
            "ok": True,
            "task_id": task_id,
            "status": task.get("status"),
            "group_id": group.get("group_id"),
            "profile_index": task.get("profile_index"),
            "document_profile": task.get("document_profile") or _profile_defaults(),
            "characters": len((task["document_profile"] or {}).get("characters") or []),
            "relations": len((task["document_profile"] or {}).get("relations") or []),
            "progress": _translate_progress(task),
            "revision": revision,
        }


def _save_task_translation(task: dict[str, Any], base: Path) -> dict[str, Any]:
    units = [
        {
            **unit,
            "status": unit.get("status") or "pending",
        }
        for unit in task.get("units") or []
    ]
    return store.save_translation(
        task.get("document_name") or task["task_id"],
        units,
        source_file=", ".join(task.get("source_files") or []),
        mode="append",
        task_id=task["task_id"],
        document_profile=task.get("document_profile") or {},
        groups=_groups_meta(task),
        root=base,
    )


def _group_for_units(task: dict[str, Any], unit_ids: set[str]) -> int | None:
    """按提交的 unit_id 反查所属组，支持多代理并发时各自提交自己的组。"""
    best_index: int | None = None
    best_hit = 0
    for position, group in enumerate(task.get("groups") or []):
        if group.get("translate_done"):
            continue
        hit = len(set(str(item) for item in group.get("unit_ids") or []) & unit_ids)
        if hit > best_hit:
            best_hit = hit
            best_index = position
    return best_index


def submit_translate_step(
    task_id: str,
    units: Any,
    force: bool = False,
    raw_response: str = "",
    root: str | Path | None = None,
    claim_token: str = "",
    confirm: bool = False,
) -> dict[str, Any]:
    """提交当前组译文：先跑 QA 自检，再按 confirm 决定是否落盘。

    - 首次提交（``confirm=False``）命中 QA：不写入，返回 ``qa_pending``，
      分组保持已领取，调用方可修正译文后用同一 token 重提；
    - 无问题、或带 ``confirm=True`` 重提：写入并关闭该组。
    """
    base = get_project_root(root)
    rows = _normalize_translation_payload(units)
    with _TASK_LOCK:
        task = _read_task(task_id, base)
        if task.get("kind") != "translate":
            raise ValueError(f"不是翻译任务：{task_id}")
        if task.get("status") != "translating":
            status = task.get("status")
            if status == "profiling":
                chunks = task.get("analysis_chunks") or []
                done = sum(1 for chunk in chunks if chunk.get("profile_done"))
                raise ValueError(
                    f"本文档尚未提炼档案（{done}/{len(chunks)} 块已完成），不接受译文提交。"
                    "请先调用 next_translate_step 领取 document_profile 提示词，"
                    "逐块提炼并提交 profile；全部分块完成后才能翻译。"
                )
            raise ValueError(f"当前状态 {status} 不接受译文提交")
        groups = task.get("groups") or []
        # 重复 unit_id 说明模型输出有歧义，不能靠后写覆盖前写蒙混过去。
        seen: set[str] = set()
        duplicated: list[str] = []
        for row in rows:
            unit_id = str(row.get("unit_id"))
            if unit_id in seen:
                duplicated.append(unit_id)
            seen.add(unit_id)
        if duplicated:
            raise ValueError(f"同一 unit_id 重复提交：{'、'.join(sorted(set(duplicated)))}")
        translation_by_id = {
            str(row.get("unit_id")): str(row.get("translation") or "") for row in rows
        }
        known_ids = {str(unit.get("unit_id")) for unit in task.get("units") or []}
        unknown = sorted(set(translation_by_id) - known_ids)
        if unknown:
            raise ValueError(f"提交了不存在的 unit_id：{'、'.join(unknown[:5])}")
        token_text = clean_text(claim_token)
        if not token_text:
            raise ValueError(
                "缺少 claim_token：请先调用 next_translate_step 领取翻译分组，再回传它返回的凭证"
            )
        # 归属只认 token：它直接指向被领取的那一组，不再依赖 unit_id 反查。
        index = next(
            (
                position
                for position, candidate in enumerate(groups)
                if candidate.get("claim_token") == token_text
                and not candidate.get("translate_done")
            ),
            None,
        )
        if index is None:
            raise ValueError("领取凭证无效：分组已提交或已被重新领取，请重新调用 next_translate_step")
        if index < 0 or index >= len(groups):
            raise ValueError("翻译分组索引越界")
        group = groups[index]
        by_id = {str(unit.get("unit_id")): unit for unit in task.get("units") or []}
        # unit_id 由模型原样复制，先校验范围，再按原文相等把译文
        # 铺到同组内所有同名单元，最后按原始单元逐个 QA。
        valid_ids = {str(unit_id) for unit_id in group.get("unit_ids") or []}
        rows = [row for row in rows if isinstance(row, dict)]
        unknown = [
            str(row.get("unit_id") or "").strip()
            for row in rows
            if str(row.get("unit_id") or "").strip() not in valid_ids
        ]
        if unknown:
            raise ValueError(
                "unit_id 必须原样复制提示词 JSON 里的值："
                + "、".join(sorted(set(unknown))[:5])
            )
        rows = expand_rows(rows, list(task.get("units") or []))
        translation_by_id = {
            str(row.get("unit_id")): str(row.get("translation") or "") for row in rows
        }
        missing = [
            str(unit_id)
            for unit_id in group.get("unit_ids") or []
            if str(unit_id) not in translation_by_id
        ]
        if missing:
            raise ValueError(
                f"本组共 {len(group.get('unit_ids') or [])} 句，缺少 {len(missing)} 句未提交："
                f"{'、'.join(missing[:5])}"
            )
        matcher = Matcher.load(base)
        checked: list[dict[str, Any]] = []
        rejections: list[dict[str, Any]] = []
        for unit_id in group.get("unit_ids") or []:
            unit = by_id.get(str(unit_id))
            if unit is None:
                continue
            translation = translation_by_id.get(str(unit_id), "")
            qa = check_translation(unit.get("source", ""), translation, matcher)
            entry = {
                "unit_id": unit_id,
                "translation": translation,
                "qa": qa,
            }
            checked.append(entry)
            # QA 只提醒不阻止：命中硬伤也照常入库，只把该句标成 warning。
            # 是否值得返工由人复核决定，不再把提交整组挡回去。
            if not qa.get("passed"):
                rejections.append(
                    {
                        "unit_id": unit_id,
                        "source": unit.get("source", ""),
                        "translation": translation,
                        "errors": qa.get("errors") or [],
                        "warnings": qa.get("warnings") or [],
                    }
                )
        if rejections and not (confirm or force):
            # 首次提交只做 QA 自检：不落盘，保持领取状态以便调用方修正后重提。
            _claim_group(group, _CLAIM_DEFAULT_TTL, token_text)
            _write_task(task, base)
            return {
                "ok": True,
                "task_id": task_id,
                "status": "qa_pending",
                "group_id": group.get("group_id"),
                "warning_count": len(rejections),
                "qa_flagged": rejections,
                "hint": (
                    "已校验未写入：按 qa_flagged 修正后用同一 claim_token 带 "
                    "confirm=true 重提该组；确认原译无误也可直接 confirm=true。"
                ),
                "progress": _translate_progress(task),
            }
        for entry in checked:
            unit = by_id[str(entry["unit_id"])]
            unit["translation"] = entry["translation"]
            unit["qa"] = entry["qa"]
            unit["updated_at"] = now_iso()
            if entry["qa"].get("passed"):
                unit["status"] = "pending"
            else:
                unit["status"] = "warning"
            unit["matched_terms"] = [
                match.get("src") for match in matcher.match(unit.get("source", ""))
            ]
        group["translate_done"] = True
        group["status"] = "translated"
        group["translate_raw_chars"] = len(str(raw_response or ""))
        _clear_claim(group)
        next_index = next(
            (
                position
                for position in range(index + 1, len(groups))
                if not groups[position].get("translate_done")
            ),
            None,
        )
        if next_index is None:
            next_index = next(
                (
                    position
                    for position in range(0, index)
                    if not groups[position].get("translate_done")
                ),
                None,
            )
        if next_index is None:
            task["translate_index"] = len(groups)
            task["status"] = "completed"
            task["completed_at"] = now_iso()
        else:
            task["translate_index"] = next_index
        saved = _save_task_translation(task, base)
        revision = _write_task(task, base)
        warn_count = sum(1 for entry in checked if not entry["qa"].get("passed"))
        return {
            "ok": True,
            "task_id": task_id,
            "status": task.get("status"),
            "group_id": group.get("group_id"),
            "saved_units": len(checked),
            "warning_count": warn_count,
            "qa_flagged": len(rejections),
            "forced": bool(force),
            "qa": [{"unit_id": entry["unit_id"], **entry["qa"]} for entry in checked],
            "translation_doc": saved.get("doc_name"),
            "translation_summary": saved.get("summary"),
            "progress": _translate_progress(task),
            "next": (
                "completed" if task.get("status") == "completed" else "translate"
            ),
            "revision": revision,
        }


# ---------------------------------------------------------------- 通用


def get_task(task_id: str, root: str | Path | None = None) -> dict[str, Any]:
    task = _read_task(task_id, root)
    if task.get("kind") == "extract":
        return get_extract_task(task_id, root)
    return get_translate_task(task_id, root)


def _drop_task_staging_rows(task_id: str, base: Path) -> int:
    """从 staging 批次中移除指定任务的候选；空批次整体删除。"""
    removed = 0
    files = list(staging_batches_dir(base).glob("batch_*.json"))
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        rows = data.get("candidates")
        if not isinstance(rows, list):
            continue
        kept = [
            row
            for row in rows
            if not (
                isinstance(row, dict)
                and clean_text(row.get("task_id")) == task_id
            )
        ]
        dropped = len(rows) - len(kept)
        if not dropped:
            continue
        removed += dropped
        if kept:
            temp = path.with_name(f".{path.name}.{secrets.token_hex(3)}.tmp")
            data["candidates"] = kept
            temp.write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            temp.replace(path)
        else:
            path.unlink()
    return removed


def _drop_task_reports(task: dict[str, Any], base: Path) -> int:
    """删除任务 JSON 中登记的命中报告，仅限 output/checkups 内。"""
    removed = 0
    checkups = checkups_dir(base).resolve()
    for value in (task.get("report_files") or {}).values():
        if not value:
            continue
        path = Path(str(value))
        if not path.is_absolute():
            path = base / path
        try:
            resolved = path.resolve()
            resolved.relative_to(checkups)
        except (OSError, ValueError):
            continue
        if resolved.is_file():
            resolved.unlink()
            removed += 1
    return removed


def _drop_task_workspace(task: dict[str, Any], task_id: str, base: Path) -> int:
    """删除该任务的运行时稿件（工作区里的逐句译稿）。

    只动 ``data/runtime/translations``，已确认导出的 ``output/translations``
    属于长期资产，不在这里删。匹配两条线索：文档名，或稿件里记的 task_id。
    """
    work = working_translations_dir(base)
    if not work.is_dir():
        return 0
    doc_name = clean_text(task.get("document_name"))
    target_key = doc_name.replace("\\", "/").strip("/") if doc_name else ""
    removed = 0
    for path in sorted(work.rglob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        key = clean_text(payload.get("doc_name")).replace("\\", "/").strip("/")
        owner = clean_text(payload.get("task_id"))
        if target_key and key == target_key:
            pass
        elif owner and owner == task_id:
            pass
        else:
            continue
        path.unlink()
        removed += 1
    return removed


def _drop_task_reports_by_id(task_id: str, base: Path) -> int:
    """按文件名里的 task_id 删命中报告，不依赖任务 JSON 的 report_files 清单。

    报告命名固定为 ``{kind}_{stem}_{task_id}.json``，所以任务文件损坏时
    仍然能把它产生的报告删干净，不留孤儿。
    """
    folder = checkups_dir(base)
    if not folder.is_dir():
        return 0
    removed = 0
    for path in sorted(folder.glob(f"*_{task_id}.json")) + sorted(
        folder.glob(f"*_{task_id}.md")
    ):
        if path.is_file():
            path.unlink()
            removed += 1
    return removed


def _task_leftovers(task_id: str, base: Path) -> list[str]:
    """删除后复查：仍带着该 task_id 的产物就是残留。"""
    found: list[str] = []
    folder = checkups_dir(base)
    if folder.is_dir():
        for path in folder.glob(f"*_{task_id}*"):
            if path.is_file():
                found.append(str(path.relative_to(base)))

    work = working_translations_dir(base)
    if work.is_dir():
        for path in work.rglob("*.json"):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict) and clean_text(payload.get("task_id")) == task_id:
                found.append(str(path.relative_to(base)))

    batches = list(staging_batches_dir(base).glob("*.json"))
    for path in batches:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        for row in data.get("candidates") or []:
            if isinstance(row, dict) and clean_text(row.get("task_id")) == task_id:
                found.append(f"{path.relative_to(base)}#candidate")
                break

    task_file = _task_path(task_id, base)
    if task_file.is_file():
        found.append(str(task_file.relative_to(base)))
    return found


def batch_delete_tasks(
    task_ids: Iterable[str],
    root: str | Path | None = None,
) -> dict[str, Any]:
    """批量删除任务：逐个调用 ``delete_task``，单个失败不影响其余。

    与单条删除语义完全一致——连带清理该任务的草稿候选、命中报告、
    运行时稿件与档案缓存；已导出的译文（``output/translations``）保留。
    """
    base = get_project_root(root)
    wanted: list[str] = []
    seen: set[str] = set()
    for raw in task_ids or []:
        task_id = clean_text(raw)
        if task_id and task_id not in seen:
            seen.add(task_id)
            wanted.append(task_id)
    if not wanted:
        raise ValueError("task_ids 不能为空")

    deleted: list[str] = []
    failed: list[dict[str, str]] = []
    removed_total = {
        "staging_candidates": 0,
        "report_files": 0,
        "workspace_files": 0,
        "profile_caches": 0,
    }
    for task_id in wanted:
        try:
            result = delete_task(task_id, base)
        except (FileNotFoundError, ValueError, OSError) as exc:
            failed.append({"task_id": task_id, "error": str(exc)})
            continue
        deleted.append(task_id)
        for key in removed_total:
            removed_total[key] += int((result.get("removed") or {}).get(key) or 0)
    return {
        "ok": True,
        "deleted_count": len(deleted),
        "failed_count": len(failed),
        "deleted": deleted,
        "failed": failed,
        "removed": removed_total,
        "revision": current_revision(base),
    }


def delete_task(task_id: str, root: str | Path | None = None) -> dict[str, Any]:
    base = get_project_root(root)
    path = _task_path(task_id, base)
    if not path.is_file():
        raise FileNotFoundError(f"任务不存在：{task_id}")
    with _TASK_LOCK:
        # 任务 JSON 只用来补充历史命名，不作为清理依据：文件损坏也能删干净。
        try:
            task = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            task = {}
        if not isinstance(task, dict):
            task = {}
        removed_staging = _drop_task_staging_rows(task_id, base)
        # 两条路径取并集：清单里登记的 + 文件名里带 task_id 的。
        removed_reports = _drop_task_reports(task, base) + _drop_task_reports_by_id(
            task_id, base
        )
        removed_workspace = _drop_task_workspace(task, task_id, base)
        removed_profiles = release_task(task_id, base)
        path.unlink()
        leftovers = _task_leftovers(task_id, base)
        revision = bump_revision(base)
    return {
        "ok": True,
        "task_id": task_id,
        "deleted": True,
        "revision": revision,
        "removed": {
            "staging_candidates": removed_staging,
            "report_files": removed_reports,
            "workspace_files": removed_workspace,
            "profile_caches": removed_profiles,
        },
        # 空列表表示该任务已无任何残留；非空说明清理未覆盖到，需要人工处理。
        "leftovers": leftovers,
    }