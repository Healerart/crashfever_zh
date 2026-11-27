"""task_id 驱动的双线状态机：术语提炼（extract）与正文翻译（translate）。

所有任务持久化在 ``data/tasks/<task_id>.json``，仅做原子 JSON 写入并递增
``data/runtime/revision.txt``；AI 不接触文件路径，只需按步骤提交 JSON。
"""

from __future__ import annotations

import json
import secrets
import threading
from datetime import datetime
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
    ensure_project_layout,
    get_project_root,
    input_extract_dir,
    input_translate_dir,
    tasks_dir,
)
from .prompt_registry import get_prompt_meta, record_injection, render_prompt
from .qa import check_translation, hard_errors
from .revision import bump_revision
from .schema import clean_text, now_iso
from .style import detect_scene, get_style_guide

_TASK_LOCK = threading.RLock()
TASK_KINDS = ("extract", "translate")
TRANSLATE_PHASES = ("profiling", "translating", "auditing", "completed")


# ---------------------------------------------------------------- 基础存取


def _new_task_id(prefix: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    return f"{prefix}-{stamp}-{secrets.token_hex(3)}"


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
        files = [
            path
            for path in sorted(default_folder.rglob("*"))
            if path.is_file()
            and path.suffix.lower() in {".json", ".md", ".markdown", ".txt"}
            and not path.name.startswith(".")
        ]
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
            if not candidate.is_file():
                raise FileNotFoundError(text)
            files.append(candidate)
            continue
        for base_folder in (folder, default_folder, base):
            candidate = base_folder / text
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


def _progress_percent(done: int, total: int) -> int:
    if total <= 0:
        return 100
    return max(0, min(100, int(round(done * 100 / total))))


# ---------------------------------------------------------------- 提炼任务


def _extract_progress(task: dict[str, Any]) -> dict[str, Any]:
    chunks = task.get("chunks") or []
    total = len(chunks)
    done = sum(1 for chunk in chunks if chunk.get("status") == "submitted")
    return {
        "total": total,
        "done": done,
        "remaining": total - done,
        "percent": _progress_percent(done, total),
        "step_index": int(task.get("step_index") or 0),
        "candidate_total": int(task.get("candidate_total") or 0),
        "phase": "extract" if task.get("status") != "completed" else "completed",
    }


def init_extract_task(
    source_files: str | Iterable[str] | None = None,
    max_chunk_chars: int = 3000,
    root: str | Path | None = None,
    recursive: bool = True,
) -> dict[str, Any]:
    """新建术语提炼任务：清洗 + 均衡切块 + 预计算每块命中参考词。"""
    base = get_project_root(root)
    ensure_project_layout(base)
    folder = input_extract_dir(base)
    files = _resolve_files(
        source_files,
        folder,
        base,
        default_folder=folder if recursive else folder,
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
            chunks.append(chunk)
    if not chunks:
        raise ValueError("原文中没有可提炼的文本")
    for index, chunk in enumerate(chunks, start=1):
        chunk["chunk_id"] = f"chunk_{index:04d}"
    task = {
        "task_id": _new_task_id("ext"),
        "kind": "extract",
        "status": "in_progress",
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "source_files": [_rel_name(path, folder) for path in files],
        "max_chunk_chars": int(max_chunk_chars),
        "chunks": chunks,
        "step_index": 0,
        "candidate_total": 0,
        "prompt_key": "term_extraction",
    }
    revision = _write_task(task, base)
    return {
        "ok": True,
        "task_id": task["task_id"],
        "kind": "extract",
        "status": task["status"],
        "source_files": task["source_files"],
        "total_chunks": len(chunks),
        "progress": _extract_progress(task),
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
                "text": chunk.get("text", ""),
            }
            for chunk in task.get("chunks") or []
        ],
        "candidate_total": task.get("candidate_total", 0),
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
                    "source_files": task.get("source_files") or [],
                    "total_chunks": len(task.get("chunks") or []),
                    "candidate_total": task.get("candidate_total", 0),
                    "progress": _extract_progress(task),
                }
            )
    tasks.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
    return {"tasks": tasks, "count": len(tasks)}


def next_extract_step(task_id: str, root: str | Path | None = None) -> dict[str, Any]:
    base = get_project_root(root)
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
    progress = _extract_progress(task)
    index = int(task.get("step_index") or 0)
    chunks = task.get("chunks") or []
    if index >= len(chunks):
        task["status"] = "completed"
        _write_task(task, base)
        return {
            "ok": True,
            "task_id": task_id,
            "status": "completed",
            "progress": _extract_progress(task),
            "message": "全部切块已提炼完成。",
        }
    chunk = chunks[index]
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
            "step_index": index,
            "source_doc": chunk.get("source_doc"),
        },
    )
    return {
        "ok": True,
        "task_id": task_id,
        "status": task.get("status"),
        "step_index": index,
        "chunk_id": chunk.get("chunk_id"),
        "chunk": {
            "chunk_id": chunk.get("chunk_id"),
            "source_doc": chunk.get("source_doc"),
            "char_count": chunk.get("char_count"),
            "text": chunk.get("text", ""),
            "reference_terms": chunk.get("reference_terms") or [],
        },
        "progress": progress,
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
        index = int(task.get("step_index") or 0)
        if index >= len(chunks):
            raise ValueError("任务切块索引越界")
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
    else:
        task["step_index"] = next_index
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
) -> dict[str, Any]:
    """新建翻译任务：切分保护 + 均衡分组 + 全量命中可视化快照。"""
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
    task = {
        "task_id": _new_task_id("tr"),
        "kind": "translate",
        "status": "profiling" if flow["document_profile_enabled"] else "translating",
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "source_files": [_rel_name(path, folder) for path in files],
        "document_name": Path(files[0]).stem if len(files) == 1 else "",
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
    }
    if not task["document_name"]:
        task["document_name"] = task["task_id"]
    revision = _write_task(task, base)
    return {
        "ok": True,
        "task_id": task["task_id"],
        "kind": "translate",
        "status": task["status"],
        "scene": doc_scene,
        "source_files": task["source_files"],
        "document_name": task["document_name"],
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