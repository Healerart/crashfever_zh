"""cf-extract-mcp：术语提炼任务纯状态机（仅 4 个工具）。

对外只暴露一条主线：

``list_extract_tasks`` / ``init_extract_task`` / ``next_extract_step`` / ``submit_extract_step``

草稿审定、翻译词库发布、手动导入与 Git 同步完全归属 Web 管理台，不通过 MCP 暴露，
因此 AI 客户端无法绕过人工审核直接修改 staging 状态或写入 ``data/release/``。
"""

from __future__ import annotations

import anyio
import json
from typing import Any, Callable

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from . import git_sync, tasks
from .locks import mcp_write_lock


def _with_upstream_note(payload: dict[str, Any], root: str | None = None) -> dict[str, Any]:
    """给 MCP 返回结果附加一次上游变更检查。

    只在有更新时插入 ``upstream`` 字段与 ``upstream_reminder``，
    无更新时保持返回结构不变，避免污染正常输出。检查结果有缓存，
    高频调用不会反复打网络；网络不可用也不影响主流程。
    """
    try:
        check = git_sync.check_upstream(root)
    except Exception:  # 检查失败绝不能影响工具本身
        return payload
    if not isinstance(payload, dict) or not check.get("has_update"):
        return payload
    enriched = dict(payload)
    enriched["upstream"] = {
        "behind": check.get("behind", 0),
        "affects_glossary": bool(check.get("affects_glossary")),
        "critical_files": check.get("critical_files") or [],
    }
    enriched["upstream_reminder"] = check.get("reminder", "")
    return enriched


_ITEMS_SCHEMA = {
    "oneOf": [
        {"type": "array", "items": {"type": "object"}},
        {"type": "string"},
    ]
}


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "list_extract_tasks",
        "description": "列出提炼任务：默认最多 10 条，附带完成 / 未完成总数；每次调用都按最新状态重新统计。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "default": "",
                    "description": "只列出指定状态的任务（如 in_progress / completed），不影响总数统计",
                },
                "limit": {
                    "type": "integer",
                    "default": 10,
                    "description": "最多返回条数，上限 100",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "init_extract_task",
        "description": "初始化术语提炼任务：**一个文件一个任务**，传目录会展开成目录内每个文件各建一个任务；返回 task_id 或 task_ids。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_files": {
                    "oneOf": [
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
        "description": "领取下一个待提炼切块：最小返回 prompt 与 claim_token；无待领切块时仅返回 status。claim_token 即领取凭证，提交时回传即可核对归属。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "agent_id": {
                    "type": "string",
                    "default": "",
                    "description": "可选调试标识；归属核对以 claim_token 为准。",
                },
                "claim_ttl_seconds": {"type": "integer", "default": 900},
                "claim_token": {"type": "string", "default": ""},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_extract_step",
        "description": "提交当前切块候选；回传 claim_token 完成归属核对并推进任务；最小返回 status（in_progress / completed）。",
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
]


# ---------------------------------------------------------------- 状态机工具
# 模块级函数：MCP 分发、UI、脚本与单测都直接调用这一层，语义完全等价于底层 tasks。


def list_extract_tasks(
    root: str | None = None,
    status: str = "",
    limit: int = 10,
) -> dict[str, Any]:
    """列出提炼任务：最多 ``limit`` 条，附带完成 / 未完成总数。"""
    result = _compact_list_extract_tasks(
        tasks.list_extract_tasks(root), status, limit=limit
    )
    return _with_upstream_note(result, root)


def init_extract_task(
    source_files: list[str] | str | None = None,
    max_chunk_chars: int = 3000,
    recursive: bool = True,
    task_name: str = "",
    output_report: bool = True,
    root: str | None = None,
) -> dict[str, Any]:
    result = tasks.init_extract_task(
        source_files=source_files,
        max_chunk_chars=max_chunk_chars,
        root=root,
        recursive=recursive,
        task_name=task_name,
        output_report=output_report,
    )
    return _with_upstream_note(result, root)


def next_extract_step(
    task_id: str,
    root: str | None = None,
    agent_id: str = "",
    claim_ttl_seconds: int = 900,
    claim_token: str = "",
) -> dict[str, Any]:
    result = tasks.next_extract_step(
        task_id,
        root=root,
        agent_id=agent_id,
        claim_ttl_seconds=claim_ttl_seconds,
        claim_token=claim_token,
    )
    return _with_upstream_note(result, root)


def submit_extract_step(
    task_id: str,
    items: Any,
    raw_response: str = "",
    force: bool = False,
    root: str | None = None,
    claim_token: str = "",
) -> dict[str, Any]:
    result = tasks.submit_extract_step(
        task_id,
        items,
        raw_response=raw_response,
        force=force,
        root=root,
        claim_token=claim_token,
    )
    return _with_upstream_note(result, root)


TOOL_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "list_extract_tasks": list_extract_tasks,
    "init_extract_task": init_extract_task,
    "next_extract_step": next_extract_step,
    "submit_extract_step": submit_extract_step,
}

# 这几个工具会写任务 JSON，必须跨进程串行化。
_WRITE_TOOLS = {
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


def _compact_extract_step_result(result: dict[str, Any]) -> dict[str, Any]:
    """有切块时只给 task_id + prompt + claim_token；无活时给 status。

    切块原文、参考词库、输出契约全部已拼进 ``prompt``。
    """
    if "prompt" in result:
        return {
            "task_id": result.get("task_id", ""),
            "prompt": result["prompt"],
            "claim_token": result.get("claim_token", ""),
        }
    return {"status": result.get("status", "waiting")}


def _compact_init_extract_task(result: dict[str, Any]) -> dict[str, Any]:
    """初始化后给任务清单：单文件给 task_id，多文件给 task_ids。

    一个源文件一个任务，客户端拿到 id 列表后逐个推进即可。
    """
    ids = list(result.get("task_ids") or [])
    out: dict[str, Any] = {
        "task_count": int(result.get("task_count") or len(ids) or 1),
    }
    if len(ids) <= 1:
        out["task_id"] = result.get("task_id") or (ids[0] if ids else "")
    else:
        out["task_ids"] = ids
    return out


def _compact_submit_extract_step(result: dict[str, Any]) -> dict[str, Any]:
    """提交后只回状态与被拒条目，客户端据此决定继续还是重提。"""
    out: dict[str, Any] = {
        "task_id": result.get("task_id", ""),
        "status": result.get("status", ""),
    }
    rejected = result.get("rejected_items") or []
    if rejected:
        out["rejected"] = result.get("rejected", len(rejected))
        out["rejected_items"] = rejected
    return out


def _compact_list_extract_tasks(
    result: dict[str, Any],
    status: str = "",
    limit: int = 10,
) -> dict[str, Any]:
    """MCP 对外列表：最多 ``limit`` 条，并给出完成 / 未完成总数。

    默认不过滤状态（已完成也要计数），``status`` 只影响列表内容，不影响计数。
    """
    rows = [row for row in result.get("tasks") or [] if isinstance(row, dict)]
    completed = sum(1 for row in rows if row.get("status") == "completed")
    pending = len(rows) - completed

    wanted = str(status or "").strip()
    picked = [row for row in rows if row.get("status") == wanted] if wanted else rows
    try:
        capped = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        capped = 10
    picked = picked[:capped]

    tasks_out: list[dict[str, Any]] = []
    for row in picked:
        progress = row.get("progress") or {}
        tasks_out.append(
            {
                "task_id": row.get("task_id", ""),
                "status": row.get("status", ""),
                "task_name": row.get("task_name", ""),
                "remaining": progress.get("remaining", 0),
                "percent": progress.get("percent", 0),
            }
        )
    return {
        "tasks": tasks_out,
        "returned": len(tasks_out),
        "total": len(rows),
        "completed": completed,
        "pending": pending,
    }


server = Server("cf-extract-mcp")
mcp = server


@server.list_tools()
async def _list_tools() -> list[types.Tool]:
    return [types.Tool(**spec) for spec in TOOL_SPECS]


@server.call_tool()
async def _call_tool(name: str, arguments: dict[str, Any]) -> list[types.TextContent]:
    dispatch_args = dict(arguments)
    status_filter = ""
    limit = 10
    if name == "list_extract_tasks":
        status_filter = str(dispatch_args.pop("status", "") or "")
        try:
            limit = int(dispatch_args.pop("limit", 10))
        except (TypeError, ValueError):
            limit = 10
    result = _dispatch(name, dispatch_args)
    if name == "init_extract_task":
        result = _compact_init_extract_task(result)
    elif name == "next_extract_step":
        result = _compact_extract_step_result(result)
    elif name == "submit_extract_step":
        result = _compact_submit_extract_step(result)
    elif name == "list_extract_tasks":
        result = _compact_list_extract_tasks(result, status_filter, limit=limit)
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
