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
from .extractor import (
    candidates_from_payload,
    detect_unlisted_candidates,
    normalize_extracted_items,
    read_rule,
    render_extraction_prompt,
    tolerant_json_loads,
)
from .grouping import plan_document_flow
from .matcher import Matcher, format_constraints
from .parser import extract_clean_chunks, parse_document
from .paths import (
    checkups_dir,
    ensure_project_layout,
    get_project_root,
    input_extract_dir,
    input_translate_dir,
    tasks_dir,
)
from .prompt_registry import get_prompt_meta, record_injection, render_prompt
from .qa import check_translation, hard_errors
from .revision import bump_revision
from .schema import clean_text, now_iso, translation_note_of
from .style import detect_scene, get_style_guide

_TASK_LOCK = threading.RLock()
TASK_KINDS = ("extract", "translate")
TRANSLATE_PHASES = ("profiling", "translating", "auditing", "completed")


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
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for text in texts:
        for match in matcher.match(text):
            key = (str(match.get("kind")), str(match.get("src")))
            row = rows.get(key)
            if row is None:
                row = {
                    "src": match.get("src"),
                    "target": match.get("target"),
                    "kind": match.get("kind"),
                    "category": match.get("category") or match.get("domain"),
                    "canonical": match.get("canonical") or "",
                    "character_target": match.get("character_target") or "",
                    "related_character": match.get("related_character") or "",
                    "alias_kind": match.get("alias_kind") or "",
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
    unlisted: list[dict[str, Any]],
) -> dict[str, int]:
    return {
        "approved_unique": len(approved),
        "approved_hits": sum(int(row["count"]) for row in approved),
        "staging_unique": len(staging),
        "staging_hits": sum(int(row["count"]) for row in staging),
        "unlisted_count": len(unlisted),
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
    matcher = Matcher.load(base)
    approved = _approved_hit_rows(texts, matcher)
    staging = _staging_hit_rows(texts, base)
    unlisted = detect_unlisted_candidates(texts, matcher)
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
        "match_summary": _match_summary(approved, staging, unlisted),
        "approved_terms": approved,
        "staging_terms": staging,
        "ambiguous": ambiguous,
        "translation_notes": notes,
        "unlisted": unlisted,
    }


def _build_translate_report(
    task: dict[str, Any], texts: list[str], base: Path
) -> dict[str, Any]:
    matcher = Matcher.load(base)
    approved = _approved_hit_rows(texts, matcher)
    unlisted = detect_unlisted_candidates(texts, matcher)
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
    documents: list[dict[str, Any]] = []
    by_doc: dict[str, list[str]] = {}
    for unit in task.get("units") or []:
        source = str(unit.get("source") or "")
        if not source:
            continue
        by_doc.setdefault(str(unit.get("source_doc") or ""), []).append(source)
    for source_doc, sources in by_doc.items():
        documents.append({"source_file": source_doc, "text": "\n".join(sources)})
    return {
        "task_id": task.get("task_id"),
        "kind": "translate",
        "task_name": task.get("task_name") or task.get("document_name") or "",
        "document_name": task.get("document_name") or task.get("task_name") or "",
        "source_files": task.get("source_files") or [],
        "documents": documents,
        "generated_at": now_iso(),
        "match_summary": _match_summary(approved, [], unlisted),
        "approved_terms": approved,
        "staging_terms": [],
        "ambiguous": ambiguous,
        "translation_notes": notes,
        "unlisted": unlisted,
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
        scene=str(task.get("scene") or "auto"),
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
                "scene": group.get("scene"),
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
    # 旧版报告没有 documents（原稿内容）字段，按当前任务数据重建一次。
    if cached is None or "documents" not in cached:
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


def _launch_folder(folder: Path) -> None:
    """在系统文件管理器中打开目录；测试可 monkeypatch 此函数。"""
    if sys.platform.startswith("win"):
        os.startfile(str(folder))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(folder)])
    else:
        subprocess.Popen(["xdg-open", str(folder)])


def open_report_folder(task_id: str, root: str | Path | None = None) -> dict[str, Any]:
    """打开任务 JSON 报告所在的 output/checkups 目录。"""
    base = get_project_root(root)
    report = get_task_report(task_id, root=base)
    path = Path(str(report.get("path") or "")).resolve()
    folder = path.parent
    allowed = checkups_dir(base).resolve()
    if folder != allowed and allowed not in folder.parents:
        raise ValueError("报告路径不在 output/checkups 内")
    _launch_folder(folder)
    return {
        "ok": True,
        "task_id": task_id,
        "path": str(folder),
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
    return {
        "claim_token": chunk.get("claim_token") or "",
        "claimed_by": chunk.get("claimed_by") or "",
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
    """新建术语提炼任务：清洗 + 均衡切块 + 双层词库命中报告。"""
    base = get_project_root(root)
    ensure_project_layout(base)
    folder = input_extract_dir(base)
    files = _resolve_files(
        source_files,
        folder,
        base,
        default_folder=folder if recursive else folder,
    )
    derived_name = (
        clean_text(task_name)
        or directory_hint(source_files, folder)
        or derive_document_name(files, folder)
    )
    matcher = Matcher.load(base)
    chunks: list[dict[str, Any]] = []
    for path in files:
        relative = _rel_name(path, folder)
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
        raise ValueError("原文中没有可提炼的文本")
    for index, chunk in enumerate(chunks, start=1):
        chunk["chunk_id"] = f"chunk_{index:04d}"
    task = {
        "task_id": _new_task_id("ext", base),
        "kind": "extract",
        "status": "in_progress",
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "task_name": derived_name or "",
        "document_name": derived_name or "",
        "source_files": [_rel_name(path, folder) for path in files],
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
    directory = tasks_dir(base)
    tasks: list[dict[str, Any]] = []
    if directory.is_dir():
        for path in sorted(directory.glob("ext-*.json")):
            try:
                task = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(task, dict):
                continue
            tasks.append(
                {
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
            )
    tasks.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
    return {"tasks": tasks, "count": len(tasks)}


def next_extract_step(
    task_id: str,
    root: str | Path | None = None,
    agent_id: str = "",
    claim_ttl_seconds: int = 900,
    claim_token: str = "",
) -> dict[str, Any]:
    """领取下一个待提炼切块。

    多代理并发时每个代理必须传不同的 ``agent_id``；返回的 ``claim_token``
    要原样传回 ``submit_extract_step``。领取有 TTL，过期后其他代理可重新领取。
    """
    base = get_project_root(root)
    agent = clean_text(agent_id) or "default"
    try:
        ttl = int(claim_ttl_seconds)
    except (TypeError, ValueError):
        ttl = 900
    ttl = max(_CLAIM_MIN_TTL, min(_CLAIM_MAX_TTL, ttl))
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
        token_text = clean_text(claim_token)
        selected: int | None = None
        if token_text:
            for position, chunk in enumerate(chunks):
                if (
                    chunk.get("claim_token") == token_text
                    and chunk.get("status") != "submitted"
                ):
                    selected = position
                    break
            if selected is None:
                raise ValueError("领取凭证无效或已过期")
            claimed_by = clean_text(chunks[selected].get("claimed_by"))
            if (
                not _claim_is_active(chunks[selected], now)
                and claimed_by not in {"", agent}
            ):
                raise ValueError("领取凭证已过期")
        else:
            start = int(task.get("step_index") or 0)
            start = min(max(start, 0), len(chunks))
            order = list(range(start, len(chunks))) + list(range(0, start))
            for position in order:
                chunk = chunks[position]
                if chunk.get("status") == "submitted":
                    continue
                if (
                    _claim_is_active(chunk, now)
                    and clean_text(chunk.get("claimed_by")) not in {"", agent}
                ):
                    continue
                selected = position
                break
            if selected is None:
                return {
                    "ok": True,
                    "task_id": task_id,
                    "status": "waiting",
                    "progress": _extract_progress(task),
                    "message": "当前所有待提炼切块均已被其他代理领取，请稍后重试。",
                    "retry_after": 5,
                }
        chunk = chunks[selected]
        if (
            _claim_is_active(chunk, now)
            and clean_text(chunk.get("claimed_by")) == agent
        ):
            token = clean_text(chunk.get("claim_token")) or secrets.token_hex(8)
        else:
            token = secrets.token_hex(8)
            chunk["claimed_at"] = now_iso()
        chunk["claim_token"] = token
        chunk["claimed_by"] = agent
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
        template=read_rule("term_extraction.txt", base),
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
            "agent_id": agent,
            "claim_token": token,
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
            "agent_id": agent,
            "expires_at": chunk.get("claim_expires_at"),
        },
        "claim_token": token,
        "claimed_by": agent,
        "claim_expires_at": chunk.get("claim_expires_at"),
        "progress": progress,
        "revision": revision,
        "prompt_key": "term_extraction",
        "rules_path": "rules/term_extraction.txt",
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
        if token_text:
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
                raise ValueError("领取凭证无效或已过期")
        else:
            index = int(task.get("step_index") or 0)
            if index >= len(chunks):
                raise ValueError("任务切块索引越界")
            if _claim_is_active(chunks[index]):
                raise ValueError("当前切块已被代理领取，请传入 next_extract_step 返回的 claim_token")
        chunk = chunks[index]
        normalized = normalize_extracted_items(
            rows,
            chunk_text=chunk.get("text", ""),
            source_doc=chunk.get("source_doc", ""),
            task_id=task_id,
        )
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
    return {
        "story_theme": "",
        "narrative_focus": "",
        "characters": [],
        "relations": [],
    }


def _merge_text(existing: str, incoming: str) -> str:
    old = clean_text(existing)
    new = clean_text(incoming)
    if not new:
        return old
    if not old or new in old:
        return old or new
    if old in new:
        return new
    return f"{old}；{new}"


def _merge_profile(
    profile: dict[str, Any],
    incoming: dict[str, Any],
) -> dict[str, Any]:
    merged = {
        "story_theme": _merge_text(profile.get("story_theme", ""), incoming.get("story_theme", "")),
        "narrative_focus": _merge_text(
            profile.get("narrative_focus", ""), incoming.get("narrative_focus", "")
        ),
        "characters": [],
        "relations": [],
    }
    characters: dict[str, dict[str, Any]] = {}
    for row in list(profile.get("characters") or []) + list(incoming.get("characters") or []):
        if not isinstance(row, dict):
            continue
        name = clean_text(row.get("name"))
        if not name:
            continue
        item = characters.setdefault(
            name, {"name": name, "role": "", "speech": ""}
        )
        for field in ("role", "speech"):
            value = clean_text(row.get(field))
            if value:
                item[field] = value
    merged["characters"] = list(characters.values())
    relations: dict[tuple[str, str], dict[str, Any]] = {}
    for row in list(profile.get("relations") or []) + list(incoming.get("relations") or []):
        if not isinstance(row, dict):
            continue
        source = clean_text(row.get("from") or row.get("source"))
        target = clean_text(row.get("to") or row.get("target"))
        if not source or not target:
            continue
        key = (source, target)
        item = relations.setdefault(
            key, {"from": source, "to": target, "relation": ""}
        )
        value = clean_text(row.get("relation") or row.get("description"))
        if value:
            item["relation"] = value
    merged["relations"] = list(relations.values())
    return merged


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
    summary: dict[tuple[str, str], dict[str, Any]] = {}
    ambiguous: list[dict[str, Any]] = []
    group_rows: list[dict[str, Any]] = []
    for group in groups:
        unit_rows: list[dict[str, Any]] = []
        for unit_id in group.get("unit_ids") or []:
            unit = by_id.get(str(unit_id)) or {}
            matches = matcher.match(unit.get("source", ""))
            rows: list[dict[str, Any]] = []
            for match in matches:
                key = (str(match.get("kind")), str(match.get("src")))
                bucket = summary.get(key)
                if bucket is None:
                    bucket = {
                        "src": match.get("src"),
                        "target": match.get("target"),
                        "kind": match.get("kind"),
                        "category": match.get("category") or match.get("domain"),
                        "canonical": match.get("canonical", ""),
                        "related_character": match.get("related_character", ""),
                        "alias_kind": match.get("alias_kind", ""),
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
                "scene": group.get("scene"),
                "units": unit_rows,
            }
        )
    terms = sorted(
        summary.values(),
        key=lambda row: (-int(row.get("count", 0)), str(row.get("src", ""))),
    )
    counts = {"角色": 0, "别称": 0, "机制": 0, "专名": 0}
    for row in terms:
        if row.get("kind") == "alias":
            counts["别称"] += int(row["count"])
        elif row.get("kind") == "character":
            counts["角色"] += int(row["count"])
        elif row.get("category") == "专名":
            counts["专名"] += int(row["count"])
        else:
            counts["机制"] += int(row["count"])
    unlisted = detect_unlisted_candidates(
        [unit.get("source", "") for unit in units], matcher
    )
    return {
        "terms": terms,
        "unique_count": len(terms),
        "total_occurrences": sum(int(row["count"]) for row in terms),
        "category_counts": counts,
        "ambiguous": ambiguous,
        "groups": group_rows,
        "unlisted": unlisted,
        "unlisted_count": len(unlisted),
    }


def _translate_progress(task: dict[str, Any]) -> dict[str, Any]:
    groups = task.get("groups") or []
    profile_enabled = bool(task.get("document_profile_enabled"))
    audit_enabled = bool(task.get("audit_enabled"))
    total = (len(groups) if profile_enabled else 0) + len(groups) + (1 if audit_enabled else 0)
    done = 0
    if profile_enabled:
        done += sum(1 for group in groups if group.get("profile_done"))
    done += sum(1 for group in groups if group.get("translate_done"))
    if audit_enabled and (task.get("audit") or {}).get("submitted_at"):
        done += 1
    units = task.get("units") or []
    return {
        "total_steps": total,
        "done_steps": done,
        "percent": _progress_percent(done, total),
        "phase": task.get("status"),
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
            "scene": group.get("scene"),
            "status": group.get("status", "pending"),
            "profile_done": bool(group.get("profile_done")),
            "translate_done": bool(group.get("translate_done")),
        }
        for group in task.get("groups") or []
    ]


def init_translate_task(
    source_files: str | Iterable[str] | None = None,
    scene: str = "auto",
    root: str | Path | None = None,
    target_units: int = 40,
    target_chars: int = 2500,
    max_chars: int = 3500,
    audit: bool = False,
    task_name: str = "",
    output_report: bool = True,
) -> dict[str, Any]:
    """新建翻译任务：切分保护 + 均衡分组 + 已批准术语命中报告。"""
    base = get_project_root(root)
    ensure_project_layout(base)
    folder = input_translate_dir(base)
    files = _resolve_files(
        source_files,
        folder,
        base,
        default_folder=folder,
    )
    units: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    combined_text: list[str] = []
    for path in files:
        relative = _rel_name(path, folder)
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
        combined_text.append("")
    if not units:
        raise ValueError("原文中没有可翻译的文本")
    flow = plan_document_flow(
        units,
        scene if scene in {"story", "skill", "ui"} else "",
        target_units=target_units,
        target_chars=target_chars,
        max_chars=max_chars,
    )
    doc_scene = flow["scene"]
    groups = []
    for group in flow["groups"]:
        item = dict(group)
        item["profile_done"] = not flow["document_profile_enabled"]
        item["translate_done"] = False
        item["status"] = "pending"
        item["qa_rejected"] = False
        groups.append(item)
    audit_available = bool(flow["audit_available"])
    if audit and not audit_available:
        raise ValueError("当前文档场景/组数不满足审校条件（仅 >=3 组的剧情支持 audit）")
    audit_enabled = bool(audit and audit_available)
    matcher = Matcher.load(base)
    snapshot = _match_snapshot(units, groups, matcher)
    document_name = (
        clean_text(task_name)
        or directory_hint(source_files, folder)
        or derive_document_name(files, folder)
    )
    task = {
        "task_id": _new_task_id("tr", base),
        "kind": "translate",
        "status": "profiling" if flow["document_profile_enabled"] else "translating",
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "task_name": clean_text(task_name) or document_name or "",
        "source_files": [_rel_name(path, folder) for path in files],
        "document_name": document_name or "",
        "scene": doc_scene,
        "document_profile_enabled": bool(flow["document_profile_enabled"]),
        "audit_available": audit_available,
        "audit_enabled": audit_enabled,
        "document_profile": _profile_defaults(),
        "groups": groups,
        "units": units,
        "profile_index": 0 if flow["document_profile_enabled"] else -1,
        "translate_index": 0,
        "snapshot": snapshot,
        "audit": {
            "enabled": audit_enabled,
            "issues": [],
            "submitted_at": "",
            "raw_chars": 0,
        },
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
    revision = _write_task(task, base)
    return {
        "ok": True,
        "task_id": task["task_id"],
        "kind": "translate",
        "status": task["status"],
        "scene": doc_scene,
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
        "audit_available": audit_available,
        "audit_enabled": audit_enabled,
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
        "unlisted": snapshot.get("unlisted") or [],
        "unlisted_count": snapshot.get("unlisted_count", 0),
        "groups": [
            {
                "group_id": group.get("group_id"),
                "index": group.get("index"),
                "scene": group.get("scene"),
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
        "scene": task.get("scene"),
        "document_profile_enabled": bool(task.get("document_profile_enabled")),
        "audit_available": bool(task.get("audit_available")),
        "audit_enabled": bool(task.get("audit_enabled")),
        "document_profile": task.get("document_profile") or _profile_defaults(),
        "groups": _groups_meta(task),
        "units": _unit_rows(task),
        "progress": _translate_progress(task),
        "snapshot": task.get("snapshot") or {},
        "audit": task.get("audit") or {},
    }


def list_translate_tasks(root: str | Path | None = None) -> dict[str, Any]:
    base = get_project_root(root)
    directory = tasks_dir(base)
    tasks: list[dict[str, Any]] = []
    if directory.is_dir():
        for path in sorted(directory.glob("tr-*.json")):
            try:
                task = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(task, dict):
                continue
            tasks.append(
                {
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
                    "scene": task.get("scene"),
                    "group_count": len(task.get("groups") or []),
                    "unit_count": len(task.get("units") or []),
                    "progress": _translate_progress(task),
                }
            )
    tasks.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
    return {"tasks": tasks, "count": len(tasks)}


def next_translate_step(task_id: str, root: str | Path | None = None) -> dict[str, Any]:
    base = get_project_root(root)
    task = _read_task(task_id, base)
    if task.get("kind") != "translate":
        raise ValueError(f"不是翻译任务：{task_id}")
    status = task.get("status")
    progress = _translate_progress(task)
    if status == "completed":
        return {
            "ok": True,
            "task_id": task_id,
            "status": "completed",
            "progress": progress,
            "message": "任务已完成。",
        }
    matcher = Matcher.load(base)
    if status == "profiling":
        groups = task.get("groups") or []
        index = int(task.get("profile_index") or 0)
        if index < 0 or index >= len(groups):
            raise ValueError("profile 分组索引越界")
        group = groups[index]
        prompt = render_prompt("document_profile", {"chunk_text": group.get("text", "")}, base)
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
            "progress": progress,
            "prompt_key": "document_profile",
            "rules_path": "rules/document_profile.txt",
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
        units_text = "\n".join(
            f"[{unit.get('unit_id')}] {unit.get('source', '')}" for unit in group_units
        )
        style_guide = get_style_guide(task.get("scene") or "story", base)
        profile_text = json.dumps(
            task.get("document_profile") or {}, ensure_ascii=False, indent=2
        )
        prompt = render_prompt(
            "translation",
            {
                "style_guide": style_guide,
                "document_profile": profile_text,
                "terms": terms_text,
                "units_text": units_text,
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
                "scene": group.get("scene"),
                "unit_count": group.get("unit_count"),
            },
            "translate_index": index,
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
                            "related_character": match.get("related_character", ""),
                            "alias_kind": match.get("alias_kind", ""),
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
            "rules_path": "rules/translation.txt",
            "output_contract": get_prompt_meta("translation")["output_contract"],
            "prompt": prompt,
            "injection": {
                "id": injection["id"],
                "chars": injection["chars"],
                "at": injection["at"],
            },
        }
    if status == "auditing":
        translated = [unit for unit in task.get("units") or [] if clean_text(unit.get("translation"))]
        units_text = "\n".join(
            f"[{unit.get('unit_id')}] 原文：{unit.get('source', '')}\n译文：{unit.get('translation', '')}"
            for unit in translated
        )
        style_guide = get_style_guide(task.get("scene") or "story", base)
        profile_text = json.dumps(
            task.get("document_profile") or {}, ensure_ascii=False, indent=2
        )
        prompt = render_prompt(
            "document_audit",
            {
                "document_profile": profile_text,
                "style_guide": style_guide,
                "units_text": units_text,
            },
            base,
        )
        injection = record_injection(
            "translate",
            "document_audit",
            "next_translate_step",
            prompt,
            base,
            meta={"task_id": task_id, "unit_count": len(translated)},
        )
        return {
            "ok": True,
            "task_id": task_id,
            "status": status,
            "phase": "audit",
            "unit_count": len(translated),
            "document_profile": task.get("document_profile") or _profile_defaults(),
            "progress": progress,
            "prompt_key": "document_audit",
            "rules_path": "rules/document_audit.txt",
            "output_contract": get_prompt_meta("document_audit")["output_contract"],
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
        groups = task.get("groups") or []
        index = int(task.get("profile_index") or 0)
        if index < 0 or index >= len(groups):
            raise ValueError("profile 分组索引越界")
        incoming = {
            "story_theme": payload.get("story_theme", ""),
            "narrative_focus": payload.get("narrative_focus", ""),
            "characters": payload.get("characters") or [],
            "relations": payload.get("relations") or [],
        }
        task["document_profile"] = _merge_profile(
            task.get("document_profile") or _profile_defaults(), incoming
        )
        group = groups[index]
        group["profile_done"] = True
        group["status"] = "profile_submitted"
        group["profile_raw_chars"] = len(str(raw_response or ""))
        next_index = next(
            (
                position
                for position in range(index + 1, len(groups))
                if not groups[position].get("profile_done")
            ),
            None,
        )
        if next_index is None:
            next_index = next(
                (
                    position
                    for position in range(0, index)
                    if not groups[position].get("profile_done")
                ),
                None,
            )
        if next_index is None:
            task["status"] = "translating"
            task["profile_index"] = len(groups)
            task["translate_index"] = 0
        else:
            task["profile_index"] = next_index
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
        scene=task.get("scene") or "story",
        source_file=", ".join(task.get("source_files") or []),
        mode="append",
        task_id=task["task_id"],
        document_profile=task.get("document_profile") or {},
        groups=_groups_meta(task),
        root=base,
    )


def submit_translate_step(
    task_id: str,
    units: Any,
    force: bool = False,
    raw_response: str = "",
    root: str | Path | None = None,
) -> dict[str, Any]:
    """提交当前组译文：即时确定性 QA，硬伤默认退回不推进。"""
    base = get_project_root(root)
    rows = _normalize_translation_payload(units)
    with _TASK_LOCK:
        task = _read_task(task_id, base)
        if task.get("kind") != "translate":
            raise ValueError(f"不是翻译任务：{task_id}")
        if task.get("status") != "translating":
            raise ValueError(f"当前状态 {task.get('status')} 不接受译文提交")
        groups = task.get("groups") or []
        index = int(task.get("translate_index") or 0)
        if index < 0 or index >= len(groups):
            raise ValueError("翻译分组索引越界")
        group = groups[index]
        translation_by_id = {
            str(row.get("unit_id")): str(row.get("translation") or "") for row in rows
        }
        by_id = {str(unit.get("unit_id")): unit for unit in task.get("units") or []}
        matcher = Matcher.load(base)
        scene = task.get("scene") or "story"
        checked: list[dict[str, Any]] = []
        rejections: list[dict[str, Any]] = []
        for unit_id in group.get("unit_ids") or []:
            unit = by_id.get(str(unit_id))
            if unit is None:
                continue
            translation = translation_by_id.get(str(unit_id), "")
            qa = check_translation(unit.get("source", ""), translation, matcher, scene)
            entry = {
                "unit_id": unit_id,
                "translation": translation,
                "qa": qa,
            }
            checked.append(entry)
            if not qa.get("passed") and not force:
                rejections.append(
                    {
                        "unit_id": unit_id,
                        "source": unit.get("source", ""),
                        "translation": translation,
                        "errors": qa.get("errors") or [],
                        "warnings": qa.get("warnings") or [],
                    }
                )
        if rejections:
            return {
                "ok": False,
                "task_id": task_id,
                "status": "qa_rejected",
                "group_id": group.get("group_id"),
                "rejected_count": len(rejections),
                "rejections": rejections,
                "hint": "修正上述硬伤后重新提交；确需保留当前译文可传 force=true（会标记 warning）。",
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
            if task.get("audit_enabled"):
                task["status"] = "auditing"
            else:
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
            "forced": bool(force),
            "qa": [entry["qa"] for entry in checked],
            "translation_doc": saved.get("doc_name"),
            "translation_summary": saved.get("summary"),
            "progress": _translate_progress(task),
            "next": (
                "audit"
                if task.get("status") == "auditing"
                else "completed"
                if task.get("status") == "completed"
                else "translate"
            ),
            "revision": revision,
        }


def submit_audit_step(
    task_id: str,
    issues: Any,
    raw_response: str = "",
    root: str | Path | None = None,
) -> dict[str, Any]:
    """提交全文审校结果（不自动改译文，问题交给前端/人工确认）。"""
    base = get_project_root(root)
    payload = tolerant_json_loads(issues) if isinstance(issues, str) else issues
    if isinstance(payload, dict):
        payload = payload.get("issues") or []
    rows: list[dict[str, Any]] = []
    for row in payload if isinstance(payload, list) else []:
        if not isinstance(row, dict):
            continue
        unit_id = clean_text(row.get("unit_id") or row.get("id"))
        if not unit_id:
            continue
        rows.append(
            {
                "unit_id": unit_id,
                "severity": clean_text(row.get("severity")) or "warning",
                "suggestion": clean_text(row.get("suggestion")),
                "reason": clean_text(row.get("reason")),
            }
        )
    with _TASK_LOCK:
        task = _read_task(task_id, base)
        if task.get("kind") != "translate":
            raise ValueError(f"不是翻译任务：{task_id}")
        if task.get("status") != "auditing":
            raise ValueError(f"当前状态 {task.get('status')} 不接受审校提交")
        audit = task.get("audit") or {}
        audit.update(
            {
                "enabled": bool(task.get("audit_enabled")),
                "issues": rows,
                "submitted_at": now_iso(),
                "raw_chars": len(str(raw_response or "")),
            }
        )
        task["audit"] = audit
        task["status"] = "completed"
        task["completed_at"] = now_iso()
        revision = _write_task(task, base)
        severity_counts: dict[str, int] = {}
        for row in rows:
            severity_counts[row["severity"]] = severity_counts.get(row["severity"], 0) + 1
        return {
            "ok": True,
            "task_id": task_id,
            "status": "completed",
            "issue_count": len(rows),
            "severity_counts": severity_counts,
            "issues": rows[:200],
            "progress": _translate_progress(task),
            "revision": revision,
        }


# ---------------------------------------------------------------- 通用


def get_task(task_id: str, root: str | Path | None = None) -> dict[str, Any]:
    task = _read_task(task_id, root)
    if task.get("kind") == "extract":
        return get_extract_task(task_id, root)
    return get_translate_task(task_id, root)


def delete_task(task_id: str, root: str | Path | None = None) -> dict[str, Any]:
    base = get_project_root(root)
    path = _task_path(task_id, base)
    if not path.is_file():
        raise FileNotFoundError(f"任务不存在：{task_id}")
    path.unlink()
    revision = bump_revision(base)
    return {"ok": True, "task_id": task_id, "deleted": True, "revision": revision}