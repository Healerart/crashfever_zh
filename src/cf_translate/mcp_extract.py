"""cf-extract-mcp：术语提炼任务状态机、零散候选提交、草稿审核与发布。

对外工具分两层：

- 任务状态机：``init_extract_task`` / ``next_extract_step`` / ``submit_extract_step`` /
  ``get_extract_task`` / ``list_extract_tasks``，供 AI 客户端按 task_id 逐块推进；
- 零散工具：``prepare_extraction`` / ``submit_candidates`` / ``list_staging`` /
  ``update_staging`` / ``publish_release``，用于无任务预览与词库维护。
"""

from __future__ import annotations

import anyio
import json
from pathlib import Path
from typing import Any, Callable

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from . import tasks
from .extractor import candidates_from_payload, normalize_extracted_items, prepare_extraction_payload
from .locks import mcp_write_lock
from .store import (
    append_candidates as store_append_candidates,
    list_staging as store_list_staging,
    publish_release as store_publish_release,
    update_candidates,
)


_ITEMS_SCHEMA = {
    "anyOf": [
        {"type": "array", "items": {"type": "object"}},
        {"type": "string"},
    ]
}


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "prepare_extraction",
        "description": "零任务预览：扫描 input/to_extract 或指定文件，返回切块、命中参考词与提炼提示词。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_path": {"type": "string", "default": ""},
                "max_chunk_chars": {"type": "integer", "default": 3000},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_candidates",
        "description": "提交极简 5 字段候选（src/tgt/category/可选 related_characters、ambiguous_reason），程序自动从原文块抓 contexts 并过噪音门禁后增量入 staging。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "items": _ITEMS_SCHEMA,
                "doc_name": {"type": "string", "default": ""},
                "chunk_text": {"type": "string", "default": ""},
                "apply_noise": {"type": "boolean", "default": True},
            },
            "required": ["items"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_staging",
        "description": "查询草稿列表、状态计数与分类计数。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "default": ""},
                "category": {"type": "string", "default": ""},
                "keyword": {"type": "string", "default": ""},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "update_staging",
        "description": "更新草稿译名/分类/关联角色/多义/翻译备注/状态。",
        "inputSchema": {
            "type": "object",
            "properties": {"updates": {"type": "array", "items": {"type": "object"}}},
            "required": ["updates"],
            "additionalProperties": False,
        },
    },
    {
        "name": "publish_release",
        "description": "把 approved 草稿增量合入 data/release/，自动递增版本并更新 manifest。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bump": {"type": "string", "enum": ["major", "minor", "patch"], "default": "patch"}
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "init_extract_task",
        "description": "初始化术语提炼任务：清洗、均衡切块、双层词库命中报告，返回 task_id。",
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
                "max_chunk_chars": {"type": "integer", "default": 3000},
                "recursive": {"type": "boolean", "default": True},
                "task_name": {"type": "string", "default": ""},
                "output_report": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "next_extract_step",
        "description": "领取下一个待提炼切块：返回 chunk 与 claim_token；多代理并发时必须传不同的 agent_id，提交时回传 claim_token。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "agent_id": {"type": "string", "default": ""},
                "claim_ttl_seconds": {"type": "integer", "default": 900},
                "claim_token": {"type": "string", "default": ""},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_extract_step",
        "description": "提交当前切块的极简候选；必须回传 next_extract_step 返回的 claim_token（单代理也建议传），随后推进到下一块。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "items": _ITEMS_SCHEMA,
                "raw_response": {"type": "string", "default": ""},
                "force": {"type": "boolean", "default": False},
                "claim_token": {"type": "string", "default": ""},
            },
            "required": ["task_id", "items"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_extract_task",
        "description": "读取提炼任务详情、切块状态与进度。",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_extract_tasks",
        "description": "列出全部术语提炼任务及进度。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]


# ---------------------------------------------------------------- 任务状态机
# 模块级函数：UI / 脚本 / 单测可直接调用，同时注册为 MCP 任务状态机工具。


def init_extract_task(
    source_files: list[str] | str | None = None,
    max_chunk_chars: int = 3000,
    recursive: bool = True,
    task_name: str = "",
    output_report: bool = True,
    root: str | None = None,
) -> dict[str, Any]:
    return tasks.init_extract_task(
        source_files=source_files,
        max_chunk_chars=max_chunk_chars,
        root=root,
        recursive=recursive,
        task_name=task_name,
        output_report=output_report,
    )


def next_extract_step(
    task_id: str,
    root: str | None = None,
    agent_id: str = "",
    claim_ttl_seconds: int = 900,
    claim_token: str = "",
) -> dict[str, Any]:
    return tasks.next_extract_step(
        task_id,
        root=root,
        agent_id=agent_id,
        claim_ttl_seconds=claim_ttl_seconds,
        claim_token=claim_token,
    )


def submit_extract_step(
    task_id: str,
    items: Any,
    raw_response: str = "",
    force: bool = False,
    root: str | None = None,
    claim_token: str = "",
) -> dict[str, Any]:
    return tasks.submit_extract_step(
        task_id,
        items,
        raw_response=raw_response,
        force=force,
        root=root,
        claim_token=claim_token,
    )


def list_extract_tasks(root: str | None = None) -> dict[str, Any]:
    return tasks.list_extract_tasks(root)


def get_extract_task(task_id: str, root: str | None = None) -> dict[str, Any]:
    return tasks.get_extract_task(task_id, root)


def delete_task(task_id: str, root: str | None = None) -> dict[str, Any]:
    return tasks.delete_task(task_id, root)


# ---------------------------------------------------------------- 正式工具


def prepare_extraction(
    source_path: str = "",
    max_chunk_chars: int = 3000,
    root: str | None = None,
) -> dict[str, Any]:
    return prepare_extraction_payload(
        source_path=source_path, max_chunk_chars=max_chunk_chars, root=root
    )


def submit_candidates(
    items: Any,
    doc_name: str = "",
    chunk_text: str = "",
    apply_noise: bool = True,
    root: str | None = None,
) -> dict[str, Any]:
    payload = json.loads(items) if isinstance(items, str) else items
    rows = candidates_from_payload(payload)
    normalized = normalize_extracted_items(
        rows, chunk_text=chunk_text, source_doc=doc_name
    )
    extra = {
        str(item.get("src"))
        for item in normalized
        if item.get("category") == "角色"
    }
    result = store_append_candidates(
        normalized,
        doc_name=doc_name,
        root=root,
        apply_noise=apply_noise,
        extra_characters=sorted(extra),
    )
    result["contexts_saved"] = sum(len(item.get("contexts") or []) for item in normalized)
    return result


def list_staging(
    status: str = "",
    category: str = "",
    keyword: str = "",
    root: str | Path | None = None,
) -> dict[str, Any]:
    return store_list_staging(
        status=status, category=category, keyword=keyword, root=root
    )


def update_staging(updates: Any, root: str | Path | None = None) -> dict[str, Any]:
    return update_candidates(updates, root)


def publish_release(bump: str = "patch", root: str | Path | None = None) -> dict[str, Any]:
    return store_publish_release(bump=bump, root=root)


TOOL_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "prepare_extraction": prepare_extraction,
    "submit_candidates": submit_candidates,
    "list_staging": list_staging,
    "update_staging": update_staging,
    "publish_release": publish_release,
    "init_extract_task": init_extract_task,
    "next_extract_step": next_extract_step,
    "submit_extract_step": submit_extract_step,
    "get_extract_task": get_extract_task,
    "list_extract_tasks": list_extract_tasks,
}

# 这些工具会写任务 JSON、staging 批次或 release，必须跨进程串行化。
_WRITE_TOOLS = {
    "submit_candidates",
    "update_staging",
    "publish_release",
    "init_extract_task",
    "next_extract_step",
    "submit_extract_step",
}


def _dispatch(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        raise ValueError(f"未知工具：{name}")
    if name in _WRITE_TOOLS:
        with mcp_write_lock(arguments.get("root")):
            return handler(**arguments)
    return handler(**arguments)


server = Server("cf-extract-mcp")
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