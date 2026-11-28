"""cf-translate-mcp：正文翻译任务纯状态机（仅 4 个工具）。

对外只暴露一条主线：

``list_translate_tasks`` / ``init_translate_task`` / ``next_translate_step`` / ``submit_translate_step``

``submit_translate_step`` 是两阶段统一提交入口：按任务当前 ``status`` 自动路由到
``profiling``（整体分析）或 ``translating``（分组译文）。
草稿审定、翻译词库发布、手动导入与 Git 同步完全归属 Web 管理台，不通过 MCP 暴露。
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
    无更新时保持返回结构不变。检查结果有缓存，且失败不影响主流程。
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


def _any_payload() -> dict[str, Any]:
    return {
        "oneOf": [
            {"type": "string"},
            {"type": "array", "items": {"type": "object"}},
            {"type": "object"},
        ]
    }


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "list_translate_tasks",
        "description": "列出翻译任务：默认最多 10 条，附带完成 / 未完成总数；每次调用都按最新状态重新统计。",
        "inputSchema": {
            "type": "object",
            "properties": {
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
        "name": "init_translate_task",
        "description": "初始化正文翻译任务：**一个文件一个任务**，各自独立分析、独立翻译互不干扰。切分保护、按文件分块与已批准术语命中报告；传多个文件时返回 tasks / task_ids 列表。",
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
                "target_units": {"type": "integer", "default": 40},
                "target_chars": {"type": "integer", "default": 2500},
                "max_chars": {"type": "integer", "default": 3500},
                "task_name": {"type": "string", "default": ""},
                "output_report": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "next_translate_step",
        "description": "取当前阶段任务：先返回该文件的整体分析（profile），全部分析完再返回各组待译单元（translate）。多代理并发时传入不同的 agent_id。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "agent_id": {"type": "string", "default": ""},
                "claim_ttl_seconds": {"type": "integer", "default": 900},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_translate_step",
        "description": "两阶段统一提交入口：按任务当前状态自动路由。profiling 阶段必须传 profile，translating 阶段必须传 units（QA 硬伤可 force）；阶段与参数不匹配时直接报错，不做兜底推断。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "profile": _any_payload(),
                "units": _any_payload(),
                "force": {"type": "boolean", "default": False},
                "raw_response": {"type": "string", "default": ""},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
]


# ---------------------------------------------------------------- 出口裁剪
#
# 提示词已经把术语、文风、档案、输出契约、待译原文都拼进 ``prompt`` 了，
# 返回值里再给一份属于重复传输：LLM 客户端只读 prompt，这些字段它不会看。
# 绝对路径同样不适合外发——换台机器就不存在了。

_INIT_DROP = {
    "snapshot",
    "report_files",
    "kind",
    "translation_doc",
    # progress 的 12 个键里有 5 个是顶层副本，其余是管理台用的统计，
    # MCP 客户端只看 status 与 task_id。
    "progress",
    "match_summary",
    "group_count",
    "unit_count",
    "document_profile_enabled",
}

# next_*_step 只回 task_id + phase + prompt（+ group 标识）：原文、术语、
# 档案、输出契约、unit_id 全在 prompt 里。group 只留标识，供多代理核对分工。
_STEP_KEEP = {"task_id", "phase", "prompt"}
# 没有可领取的活时不会有 prompt，此时状态本身才是唯一信息。
_STEP_STATUS_KEEP = {"task_id", "status", "phase", "retry_after", "message"}


def _slim_init(payload: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in payload.items() if k not in _INIT_DROP}
    rows = out.get("tasks")
    if isinstance(rows, list):
        trimmed = [
            {k: v for k, v in row.items() if k not in _INIT_DROP and k != "ok"}
            if isinstance(row, dict)
            else row
            for row in rows
        ]
        # 单文件时 tasks[0] 与顶层字段逐项重复，只保留 task_ids。
        if len(trimmed) <= 1:
            out.pop("tasks", None)
        else:
            out["tasks"] = trimmed
    return out


def _slim_step(payload: dict[str, Any]) -> dict[str, Any]:
    """有活可领时只给 task_id + phase + prompt（+ group 标识）；无活时给状态。

    原文、术语、档案、输出契约、``unit_id`` 全部已拼进 ``prompt``：
    原文段是 ``[1] ジェリー`` 形式，输出契约要求模型原样回填该编号，
    所以 ``units`` 不必再单独返回。``group`` 只留 ``group_id``，
    多代理并发时靠它核对各自领到的组。
    """
    if not payload.get("prompt"):
        return {k: v for k, v in payload.items() if k in _STEP_STATUS_KEEP}
    out = {k: v for k, v in payload.items() if k in _STEP_KEEP}
    group = payload.get("group")
    if isinstance(group, dict) and group.get("group_id"):
        out["group"] = {"group_id": group["group_id"]}
    return out


_SUBMIT_DROP = {
    # 管理台用的统计字段；客户端只看 status / next。
    "progress",
    "revision",
    "translation_doc",
    "group_id",
    "profile_index",
    "characters",
    "relations",
}


def _slim_submit(payload: dict[str, Any]) -> dict[str, Any]:
    """提交结果只回状态与失败明细。

    ``qa`` 逐句返回时 40 句要 5600+ 字符，而客户端只需知道哪几句没过。
    全通过时压成 ``{"qa_passed": 40, "qa_failed": []}``。
    """
    out = {k: v for k, v in payload.items() if k not in _SUBMIT_DROP}

    qa = out.pop("qa", None)
    if isinstance(qa, list):
        rows = [item for item in qa if isinstance(item, dict)]
        failed = [item for item in rows if item.get("passed") is False]
        out["qa_passed"] = len(rows) - len(failed)
        if failed:
            out["qa_failed"] = failed

    summary = out.get("translation_summary")
    if isinstance(summary, dict):
        out["translation_summary"] = {
            key: summary.get(key)
            for key in ("qa_passed_count", "qa_warning_count", "qa_pass_rate")
            if key in summary
        }
    return out


# ---------------------------------------------------------------- 状态机工具


_LIST_DROP = {"report_files", "kind"}
_LIST_LIMIT_DEFAULT = 10
_LIST_LIMIT_MAX = 100


def list_translate_tasks(root: str | None = None, limit: int = _LIST_LIMIT_DEFAULT) -> dict[str, Any]:
    """列出翻译任务：最多返回 ``limit`` 条，并给出完成 / 未完成总数。

    每次都从 ``data/tasks/`` 重新读取，计数与列表自动反映最新状态。
    """
    data = tasks.list_translate_tasks(root)
    rows = [row for row in data.get("tasks") or [] if isinstance(row, dict)]
    completed = sum(1 for row in rows if row.get("status") == "completed")
    try:
        capped = max(1, min(int(limit), _LIST_LIMIT_MAX))
    except (TypeError, ValueError):
        capped = _LIST_LIMIT_DEFAULT
    shown = [
        {k: v for k, v in row.items() if k not in _LIST_DROP}
        for row in rows[:capped]
    ]
    return _with_upstream_note(
        {
            "tasks": shown,
            "returned": len(shown),
            "total": len(rows),
            "completed": completed,
            "pending": len(rows) - completed,
        },
        root,
    )


def init_translate_task(
    source_files: list[str] | str | None = None,
    target_units: int = 40,
    target_chars: int = 2500,
    max_chars: int = 3500,
    task_name: str = "",
    output_report: bool = True,
    root: str | None = None,
) -> dict[str, Any]:
    return _with_upstream_note(
        _slim_init(
            tasks.init_translate_task(
                source_files=source_files,
                root=root,
                target_units=target_units,
                target_chars=target_chars,
                max_chars=max_chars,
                task_name=task_name,
                output_report=output_report,
            )
        ),
        root,
    )


def next_translate_step(
    task_id: str,
    root: str | None = None,
    agent_id: str = "",
    claim_ttl_seconds: int = 900,
) -> dict[str, Any]:
    return _with_upstream_note(
        _slim_step(
            tasks.next_translate_step(
                task_id,
                root,
                agent_id=agent_id,
                claim_ttl_seconds=claim_ttl_seconds,
            )
        ),
        root,
    )


def submit_translate_step(
    task_id: str,
    units: Any = None,
    *,
    profile: Any = None,
    force: bool = False,
    raw_response: str = "",
    root: str | None = None,
) -> dict[str, Any]:
    """两阶段统一提交：按任务当前 status 严格路由到 profile / translate。

    阶段与参数必须对应：``profiling`` 只认 ``profile``，``translating`` 只认
    ``units``。传错字段直接报错并指出当前阶段，不做任何兜底推断。
    """
    state = tasks.get_translate_task(task_id, root)
    status = str(state.get("status") or "")

    if status == "profiling":
        # 先判错配再判缺失：只传了 units 时，说「传错字段」比说「缺 profile」更有用。
        if profile is None:
            if units is not None:
                raise ValueError(
                    "当前为 profiling 阶段，不接受 units；请改传 profile"
                    "（story_theme / narrative_focus / characters / relations）"
                )
            raise ValueError(
                "当前为 profiling 阶段，必须传 profile"
                "（story_theme / narrative_focus / characters / relations）"
            )
        if units is not None:
            raise ValueError(
                "当前为 profiling 阶段，不接受 units；请改传 profile"
                "（story_theme / narrative_focus / characters / relations）"
            )
        result = tasks.submit_profile_step(
            task_id, profile, raw_response=raw_response, root=root
        )
        return _with_upstream_note(_slim_submit({**result, "phase": "profile"}), root)

    if status == "translating":
        if units is None:
            if profile is not None:
                raise ValueError(
                    "当前为 translating 阶段，不接受 profile；"
                    "请改传 units（每项含 unit_id 与 translation）"
                )
            raise ValueError(
                "当前为 translating 阶段，必须传 units（每项含 unit_id 与 translation）"
            )
        if profile is not None:
            raise ValueError(
                "当前为 translating 阶段，不接受 profile；"
                "请改传 units（每项含 unit_id 与 translation）"
            )
        result = tasks.submit_translate_step(
            task_id, units, force=force, raw_response=raw_response, root=root
        )
        return _with_upstream_note(_slim_submit({**result, "phase": "translate"}), root)

    if status == "completed":
        raise ValueError("任务已完成，无需继续提交")

    raise ValueError(f"当前状态 {status} 不接受提交")


TOOL_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "list_translate_tasks": list_translate_tasks,
    "init_translate_task": init_translate_task,
    "next_translate_step": next_translate_step,
    "submit_translate_step": submit_translate_step,
}

# 这几个工具会写任务 JSON、翻译产物或 revision，必须跨进程串行化。
_WRITE_TOOLS = {
    "init_translate_task",
    "next_translate_step",
    "submit_translate_step",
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
