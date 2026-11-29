"""MCP 对外契约：工具 schema、错误约定、资源与分页。

这些是模型选工具、填参数、读结果的唯一依据，退化会直接影响调用正确率。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from cf_translate import mcp_extract, mcp_translate


def _call(module, name: str, arguments: dict):
    """按 MCP 2.x 的请求形态调用工具。

    2.x 把 ``call_tool`` 改成 ``on_call_tool(ctx, params)``，params 是
    ``CallToolRequestParams``（含 name / arguments）。测试走同一条路径，
    不再为旧签名保留适配层。
    """
    from mcp import types

    params = types.CallToolRequestParams(name=name, arguments=arguments)
    return asyncio.run(module._on_call_tool(None, params))


def _specs(module) -> dict[str, dict]:
    return {spec["name"]: spec for spec in module.TOOL_SPECS}


@pytest.mark.parametrize("module", [mcp_extract, mcp_translate])
def test_every_parameter_has_description(module) -> None:
    """每个参数都必须有 description。

    模型靠描述判断该填什么；缺描述等于让它猜，容易传错值或漏传。
    """
    missing: list[str] = []
    for spec in module.TOOL_SPECS:
        for name, prop in (spec["inputSchema"].get("properties") or {}).items():
            if not str(prop.get("description") or "").strip():
                missing.append(f"{spec['name']}.{name}")
    assert missing == [], f"缺描述的参数：{missing}"


@pytest.mark.parametrize("module", [mcp_extract, mcp_translate])
def test_required_parameters_are_declared(module) -> None:
    """必填参数要写进 required，否则客户端不知道哪些不能省。"""
    for spec in module.TOOL_SPECS:
        schema = spec["inputSchema"]
        required = schema.get("required") or []
        props = schema.get("properties") or {}
        for name in required:
            assert name in props, f"{spec['name']} 的 required 含未声明参数 {name}"


def test_list_tools_expose_search_params() -> None:
    """两侧列表工具都要支持精确查与模糊搜。"""
    for module, tool in (
        (mcp_extract, "list_extract_tasks"),
        (mcp_translate, "list_translate_tasks"),
    ):
        props = _specs(module)[tool]["inputSchema"]["properties"]
        assert "task_id" in props
        assert "keyword" in props


def test_business_error_returns_text_not_exception(project_root: Path) -> None:
    """任务不存在要返回错误文本，而不是抛异常。

    抛异常会变成 JSON-RPC error，客户端容易误判成传输层故障。
    """
    raw = _call(mcp_extract, "next_extract_step", {"task_id": "不存在的任务"})
    assert raw.is_error is True
    text = raw.content[0].text
    assert text.startswith("错误：")
    assert "任务不存在" in text


def test_unknown_tool_returns_text_not_exception(project_root: Path) -> None:
    raw = _call(mcp_extract, "no_such_tool", {})
    assert raw.is_error is True
    assert "未知工具" in raw.content[0].text


def test_missing_required_argument_is_reported(project_root: Path) -> None:
    """缺必填参数要给出可读提示，而不是裸 TypeError。"""
    raw = _call(mcp_extract, "next_extract_step", {})
    assert raw.is_error is True
    assert raw.content[0].text.startswith("错误：")
    assert "参数不匹配" in raw.content[0].text


def test_step_status_keeps_task_id() -> None:
    """waiting / completed 分支必须带 task_id，多任务并发时靠它确认归属。"""
    for status in ("waiting", "completed"):
        out = mcp_extract._compact_extract_step_result(
            {"task_id": "T1", "status": status}
        )
        assert out["task_id"] == "T1"
        assert out["status"] == status


def test_list_limit_is_clamped() -> None:
    """limit 超出 1~100 要被夹到边界，不能返回 0 条或全部。"""
    rows = [{"task_id": f"t{i}", "status": "in_progress", "task_name": f"n{i}"} for i in range(150)]
    result = {"tasks": rows}
    def returned(limit):
        return len(mcp_extract._compact_list_extract_tasks(result, limit=limit)["tasks"])

    assert returned(0) == 1
    assert returned(9999) == 100
    assert returned("abc") == 10


def test_list_total_is_not_truncated() -> None:
    """total 是全库条数，不能因为 limit 变小而失真。"""
    rows = [{"task_id": f"t{i}", "status": "in_progress", "task_name": f"n{i}"} for i in range(50)]
    out = mcp_extract._compact_list_extract_tasks({"tasks": rows}, limit=5)
    assert out["total"] == 50
    assert out["matched"] == 50
    assert len(out["tasks"]) == 5


def test_list_omits_derivable_fields() -> None:
    """列表不返回可推导字段：returned = len(tasks)、pending = total - completed。

    这些值客户端自己算得出来，服务端再给一遍只是增加传输体积。
    """
    rows = [{"task_id": f"t{i}", "status": "in_progress", "task_name": f"n{i}"} for i in range(5)]
    out = mcp_extract._compact_list_extract_tasks({"tasks": rows}, limit=3)
    assert "returned" not in out
    assert "pending" not in out
    assert set(out) == {"tasks", "total", "matched", "completed"}


def test_translate_list_row_is_slim() -> None:
    """翻译任务列表项只留模型会用到的字段，progress 压到 percent + phase。"""
    row = {
        "task_id": "tr-1",
        "status": "translating",
        "created_at": "2026-11-28T22:28:27+08:00",
        "updated_at": "2026-11-28T22:30:20+08:00",
        "source_files": ["a/b.json"],
        "document_name": "a/b",
        "approved_unique": 3,
        "approved_hits": 9,
        "group_count": 2,
        "unit_count": 40,
        "progress": {
            "percent": 50,
            "phase": "translating",
            "unit_count": 40,
            "group_count": 2,
            "translated_count": 20,
        },
        "report_files": {},
        "kind": "translate",
    }
    out = mcp_translate._slim_list_row(row)
    assert "created_at" not in out
    assert "updated_at" not in out
    assert "approved_unique" not in out
    assert out["progress"] == {"percent": 50, "phase": "translating"}
    assert out["document_name"] == "a/b"


def test_list_keyword_matches_source_files() -> None:
    """keyword 要同时匹配任务名与源文件路径。"""
    rows = [
        {"task_id": "a", "status": "in_progress", "task_name": "别名", "source_files": ["06_剧情故事/x.md"]},
        {"task_id": "b", "status": "in_progress", "task_name": "06_剧情故事/y", "source_files": []},
        {"task_id": "c", "status": "in_progress", "task_name": "无关", "source_files": ["01_角色图鉴/z.md"]},
    ]
    out = mcp_extract._compact_list_extract_tasks({"tasks": rows}, keyword="剧情故事")
    assert [row["task_id"] for row in out["tasks"]] == ["a", "b"]


def test_resource_catalog_and_read(project_root: Path) -> None:
    """资源要能列出并读出内容，模型才能主动查词库规模与提示词。"""
    catalog = mcp_extract._resource_catalog()
    uris = {item["uri"] for item in catalog}
    assert "cf://glossary/summary" in uris
    assert "cf://prompts/term_extraction" in uris

    summary = json.loads(mcp_extract._read_resource("cf://glossary/summary"))
    assert "character_count" in summary
    assert "term_count" in summary

    prompt = mcp_extract._read_resource("cf://prompts/term_extraction")
    assert len(prompt) > 100


def test_unknown_resource_raises() -> None:
    with pytest.raises(ValueError, match="未知资源"):
        mcp_extract._read_resource("cf://nope")


def test_submit_reports_soft_warnings_with_detail() -> None:
    """软告警必须给出明细，不能只报数量。

    ``passed`` 只反映有没有硬伤，软告警（severity=warn）不改变 passed。
    若只回 ``qa_warning_count: 1`` 而不给内容，客户端知道「有 1 条告警」
    却不知道是哪句、什么原因，等于没报。
    """
    payload = {
        "ok": True,
        "task_id": "tr-1",
        "qa": [
            {"unit_id": "1", "passed": True, "warnings": [], "errors": []},
            {
                "unit_id": "168",
                "passed": True,
                "source": "BE＆E(ビー)",
                "translation": "BE＆E(ビー)",
                "errors": [],
                "warnings": [
                    {
                        "code": "kana_kept",
                        "severity": "warn",
                        "message": "译文中保留了原文片假名：ビー",
                        "hits": ["ビー"],
                    }
                ],
            },
        ],
    }
    out = mcp_translate._slim_submit(payload)
    assert out["qa_passed"] == 2
    assert "qa_failed" not in out
    warned = out["qa_warned"]
    assert len(warned) == 1
    assert warned[0]["unit_id"] == "168"
    assert warned[0]["warnings"][0]["code"] == "kana_kept"


def test_submit_separates_hard_errors_from_soft_warnings() -> None:
    """硬伤进 qa_failed，软告警进 qa_warned，两者不混。"""
    payload = {
        "ok": False,
        "task_id": "tr-1",
        "qa": [
            {
                "unit_id": "1",
                "passed": False,
                "source": "x",
                "translation": "y",
                "warnings": [{"code": "term_missing", "severity": "error", "message": "缺术语"}],
                "errors": [{"code": "term_missing", "severity": "error", "message": "缺术语"}],
            },
            {
                "unit_id": "2",
                "passed": True,
                "source": "a",
                "translation": "b",
                "errors": [],
                "warnings": [{"code": "kana_kept", "severity": "warn", "message": "保留片假名"}],
            },
        ],
    }
    out = mcp_translate._slim_submit(payload)
    assert [item["unit_id"] for item in out["qa_failed"]] == ["1"]
    assert [item["unit_id"] for item in out["qa_warned"]] == ["2"]
    assert out["qa_passed"] == 1


def test_submit_omits_warned_when_clean() -> None:
    """全部干净时不出现 qa_warned，避免空数组占位。"""
    payload = {
        "ok": True,
        "task_id": "tr-1",
        "qa": [{"unit_id": "1", "passed": True, "warnings": [], "errors": []}],
    }
    out = mcp_translate._slim_submit(payload)
    assert "qa_warned" not in out
    assert "qa_failed" not in out
    assert out["qa_passed"] == 1
