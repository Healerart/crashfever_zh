"""cf-translate-mcp：正文翻译任务状态机 + 快速翻译模式。

对外暴露一条主线：

``list_translate_tasks`` / ``init_translate_task`` / ``next_translate_step`` / ``submit_translate_step``

``submit_translate_step`` 是两阶段统一提交入口：按任务当前 ``status`` 自动路由到
``profiling``（整体分析）或 ``translating``（分组译文）。

另有 ``quick_translate``：不建任务、不落盘，直接传一段待译文本，
返回命中术语与拼装好的翻译提示词（走 ``translation_quick`` 提示词）。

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
from .grouping import GROUP_MAX_CHARS, GROUP_TARGET_CHARS, GROUP_TARGET_UNITS
from .locks import mcp_write_lock
from .watchdog import start_parent_watchdog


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
        "description": (
            "列出翻译任务，附带完成 / 未完成总数。"
            "任务多时用 task_id 精确查、keyword 按任务名或源文件名搜索。"
            "纯查询，不触发上游检查。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "default": 10,
                    "minimum": 1,
                    "maximum": 100,
                    "description": "本次最多返回几条，1~100。总数见返回的 total。",
                },
                "status": {
                    "type": "string",
                    "default": "",
                    "enum": ["", "profiling", "translating", "completed", "all"],
                    "description": (
                        "留空只看**未完成**任务（默认）；"
                        "completed 只看已完成；all 列出全部状态。"
                        "总数与 completed 计数始终按全库统计，不受此参数影响。"
                    ),
                },
                "keyword": {
                    "type": "string",
                    "default": "",
                    "description": (
                        "模糊搜索：同时匹配任务名与源文件路径，不区分大小写。"
                    ),
                },
                "task_id": {
                    "type": "string",
                    "default": "",
                    "description": "精确查单个任务，命中即只返回该条。优先级高于 keyword。",
                },
                "after": {
                    "type": "string",
                    "default": "",
                    "description": (
                        "分页游标：原样回传上一次返回的 next_cursor 即可取下一页。"
                        "留空表示从头开始；排序按 updated_at 倒序，游标定位不受"
                        "中间任务增删影响。"
                    ),
                },
                "include_claimed": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "默认隐藏**当前阶段已无空闲分块/分组**的任务：档案阶段只要被"
                        "领取就隐藏，翻译阶段要等剩余分组全部被领取才隐藏。传 true "
                        "可看全量；用 task_id 精确查询时不受此开关影响。"
                    ),
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "init_translate_task",
        "description": (
            "初始化正文翻译任务：**一个源文件一个任务**，多文件或目录会各建一个任务，"
            "任务间独立、可并行。服务端会自动把文件切成档案块（约 40000 字符/块，见 profile_chunks）"
            "和翻译组（按 target_units / target_chars / max_chars 切，且不跨档案块）。"
            "**不要手动切分源文件**：手动拆会变成多个任务、重复档案分析，跨块上下文也会断裂。"
            "建好后用 next_translate_step 先逐块完成 profile，再逐组翻译。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_files": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}},
                    ],
                    "default": "",
                    "description": (
                        "源文件路径或目录，相对 input/to_translate/。"
                        "可传单个字符串或字符串数组；传目录时为目录下每个文件各建一个任务。"
                        "留空则使用默认收件箱目录。文件名本身不要手工拆分。"
                    ),
                },
                "target_units": {
                    "type": "integer",
                    "default": GROUP_TARGET_UNITS,
                    "minimum": 1,
                    "description": (
                        "每组待译单元数的安全阀，仅防止极短句把一组塞进上千条。"
                        "默认 1000，正常文档不会由它触发。"
                    ),
                },
                "target_chars": {
                    "type": "integer",
                    "default": GROUP_TARGET_CHARS,
                    "minimum": 100,
                    "description": (
                        "每组的目标字符数，决定分组大小的主参数。默认 8000。"
                    ),
                },
                "max_chars": {
                    "type": "integer",
                    "default": GROUP_MAX_CHARS,
                    "minimum": 100,
                    "description": (
                        "单组字符数硬上限。超过会强制切组，防止单次请求过大。"
                        "默认 12000。"
                    ),
                },
                "task_name": {
                    "type": "string",
                    "default": "",
                    "description": "任务显示名，留空则用源文件名。仅影响列表展示。",
                },
                "output_report": {
                    "type": "boolean",
                    "default": True,
                    "description": "是否在 output/checkups/ 生成可读的翻译报告文件。",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "next_translate_step",
        "description": (
            "取当前阶段的待办：先返回该文件的整体分析任务（profiling），"
            "全部分析完成后才返回各组待译单元（translating）。"
            "服务端自动调度，无需调用方身份；返回的 claim_token 是提交凭证。"
            "档案阶段由同一 token 持有整段，续领时原样回传。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "目标翻译任务 ID。"},
                "claim_token": {
                    "type": "string",
                    "default": "",
                    "description": (
                        "续领凭证。首次领取留空；档案阶段继续领取下一块、或翻译阶段"
                        "继续处理已领到的那一组时，回传上次返回的 claim_token。"
                    ),
                },
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_translate_step",
        "description": (
            "两阶段统一提交入口，按任务当前状态自动路由。"
            "profiling 阶段必须传 profile（story_theme / narrative_focus / characters / relations）；"
            "translating 阶段必须传 units（每项含 unit_id 与 translation）。"
            "阶段与参数不匹配时直接报错，不做兜底推断。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "目标翻译任务 ID。"},
                "profile": {
                    **_any_payload(),
                    "description": (
                        "仅 profiling 阶段使用：整体分析结果，含 story_theme、"
                        "narrative_focus、characters、relations。"
                    ),
                },
                "units": {
                    **_any_payload(),
                    "description": (
                        "仅 translating 阶段使用：译文数组，每项含 unit_id 与 translation。"
                        "也接受模型原始输出的 JSON 字符串。"
                    ),
                },
                "force": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "等同 confirm=true（兼容旧客户端）：直接落盘，跳过待确认环节。"
                    ),
                },
                "confirm": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "确认落盘。首次提交命中 QA 会返回 status=qa_pending 且不写入；"
                        "按 qa_flagged 修正后，用同一 claim_token 带 confirm=true 重提该组。"
                    ),
                },
                "claim_token": {
                    "type": "string",
                    "description": (
                        "next_translate_step 返回的领取凭证，必填；用于定位并核对本次提交的分块/分组。"
                    ),
                },
                "raw_response": {
                    "type": "string",
                    "default": "",
                    "description": "模型原始输出，仅用于存档排查，不参与解析。",
                },
            },
            "required": ["task_id", "claim_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "quick_translate",
        "description": (
            "快速翻译模式：把一段完整文本直接交给模型，不建任务、不落盘、不切句，"
            "返回命中术语与拼装好的翻译提示词（含文风总纲、术语约束、完整原文）。"
            "译文按整段返回，不需要 claim_token，也没有提交环节。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "待翻译的日文原文，整段原样传入（保留换行与标记）。",
                },
            },
            "required": ["text"],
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
# profile_required / next_action / profile_chunks 必须保留：调用方要靠它们
# 判断「能不能直接翻」。剔掉的话客户端只能凭 status 猜，容易跳过提炼。

# next_*_step 只回 task_id + phase + prompt（+ group 标识）：原文、术语、
# 档案、输出契约、unit_id 全在 prompt 里。group 只留标识，供多代理核对分工。
_STEP_KEEP = {"task_id", "phase", "prompt", "claim_token", "claim_expires_at"}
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
    原文段是 ``[{unit_id, source}, …]`` 的 JSON 数组，输出契约要求原样回填 unit_id，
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
    """提交结果只回状态与问题明细。

    ``qa`` 逐句返回时 40 句要 5600+ 字符，而客户端只需知道哪几句有问题。
    两类问题分开报，不能只给数量：

    - ``qa_flagged``：命中硬性检查的句子，已写入并标 ``warning``，只提醒不阻止；
    - ``qa_warned``：软告警（severity=warn），同样已写入，需要人看一眼。

    只回 ``qa_warning_count`` 而不给内容时，客户端知道「有 1 条告警」
    却不知道是哪句、什么原因，等于没报。
    """
    out = {k: v for k, v in payload.items() if k not in _SUBMIT_DROP}

    qa = out.pop("qa", None)
    if isinstance(qa, list):
        rows = [item for item in qa if isinstance(item, dict)]
        flagged: list[dict[str, Any]] = []
        warned: list[dict[str, Any]] = []
        for item in rows:
            issues = item.get("warnings") or []
            soft = [w for w in issues if w.get("severity") != "error"]
            if item.get("passed") is False:
                flagged.append(item)
            elif soft:
                # 只留必要字段：句号、原文、译文、告警明细。
                warned.append(
                    {
                        "unit_id": item.get("unit_id"),
                        "source": item.get("source", ""),
                        "translation": item.get("translation", ""),
                        "warnings": soft,
                    }
                )
        out["qa_passed"] = len(rows) - len(flagged)
        if flagged:
            out["qa_flagged"] = flagged
        if warned:
            out["qa_warned"] = warned

    summary = out.get("translation_summary")
    if isinstance(summary, dict):
        out["translation_summary"] = {
            key: summary.get(key)
            for key in ("qa_passed_count", "qa_warning_count", "qa_pass_rate")
            if key in summary
        }
    return out


# ---------------------------------------------------------------- 状态机工具


_LIST_LIMIT_DEFAULT = 10
_LIST_LIMIT_MAX = 100

# MCP 列表只给「这个任务是哪个、做到哪了」。时间戳、命中统计、group/unit
# 计数都是管理台看的，模型读完不会用；progress 压到 percent + phase 两项。
_LIST_KEEP = (
    "task_id",
    "status",
    "document_name",
    "source_files",
    "group_count",
    "unit_count",
)


def _slim_list_row(row: dict[str, Any]) -> dict[str, Any]:
    """把翻译任务裁到 MCP 客户端真正会用到的字段。"""
    out = {key: row[key] for key in _LIST_KEEP if key in row}
    progress = row.get("progress") or {}
    out["progress"] = {
        "percent": progress.get("percent", 0),
        "phase": progress.get("phase", row.get("status", "")),
    }
    return out


def _translate_task_occupied(row: dict[str, Any]) -> bool:
    """任务当前阶段是否已无可发放单位。

    档案阶段严格串行：只要有一个分析块被领取，整条任务就不再发放；
    翻译阶段按组并行：剩余分组全部被领取才算占满。
    """
    progress = row.get("progress") or {}
    remaining = int(progress.get("remaining_steps") or 0)
    claimed = int(progress.get("claimed_steps") or 0)
    if remaining <= 0:
        return False
    if str(row.get("status") or "") == "profiling":
        return claimed >= 1
    return claimed >= remaining


def list_translate_tasks(
    root: str | None = None,
    limit: int = _LIST_LIMIT_DEFAULT,
    status: str = "",
    keyword: str = "",
    task_id: str = "",
    after: str = "",
    include_claimed: bool = False,
) -> dict[str, Any]:
    """列出翻译任务：最多返回 ``limit`` 条，并给出完成 / 未完成总数。

    每次都从 ``data/tasks/`` 重新读取，计数与列表自动反映最新状态。
    ``task_id`` 精确查单条，``keyword`` 按任务名 / 源文件名模糊搜索，
    ``status`` 按阶段过滤；三者都只影响列表内容，不影响总数统计。
    """
    data = tasks.list_translate_tasks(root)
    rows = [row for row in data.get("tasks") or [] if isinstance(row, dict)]
    completed = sum(1 for row in rows if row.get("status") == "completed")

    wanted = str(status or "").strip()
    if wanted == "all":
        picked = rows
    elif wanted:
        picked = [row for row in rows if row.get("status") == wanted]
    else:
        # 默认只看未完成：已完成任务不占列表位。
        picked = [row for row in rows if row.get("status") != "completed"]

    exact = str(task_id or "").strip()
    if exact:
        picked = [row for row in picked if str(row.get("task_id") or "") == exact]
    needle = str(keyword or "").strip().casefold()
    if needle:
        picked = [
            row
            for row in picked
            if needle in str(row.get("task_name") or "").casefold()
            or any(
                needle in str(name or "").casefold()
                for name in row.get("source_files") or []
            )
        ]

    exact_query = bool(str(task_id or "").strip())
    occupied_count = sum(1 for row in picked if _translate_task_occupied(row))
    matched_total = len(picked)
    if not include_claimed and not exact_query:
        picked = [row for row in picked if not _translate_task_occupied(row)]
    available = matched_total - occupied_count

    cursor = _parse_cursor(after)
    if cursor is not None:
        picked = [row for row in picked if _row_key(row) < cursor]
    try:
        capped = max(1, min(int(limit), _LIST_LIMIT_MAX))
    except (TypeError, ValueError):
        capped = _LIST_LIMIT_DEFAULT
    matched = matched_total
    page = picked[:capped]
    shown = [_slim_list_row(row) for row in page]
    # 纯查询不做上游检查：模型拿到列表后不会因此停下来拉取。
    return {
        "tasks": shown,
        "total": len(rows),
        "matched": matched,
        "available": available,
        "occupied": occupied_count,
        "completed": completed,
        "has_more": len(picked) > len(page),
        "next_cursor": _cursor_of(page[-1]) if page else "",
    }


def _row_key(row: dict[str, Any]) -> tuple[str, str]:
    return (
        str(row.get("updated_at") or ""),
        str(row.get("task_id") or ""),
    )


def _cursor_of(row: dict[str, Any]) -> str:
    return f"{row.get('updated_at') or ''}|{row.get('task_id') or ''}"


def _parse_cursor(value: str) -> tuple[str, str] | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    updated, _, task_id = raw.partition("|")
    return updated, task_id


def init_translate_task(
    source_files: list[str] | str | None = None,
    target_units: int = GROUP_TARGET_UNITS,
    target_chars: int = GROUP_TARGET_CHARS,
    max_chars: int = GROUP_MAX_CHARS,
    task_name: str = "",
    output_report: bool = True,
    root: str | None = None,
) -> dict[str, Any]:
    # 刚建任务，尚未消费词库，提醒没有意义。
    return _slim_init(
        tasks.init_translate_task(
            source_files=source_files,
            root=root,
            target_units=target_units,
            target_chars=target_chars,
            max_chars=max_chars,
            task_name=task_name,
            output_report=output_report,
        )
    )


def next_translate_step(
    task_id: str,
    root: str | None = None,
    claim_token: str = "",
) -> dict[str, Any]:
    return _with_upstream_note(
        _slim_step(
            tasks.next_translate_step(task_id, root, claim_token=claim_token)
        ),
        root,
    )


def submit_translate_step(
    task_id: str,
    units: Any = None,
    *,
    profile: Any = None,
    force: bool = False,
    confirm: bool = False,
    raw_response: str = "",
    root: str | None = None,
    claim_token: str = "",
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
            task_id,
            profile,
            raw_response=raw_response,
            root=root,
            claim_token=claim_token,
        )
        # 结果已提交，此时才告知词库过期已经来不及。
        return _slim_submit({**result, "phase": "profile"})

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
            task_id,
            units,
            force=force,
            confirm=confirm,
            raw_response=raw_response,
            root=root,
            claim_token=claim_token,
        )
        return _slim_submit({**result, "phase": "translate"})

    if status == "completed":
        raise ValueError("任务已完成，无需继续提交")

    raise ValueError(f"当前状态 {status} 不接受提交")


def quick_translate(
    text: str,
    root: str | None = None,
) -> dict[str, Any]:
    """快速翻译模式的 MCP 入口：只读，不占用写入锁。"""
    return tasks.quick_translate(text, root=root)


TOOL_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "list_translate_tasks": list_translate_tasks,
    "init_translate_task": init_translate_task,
    "next_translate_step": next_translate_step,
    "submit_translate_step": submit_translate_step,
    "quick_translate": quick_translate,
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


# ---------------------------------------------------------------- 请求处理


async def _on_list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
    return types.ListToolsResult(
        tools=[
            types.Tool(
                name=spec["name"],
                description=spec["description"],
                input_schema=spec["inputSchema"],
            )
            for spec in TOOL_SPECS
        ]
    )


def _error(message: str) -> types.CallToolResult:
    """业务错误按 MCP 约定返回 isError，而不是抛异常。"""
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=f"错误：{message}")],
        is_error=True,
    )


async def _on_call_tool(_ctx: Any, params: Any) -> types.CallToolResult:
    name = str(getattr(params, "name", "") or "")
    arguments = dict(getattr(params, "arguments", None) or {})
    dispatch_args = dict(arguments)
    status_filter = ""
    keyword_filter = ""
    task_id_filter = ""
    limit = _LIST_LIMIT_DEFAULT
    if name == "list_translate_tasks":
        status_filter = str(dispatch_args.pop("status", "") or "")
        keyword_filter = str(dispatch_args.pop("keyword", "") or "")
        task_id_filter = str(dispatch_args.pop("task_id", "") or "")
        try:
            limit = int(dispatch_args.pop("limit", _LIST_LIMIT_DEFAULT))
        except (TypeError, ValueError):
            limit = _LIST_LIMIT_DEFAULT
        # 过滤参数回填给 handler，避免读完再读一遍任务目录。
        dispatch_args.update(
            limit=limit,
            status=status_filter,
            keyword=keyword_filter,
            task_id=task_id_filter,
        )

    try:
        result = _dispatch(name, dispatch_args)
    except TypeError as exc:
        return _error(f"参数不匹配：{exc}")
    except (ValueError, FileNotFoundError, TimeoutError) as exc:
        return _error(str(exc))
    except Exception as exc:
        return _error(f"内部错误：{type(exc).__name__}: {exc}")

    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]
    )


SERVER_INSTRUCTIONS = """\
CrashFever 正文翻译状态机，四个工具串成一条主线：

1. list_translate_tasks  查任务（task_id 精确查 / keyword 模糊搜 / status 按阶段过滤）
2. init_translate_task   建任务，一个源文件一个任务
3. next_translate_step   取待办：先返回整体分析（profiling），再返回逐组待译单元（translating）
4. submit_translate_step 两阶段统一提交，按任务当前 status 严格路由

工作循环：next → 完成 → submit，直到 status 变成 completed。

注意：
- profiling 阶段必须传 profile（story_theme / narrative_focus / characters / relations）；
  translating 阶段必须传 units（每项含 unit_id 与 translation）。传错字段会直接报错。
- 归属只认 claim_token：next 返回它，submit 必须原样回传；不要依赖调用方身份。
- 提交是两段式：首次 submit 只跑 QA，命中问题返回 status=qa_pending（不写入）；
  按 qa_flagged 修正后，用同一 claim_token 带 confirm=true 重提该组。
  无问题时会直接落盘，无需二次提交。

第五个工具是快速翻译模式，与上面的任务线互不相干：
quick_translate(text) 直接吃一段完整文本，不建任务、不落盘、不切句，
返回命中术语 + 拼好的 translation_quick 提示词；原文整段进、译文整段出，
没有 claim_token，也没有提交环节。
适合临时贴一段文本问「这段怎么翻」；要成篇产出并留档，仍走 init_translate_task 那条线。
"""


server = Server(
    "cf-translate-mcp",
    version="1.0.0",
    title="CrashFever 正文翻译",
    description="正文翻译状态机（建任务、取待办、两阶段提交）+ 快速翻译模式（直接贴文本换提示词）。",
    instructions=SERVER_INSTRUCTIONS,
    on_list_tools=_on_list_tools,
    on_call_tool=_on_call_tool,
)
mcp = server


async def _serve() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


def main() -> None:
    # 父进程（MCP 客户端）退出后主动结束，避免变成孤儿进程一直占着旧代码。
    start_parent_watchdog()
    anyio.run(_serve)


if __name__ == "__main__":
    main()
