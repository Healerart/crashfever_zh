"""cf-translate-mcp：翻译任务状态机 + 匹配/QA/文档 MCP 工具。"""

from __future__ import annotations

import anyio
import json
from pathlib import Path
from typing import Any, Callable

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from . import importer, tasks
from .locks import mcp_write_lock
from .matcher import Matcher
from .parser import parse_document
from .paths import get_project_root, input_translate_dir
from .prompt_registry import (
    get_prompt_meta,
    list_prompts,
    load_last_injections,
    read_prompt,
    save_prompt,
    validate_prompt,
)
from .qa import check_translation as qa_check_translation
from .store import (
    data_counts,
    export_translation,
    list_translations,
    load_release,
    load_translation_view,
    save_translation as store_save_translation,
    save_translation_edits as store_save_translation_edits,
)
from .style import detect_scene, get_style_guide as style_get_style_guide, scene_from_name


_EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}, "additionalProperties": False}


def _any_payload() -> dict[str, Any]:
    return {
        "anyOf": [
            {"type": "string"},
            {"type": "array", "items": {"type": "object"}},
            {"type": "object"},
        ]
    }


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "list_inbox",
        "description": "扫描 input/to_translate/，返回文件、单元数与已翻译状态。",
        "inputSchema": _EMPTY_SCHEMA,
    },
    {
        "name": "prepare_translation",
        "description": "读取收件箱文件并返回带术语约束与风格规范的待译单元。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_name": {"type": "string"},
                "offset": {"type": "integer", "default": 0},
                "limit": {"type": "integer", "default": 30},
                "scene": {"type": "string", "enum": ["auto", "story", "skill", "ui"], "default": "auto"},
            },
            "required": ["file_name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "match_terms",
        "description": "实时 Sudachi 切词匹配已发布术语并返回约束文本。",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lookup_character",
        "description": "按日文原名、中文译名、简称或别称查角色档案。",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lookup_term",
        "description": "按关键词查专名/机制词。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "domain": {"type": "string", "default": ""},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_style_guide",
        "description": "按 story / skill / ui / all 返回 CrashFever 文风规范。",
        "inputSchema": {
            "type": "object",
            "properties": {"scene": {"type": "string", "default": "all"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "check_translation",
        "description": "执行确定性术语/连接符/尺寸/数字/占位符/技能人称 QA。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string"},
                "translation": {"type": "string"},
                "scene": {"type": "string", "default": "all"},
            },
            "required": ["source", "translation"],
            "additionalProperties": False,
        },
    },
    {
        "name": "save_translation",
        "description": "增量保存翻译文档（补术语、QA、状态与 summary），不生成静态 HTML。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc_name": {"type": "string"},
                "units": {"type": "array", "items": {"type": "object"}},
                "scene": {"type": "string", "default": "auto"},
                "source_file": {"type": "string", "default": ""},
                "mode": {"type": "string", "enum": ["append", "replace"], "default": "append"},
                "task_id": {"type": "string", "default": ""},
            },
            "required": ["doc_name", "units"],
            "additionalProperties": False,
        },
    },
    {
        "name": "init_translate_task",
        "description": "初始化正文翻译任务：切分保护、场景分组与已批准术语命中报告，返回 task_id。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_files": {
                    "anyOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}},
                    ],
                    "default": "",
                },
                "scene": {"type": "string", "enum": ["auto", "story", "skill", "ui"], "default": "auto"},
                "target_units": {"type": "integer", "default": 40},
                "target_chars": {"type": "integer", "default": 2500},
                "max_chars": {"type": "integer", "default": 3500},
                "audit": {"type": "boolean", "default": False},
                "task_name": {"type": "string", "default": ""},
                "output_report": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "next_translate_step",
        "description": "取当前阶段任务：剧情档案、下一组待译单元或全文审校提示词。",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_profile_step",
        "description": "提交当前剧情档案提炼结果（story_theme / narrative_focus / characters / relations）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "profile": _any_payload(),
                "raw_response": {"type": "string", "default": ""},
            },
            "required": ["task_id", "profile"],
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_translate_step",
        "description": "提交当前分组的译文单元；自动运行确定性 QA 并推进任务。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "units": _any_payload(),
                "force": {"type": "boolean", "default": False},
                "raw_response": {"type": "string", "default": ""},
            },
            "required": ["task_id", "units"],
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_audit_step",
        "description": "提交全文审校 issue 列表（unit_id / severity / suggestion / reason）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "issues": _any_payload(),
                "raw_response": {"type": "string", "default": ""},
            },
            "required": ["task_id", "issues"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_translate_task",
        "description": "读取翻译任务详情、分组状态与进度。",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_translate_tasks",
        "description": "列出全部正文翻译任务及进度。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]



def _inbox_file(file_name: str, root: str | Path | None = None) -> Path:
    base = input_translate_dir(root).resolve()
    path = Path(file_name)
    candidate = (base / path).resolve() if not path.is_absolute() else path.resolve()
    if candidate != base and base not in candidate.parents:
        raise PermissionError("只能读取 input/to_translate/ 中的文件")
    if not candidate.is_file():
        raise FileNotFoundError(file_name)
    return candidate


def list_inbox(root: str | Path | None = None) -> dict[str, Any]:
    base = get_project_root(root)
    docs = {doc.get("doc_name"): doc for doc in list_translations(base)["documents"]}
    rows: list[dict[str, Any]] = []
    for path in sorted(input_translate_dir(base).iterdir()):
        if not path.is_file() or path.suffix.lower() not in {".json", ".md", ".markdown", ".txt"}:
            continue
        try:
            units = parse_document(path)
            error = ""
        except Exception as exc:  # noqa: BLE001 - 展示解析错误
            units = []
            error = str(exc)
        saved = docs.get(path.stem) or {}
        translated_ids = {
            str(unit.get("unit_id"))
            for unit in saved.get("units") or []
            if str(unit.get("translation") or "").strip()
        }
        translated_sources = {
            str(unit.get("source") or "")
            for unit in saved.get("units") or []
            if str(unit.get("translation") or "").strip()
        }
        total = len(units)
        translated = sum(
            1
            for unit in units
            if str(unit.get("unit_id")) in translated_ids
            or str(unit.get("source") or "") in translated_sources
        )
        state = "complete" if total and translated >= total else ("partial" if translated else "not_started")
        rows.append(
            {
                "file_name": path.name,
                "doc_name": path.stem,
                "unit_count": total,
                "translated_count": translated,
                "status": state,
                "error": error,
            }
        )
    return {"ok": True, "files": rows, "total": len(rows)}


def prepare_translation(
    file_name: str,
    offset: int = 0,
    limit: int = 30,
    scene: str = "auto",
    root: str | Path | None = None,
) -> dict[str, Any]:
    base = get_project_root(root)
    path = _inbox_file(file_name, base)
    units = parse_document(path)
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), 200))
    chosen_scene = scene if scene in {"story", "skill", "ui"} else ""
    if not chosen_scene:
        chosen_scene = scene_from_name(path.name) or detect_scene(
            "\n".join(str(unit.get("source") or "") for unit in units), path.name
        )
    matcher = Matcher.load(base)
    saved = next(
        (doc for doc in list_translations(base)["documents"] if doc.get("doc_name") == path.stem),
        {},
    )
    saved_by_id = {str(unit.get("unit_id")): unit for unit in saved.get("units") or []}
    sliced: list[dict[str, Any]] = []
    for unit in units[offset : offset + limit]:
        matched = matcher.match(str(unit.get("source") or ""))
        item = dict(unit)
        item["matches"] = matched
        item["constraints"] = matcher.format_constraints(matched)
        existing = saved_by_id.get(str(unit.get("unit_id")))
        item["saved_translation"] = existing.get("translation", "") if existing else ""
        sliced.append(item)
    return {
        "ok": True,
        "file_name": path.name,
        "doc_name": path.stem,
        "scene": chosen_scene,
        "offset": offset,
        "limit": limit,
        "total": len(units),
        "units": sliced,
        "style_guide": style_get_style_guide(chosen_scene, root=base),
    }


def match_terms(text: str, root: str | Path | None = None) -> dict[str, Any]:
    matcher = Matcher.load(root)
    matched = matcher.match(text)
    return {
        "ok": True,
        "matches": matched,
        "constraints": matcher.format_constraints(matched),
        "category_counts": matcher.matched_category_counts(text),
    }


def _character_payload(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "canonical": item.get("canonical"),
        "target": item.get("target"),
        "aliases": item.get("aliases") or [],
        "translation_note": item.get("translation_note", ""),
        "status": item.get("status", "approved"),
    }


def lookup_character(query: str, root: str | Path | None = None) -> dict[str, Any]:
    needle = str(query or "").strip().casefold()
    if not needle:
        return {"ok": True, "found": False, "character": None, "characters": []}
    characters = load_release(root)["characters"]
    exact: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []
    for item in characters:
        values = [str(item.get("canonical") or ""), str(item.get("target") or "")]
        values.extend(str(alias.get("src") or "") for alias in item.get("aliases") or [])
        values.extend(str(alias.get("target") or "") for alias in item.get("aliases") or [])
        folded = [value.casefold() for value in values if value]
        if needle in folded:
            exact.append(item)
        elif any(needle in value for value in folded):
            partial.append(item)
    result = exact or partial
    return {
        "ok": True,
        "found": bool(result),
        "characters": [_character_payload(item) for item in result[:20]],
        "character": _character_payload(result[0]) if result else None,
    }


def lookup_term(query: str, domain: str = "", root: str | Path | None = None) -> dict[str, Any]:
    needle = str(query or "").strip().casefold()
    terms = load_release(root)["terms"]
    if domain:
        terms = [item for item in terms if item.get("domain") == domain]
    if not needle:
        result = terms[:50]
    else:
        exact = [
            item
            for item in terms
            if needle
            in {str(item.get("src") or "").casefold(), str(item.get("target") or "").casefold()}
        ]
        partial = [
            item
            for item in terms
            if needle in str(item.get("src") or "").casefold()
            or needle in str(item.get("target") or "").casefold()
            or needle in str(item.get("translation_note") or "").casefold()
        ]
        result = exact or partial
    return {"ok": True, "terms": result[:50], "count": len(result)}


def get_style_guide(scene: str = "all", root: str | Path | None = None) -> dict[str, Any]:
    return {"ok": True, "scene": scene, "style_guide": style_get_style_guide(scene, root=root)}


def check_translation(
    source: str,
    translation: str,
    scene: str = "all",
    root: str | Path | None = None,
) -> dict[str, Any]:
    matcher = Matcher.load(root)
    result = qa_check_translation(source, translation, matcher, scene=scene)
    return {"ok": True, **result}


def save_translation(
    doc_name: str,
    units: list[dict[str, Any]],
    scene: str = "auto",
    source_file: str = "",
    mode: str = "append",
    task_id: str = "",
    root: str | Path | None = None,
) -> dict[str, Any]:
    chosen_scene = scene
    if scene not in {"story", "skill", "ui"}:
        source_text = "\n".join(str(unit.get("source") or "") for unit in units)
        chosen_scene = scene_from_name(source_file) or detect_scene(source_text, source_file)
    result = store_save_translation(
        doc_name=doc_name,
        units=units,
        scene=chosen_scene,
        source_file=source_file,
        mode=mode,
        task_id=task_id,
        root=root,
    )
    return {"ok": True, "scene": chosen_scene, **result}


def list_translation_docs(root: str | Path | None = None) -> dict[str, Any]:
    return list_translations(root)


def get_translation(doc_name: str, root: str | Path | None = None) -> dict[str, Any]:
    return {"ok": True, **load_translation_view(doc_name, root)}


def save_translation_edits(
    doc_name: str,
    updates: list[dict[str, Any]] | None = None,
    confirm_scope: str = "",
    confirm_unit_ids: list[str] | None = None,
    group_id: str = "",
    root: str | Path | None = None,
) -> dict[str, Any]:
    return store_save_translation_edits(
        doc_name,
        updates or [],
        confirm_scope=confirm_scope,
        confirm_unit_ids=confirm_unit_ids or [],
        group_id=group_id,
        root=root,
    )


def export_doc(doc_name: str, fmt: str = "txt", root: str | Path | None = None) -> dict[str, Any]:
    return export_translation(doc_name, fmt=fmt, root=root)


def init_translate_task(**kwargs: Any) -> dict[str, Any]:
    return tasks.init_translate_task(**kwargs)


def next_translate_step(task_id: str, root: str | None = None) -> dict[str, Any]:
    return tasks.next_translate_step(task_id, root)


def submit_profile_step(
    task_id: str, profile: Any, raw_response: str = "", root: str | None = None
) -> dict[str, Any]:
    return tasks.submit_profile_step(task_id, profile, raw_response=raw_response, root=root)


def submit_translate_step(
    task_id: str,
    units: Any,
    force: bool = False,
    raw_response: str = "",
    root: str | None = None,
) -> dict[str, Any]:
    return tasks.submit_translate_step(
        task_id, units, force=force, raw_response=raw_response, root=root
    )


def submit_audit_step(
    task_id: str, issues: Any, raw_response: str = "", root: str | None = None
) -> dict[str, Any]:
    return tasks.submit_audit_step(task_id, issues, raw_response=raw_response, root=root)


def list_translate_tasks(root: str | None = None) -> dict[str, Any]:
    return tasks.list_translate_tasks(root)


def get_translate_task(task_id: str, root: str | None = None) -> dict[str, Any]:
    return tasks.get_translate_task(task_id, root)


def delete_task(task_id: str, root: str | None = None) -> dict[str, Any]:
    return tasks.delete_task(task_id, root)


def _import_terms(**kwargs: Any) -> dict[str, Any]:
    return importer.import_terms(**kwargs)


def _list_inbox_files(root: str | None = None) -> dict[str, Any]:
    return importer.list_inbox_files(root)


def _upload_inbox_files(
    target: str, files: Any, overwrite: bool = False, root: str | None = None
) -> dict[str, Any]:
    return importer.upload_inbox_files(target, files, overwrite=overwrite, root=root)


def _list_prompts(root: str | None = None) -> dict[str, Any]:
    return list_prompts(root)


def _get_prompt(key: str, root: str | None = None) -> dict[str, Any]:
    return {"ok": True, "key": key, "meta": get_prompt_meta(key), "text": read_prompt(key, root)}


def _validate_prompt(key: str, text: str | None = None, root: str | None = None) -> dict[str, Any]:
    return validate_prompt(key, text, root)


def _save_prompt(key: str, text: str, root: str | None = None) -> dict[str, Any]:
    return save_prompt(key, text, root)


def _last_injections(limit: int = 8, route: str = "", root: str | None = None) -> dict[str, Any]:
    return load_last_injections(root, limit=limit, route=route)


def _data_counts(root: str | None = None) -> dict[str, Any]:
    return data_counts(root)


TOOL_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "list_inbox": list_inbox,
    "prepare_translation": prepare_translation,
    "match_terms": match_terms,
    "lookup_character": lookup_character,
    "lookup_term": lookup_term,
    "get_style_guide": get_style_guide,
    "check_translation": check_translation,
    "save_translation": save_translation,
    "init_translate_task": init_translate_task,
    "next_translate_step": next_translate_step,
    "submit_profile_step": submit_profile_step,
    "submit_translate_step": submit_translate_step,
    "submit_audit_step": submit_audit_step,
    "get_translate_task": get_translate_task,
    "list_translate_tasks": list_translate_tasks,
}

# 这些工具会写任务 JSON、翻译产物或 revision，必须跨进程串行化。
_WRITE_TOOLS = {
    "save_translation",
    "init_translate_task",
    "next_translate_step",
    "submit_profile_step",
    "submit_translate_step",
    "submit_audit_step",
}


def _dispatch(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        raise ValueError(f"未知工具：{name}")
    if name in _WRITE_TOOLS:
        with mcp_write_lock(arguments.get("root")):
            return handler(**arguments)
    return handler(**arguments)


server = Server("cf-translate-mcp")
mcp = server


@server.list_tools()
async def _list_tools() -> list[types.Tool]:
    return [types.Tool(**spec) for spec in TOOL_SPECS]


@server.call_tool()
async def _call_tool(name: str, arguments: dict[str, Any]) -> list[types.TextContent]:
    result = _dispatch(name, arguments)
    return [types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]


async def _serve() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


def main() -> None:
    anyio.run(_serve)


if __name__ == "__main__":
    main()
