from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from cf_translate import mcp_extract, mcp_translate, prompt_registry, tasks

DOCS = Path(__file__).resolve().parents[1] / "docs"

EXPECTED_EXTRACT_TOOLS = {
    "list_extract_tasks",
    "init_extract_task",
    "next_extract_step",
    "submit_extract_step",
}
EXPECTED_TRANSLATE_TOOLS = {
    "list_translate_tasks",
    "init_translate_task",
    "next_translate_step",
    "submit_translate_step",
}
ALL_TOOLS = EXPECTED_EXTRACT_TOOLS | EXPECTED_TRANSLATE_TOOLS

REMOVED_TOOLS = [
    # 提炼线下线工具
    "prepare_extraction",
    "submit_candidates",
    "list_staging",
    "update_staging",
    "publish_release",
    "get_extract_task",
    "delete_task",
    # 翻译线下线工具
    "list_inbox",
    "prepare_translation",
    "match_terms",
    "lookup_character",
    "lookup_term",
    "get_style_guide",
    "check_translation",
    "save_translation",
    "submit_profile_step",
    "get_translate_task",
    "list_translation_docs",
    "_import_terms",
    "_save_prompt",
]

STORY_TEXT = "ボムをドロップ\nケーターが来た\nカグツチが笑う\n"
TRANSLATIONS = {
    "ボムをドロップ": "炸弹掉落",
    "ケーターが来た": "凯特来了",
    "カグツチが笑う": "迦具土笑了",
}
PROFILE = {
    "story_theme": "测试主题",
    "narrative_focus": "第三人称",
    "characters": [{"name": "ケーター", "identity": ["主角"], "note": ["自称 私，语气冷淡"]}],
    "relations": [],
}


def _write_story(project_root: Path, name: str = "story_task.txt", text: str = STORY_TEXT) -> Path:
    path = project_root / "input" / "to_translate" / name
    path.write_text(text, encoding="utf-8")
    return path


def _translated_units(step: dict) -> list[dict[str, str]]:
    """MCP 只回 prompt；unit_id 与原文都从 prompt 的「待翻译原文」段解析。

    这与真实客户端一致：prompt 里 ``[1] ジェリー`` 的编号即 unit_id，
    输出契约要求原样回填。
    """
    sources = _prompt_sources(step.get("prompt", ""))
    return [
        {
            "unit_id": unit_id,
            "translation": TRANSLATIONS.get(source, "占位译文"),
        }
        for unit_id, source in sources.items()
    ]


def _prompt_sources(prompt: str) -> dict[str, str]:
    """从 prompt 里解析 ``[1] 原文`` 形式的单元行（按出现顺序）。"""
    found: dict[str, str] = {}
    in_block = False
    for line in prompt.splitlines():
        text = line.strip()
        if text.startswith("## 三、待翻译原文"):
            in_block = True
            continue
        if in_block and text.startswith("## "):
            break
        if in_block:
            match = re.match(r"^\[(\d+)\]\s*(.+)$", text)
            if match:
                found[match.group(1)] = match.group(2).strip()
    return found


# ---------------------------------------------------------------- 文档与元数据


def test_mcp_usage_doc_contract_matches_registry() -> None:
    doc = (DOCS / "MCP使用说明.html").read_text(encoding="utf-8")
    for name in sorted(ALL_TOOLS):
        assert f"<code>{name}</code>" in doc
    for name in REMOVED_TOOLS:
        assert name not in doc, f"文档仍包含已下线工具：{name}"
    assert "4 个工具" in doc
    assert "http://" not in doc
    assert "https://" not in doc


def test_architecture_doc_stays_offline_and_mentions_unified_tool() -> None:
    doc = (DOCS / "架构与使用规范.html").read_text(encoding="utf-8")
    assert "http://" not in doc
    assert "https://" not in doc
    assert "<code>submit_translate_step</code>" in doc
    assert "8 个纯状态机工具" in doc


def test_prompt_registry_only_references_official_tools() -> None:
    assert prompt_registry.PROMPTS["term_extraction"]["mcp_tools"] == [
        "init_extract_task",
        "next_extract_step",
        "submit_extract_step",
    ]
    assert prompt_registry.PROMPTS["document_profile"]["mcp_tools"] == [
        "next_translate_step",
        "submit_translate_step",
    ]
    assert prompt_registry.PROMPTS["style_guide"]["mcp_tools"] == ["next_translate_step"]
    assert prompt_registry.PROMPTS["translation"]["mcp_tools"] == [
        "next_translate_step",
        "submit_translate_step",
    ]
    for meta in prompt_registry.PROMPTS.values():
        assert set(meta["mcp_tools"]) <= ALL_TOOLS


# ---------------------------------------------------------------- 工具注册


def test_extract_mcp_registers_four_state_machine_tools() -> None:
    assert len(mcp_extract.TOOL_SPECS) == 4
    assert {item["name"] for item in mcp_extract.TOOL_SPECS} == EXPECTED_EXTRACT_TOOLS
    assert set(mcp_extract.TOOL_HANDLERS) == EXPECTED_EXTRACT_TOOLS
    assert mcp_extract._WRITE_TOOLS == {
        "init_extract_task",
        "next_extract_step",
        "submit_extract_step",
    }
    assert mcp_extract.server is not None
    assert mcp_extract.mcp is mcp_extract.server


def test_translate_mcp_registers_four_state_machine_tools() -> None:
    assert len(mcp_translate.TOOL_SPECS) == 4
    assert {item["name"] for item in mcp_translate.TOOL_SPECS} == EXPECTED_TRANSLATE_TOOLS
    assert set(mcp_translate.TOOL_HANDLERS) == EXPECTED_TRANSLATE_TOOLS
    assert mcp_translate._WRITE_TOOLS == {
        "init_translate_task",
        "next_translate_step",
        "submit_translate_step",
    }
    assert mcp_translate.server is not None
    assert mcp_translate.mcp is mcp_translate.server


def test_translate_submit_schema_is_unified_two_phase_entry() -> None:
    spec = next(
        item for item in mcp_translate.TOOL_SPECS if item["name"] == "submit_translate_step"
    )
    schema = spec["inputSchema"]
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["task_id"]
    assert set(schema["properties"]) == {
        "task_id",
        "profile",
        "units",
        "force",
        "raw_response",
    }
    assert schema["properties"]["force"]["default"] is False
    assert schema["properties"]["raw_response"]["default"] == ""


# ---------------------------------------------------------------- 提炼状态机


def test_extract_mcp_task_state_machine(project_root: Path) -> None:
    source = project_root / "input" / "to_extract" / "task_terms.txt"
    source.write_text("ボムをドロップする。\n", encoding="utf-8")

    init = mcp_extract.init_extract_task(source_files="task_terms.txt", output_report=False)
    assert init["task_id"].startswith("ext-")
    assert init["total_chunks"] == 1

    step = mcp_extract.next_extract_step(init["task_id"])
    assert step["ok"] is True
    assert step["chunk_id"] == "chunk_0001"
    assert step["claim_token"]
    assert step["claimed_by"] == "default"
    assert "ボム" in step["chunk"]["text"]
    assert "term_extraction" in step["prompt_key"]

    submitted = mcp_extract.submit_extract_step(
        init["task_id"], [], claim_token=step["claim_token"]
    )
    assert submitted["status"] == "completed"
    assert submitted["accepted"] == 0

    got = tasks.get_extract_task(init["task_id"], project_root)
    assert got["status"] == "completed"
    assert got["progress"]["done"] == 1
    # list 返回原始数据（count 字段），压缩与 total 由 on_call_tool 层产出。
    assert mcp_extract.list_extract_tasks()["count"] == 1


def test_extract_completion_copies_source_to_translate_preserving_path(
    project_root: Path,
) -> None:
    relative = Path("01_角色图鉴") / "0001_テスト.txt"
    source = project_root / "input" / "to_extract" / relative
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("テストキャラの説明。\n", encoding="utf-8")

    init = mcp_extract.init_extract_task(source_files=str(relative), output_report=False)
    step = mcp_extract.next_extract_step(init["task_id"])
    submitted = mcp_extract.submit_extract_step(
        init["task_id"], [], claim_token=step["claim_token"]
    )

    assert submitted["translate_copy"]["copied"] == [relative.as_posix()]
    target = project_root / "input" / "to_translate" / relative
    assert target.is_file()
    assert target.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")

    # 已存在的目标文件不覆盖，只记录 skipped。
    source.write_text("更新后的内容。\n", encoding="utf-8")
    second = mcp_extract.init_extract_task(source_files=str(relative), output_report=False)
    step_again = mcp_extract.next_extract_step(second["task_id"])
    submitted_again = mcp_extract.submit_extract_step(
        second["task_id"], [], claim_token=step_again["claim_token"]
    )
    assert submitted_again["translate_copy"]["skipped"] == [relative.as_posix()]
    assert target.read_text(encoding="utf-8") == "テストキャラの説明。\n"


def test_extract_claim_prevents_two_agents_getting_same_chunk(project_root: Path) -> None:
    (project_root / "input" / "to_extract" / "claim_a.txt").write_text(
        "ボムをドロップする。\n", encoding="utf-8"
    )
    (project_root / "input" / "to_extract" / "claim_b.txt").write_text(
        "ケーターが来た。\n", encoding="utf-8"
    )
    init = mcp_extract.init_extract_task(
        source_files=["claim_a.txt", "claim_b.txt"], output_report=False
    )
    # 一个文件一个任务：两个文件应建两个任务。
    assert init["task_count"] == 2
    assert len(init["task_ids"]) == 2

    # 块级领取在单个任务内部进行：给 claim_a 造多块。
    task_id = init["task_ids"][0]
    first = mcp_extract.next_extract_step(task_id, agent_id="agent-a")
    second = mcp_extract.next_extract_step(task_id, agent_id="agent-b")
    assert second["status"] in {"completed", "waiting"} or (
        first.get("claim_token") != second.get("claim_token")
    )

    waiting = mcp_extract.next_extract_step(task_id, agent_id="agent-c")
    assert waiting["status"] in {"completed", "waiting"}


def test_extract_chunk_claim_prevents_duplicate_within_one_task(project_root: Path) -> None:
    """单任务多块时，两个代理不能拿到同一块；全部块被领完后返回 waiting。"""
    long_text = "\n".join(f"セリフ{i}。ケーターが来た。" for i in range(1, 400))
    (project_root / "input" / "to_extract" / "long_claim.txt").write_text(
        long_text, encoding="utf-8"
    )
    init = mcp_extract.init_extract_task(
        source_files="long_claim.txt", max_chunk_chars=300, output_report=False
    )
    assert init["task_id"], "单文件应平铺 task_id"
    task_id = init["task_id"]
    detail = tasks.get_extract_task(task_id, project_root)
    assert len(detail["chunks"]) >= 2, "长文件应切成多块"

    first = mcp_extract.next_extract_step(task_id, agent_id="agent-a")
    second = mcp_extract.next_extract_step(task_id, agent_id="agent-b")
    assert first.get("claim_token") and second.get("claim_token")
    assert first["claim_token"] != second["claim_token"]

    # 无论还有没有空闲块，第三次领取都不能复用前两次的凭证。
    third = mcp_extract.next_extract_step(task_id, agent_id="agent-c")
    if third.get("claim_token"):
        assert third["claim_token"] not in {first["claim_token"], second["claim_token"]}
    else:
        assert third["status"] in {"waiting", "completed"}


def test_extract_submit_requires_active_claim_token(project_root: Path) -> None:
    (project_root / "input" / "to_extract" / "claim_only.txt").write_text(
        "ボムをドロップする。\n", encoding="utf-8"
    )
    init = mcp_extract.init_extract_task(source_files="claim_only.txt", output_report=False)
    step = mcp_extract.next_extract_step(init["task_id"], agent_id="agent-a")
    with pytest.raises(ValueError):
        mcp_extract.submit_extract_step(init["task_id"], [])
    # 正确回传 token 后可以提交
    mcp_extract.submit_extract_step(
        init["task_id"], [], claim_token=step["claim_token"]
    )


# ---------------------------------------------------------------- 翻译状态机


def test_translate_two_phase_unified_submit(project_root: Path) -> None:
    _write_story(project_root)
    task_id = mcp_translate.init_translate_task(
        source_files="story_task.txt",
        target_units=1,
        output_report=False,
    )["task_id"]
    state = tasks.get_translate_task(task_id, project_root)
    assert state["status"] == "profiling"
    assert len(state["groups"]) == 3

    # 1) profiling：按「分析块」提交剧情档案（与翻译组数无关）
    for _ in range(len(state["analysis_chunks"])):
        step = mcp_translate.next_translate_step(task_id)
        assert step["phase"] == "profile"
        result = mcp_translate.submit_translate_step(task_id, profile=PROFILE)
        assert result["ok"] is True
        assert result["phase"] == "profile"
        assert result["document_profile"]["story_theme"] == "测试主题"
    assert tasks.get_translate_task(task_id, project_root)["status"] == "translating"

    # 2) translating：QA 硬伤先拒绝，force=True 强制写入
    step = mcp_translate.next_translate_step(task_id)
    assert step["phase"] == "translate"
    unit_id = next(iter(_prompt_sources(step["prompt"])))
    rejected = mcp_translate.submit_translate_step(
        task_id, units=[{"unit_id": unit_id, "translation": "错译"}]
    )
    assert rejected["ok"] is False
    assert rejected["status"] == "qa_rejected"
    assert rejected["phase"] == "translate"
    assert rejected["rejected_count"] == 1

    forced = mcp_translate.submit_translate_step(
        task_id,
        units=[{"unit_id": unit_id, "translation": "错译"}],
        force=True,
    )
    assert forced["ok"] is True
    assert forced["forced"] is True
    assert forced["phase"] == "translate"

    for _ in range(2):
        step = mcp_translate.next_translate_step(task_id)
        assert step["phase"] == "translate"
        submitted = mcp_translate.submit_translate_step(
            task_id, units=_translated_units(step)
        )
        assert submitted["ok"] is True
        assert submitted["phase"] == "translate"
    assert tasks.get_translate_task(task_id, project_root)["status"] == "completed"

    # 3) completed：不再接受提交
    assert mcp_translate.next_translate_step(task_id)["status"] == "completed"
    with pytest.raises(ValueError, match="任务已完成"):
        mcp_translate.submit_translate_step(task_id, units=[])


def test_translate_submit_requires_phase_matching_payload(project_root: Path) -> None:
    """阶段与参数必须严格对应：profiling 只收 profile，translating 只收 units。"""
    _write_story(project_root, "payload_story.txt", "ボムをドロップ\n")
    task_id = mcp_translate.init_translate_task(
        source_files="payload_story.txt",
        target_units=1,
        output_report=False,
    )["task_id"]

    with pytest.raises(ValueError, match="必须传 profile"):
        mcp_translate.submit_translate_step(task_id)

    # profiling 阶段传 units 属于阶段错配，直接拒绝。
    with pytest.raises(ValueError, match="不接受 units"):
        mcp_translate.submit_translate_step(task_id, units=[{"unit_id": "1"}])

    profiled = mcp_translate.submit_translate_step(
        task_id, profile={"story_theme": "档案"}
    )
    assert profiled["phase"] == "profile"
    assert profiled["status"] == "translating"

    step = mcp_translate.next_translate_step(task_id)
    assert step["phase"] == "translate"
    with pytest.raises(ValueError, match="必须传 units"):
        mcp_translate.submit_translate_step(task_id)

    # translating 阶段传 profile 同样拒绝。
    with pytest.raises(ValueError, match="不接受 profile"):
        mcp_translate.submit_translate_step(
            task_id, profile={"story_theme": "档案"}
        )

    submitted = mcp_translate.submit_translate_step(
        task_id, units=_translated_units(step)
    )
    assert submitted["phase"] == "translate"
    assert submitted["status"] == "completed"


def test_translate_group_claim_allows_parallel_agents(project_root: Path) -> None:
    _write_story(project_root, "parallel_story.txt")
    task_id = mcp_translate.init_translate_task(
        source_files="parallel_story.txt",
        target_units=1,
        output_report=False,
    )["task_id"]

    # profiling 阶段全局串行：a 领取后 b 只能等待。
    first = mcp_translate.next_translate_step(task_id, agent_id="a")
    assert first["phase"] == "profile"
    blocked = mcp_translate.next_translate_step(task_id, agent_id="b")
    assert blocked["status"] == "waiting"
    assert blocked["phase"] == "profile"

    chunks = len(tasks.get_translate_task(task_id, project_root)["analysis_chunks"])
    for _ in range(chunks):
        step = mcp_translate.next_translate_step(task_id, agent_id="a")
        assert step["phase"] == "profile"
        mcp_translate.submit_translate_step(task_id, profile=PROFILE)
    assert tasks.get_translate_task(task_id, project_root)["status"] == "translating"

    # translating 阶段：不同 agent 拿到不同组，第四个 agent 等待。
    steps = [
        mcp_translate.next_translate_step(task_id, agent_id=name)
        for name in ("a", "b", "c")
    ]
    assert all(item["phase"] == "translate" for item in steps)
    group_ids = {item["group"]["group_id"] for item in steps}
    assert len(group_ids) == 3
    waiting = mcp_translate.next_translate_step(task_id, agent_id="d")
    assert waiting["status"] == "waiting"
    assert waiting["phase"] == "translate"

    for step in steps:
        submitted = mcp_translate.submit_translate_step(
            task_id, units=_translated_units(step)
        )
        assert submitted["ok"] is True
    assert tasks.get_translate_task(task_id, project_root)["status"] == "completed"


def test_translate_single_agent_omits_agent_id(project_root: Path) -> None:
    _write_story(project_root, "single_story.txt", "ボムをドロップ\n")
    task_id = mcp_translate.init_translate_task(
        source_files="single_story.txt",
        target_units=1,
        output_report=False,
    )["task_id"]
    step = mcp_translate.next_translate_step(task_id)
    assert step["phase"] == "profile"
    mcp_translate.submit_translate_step(task_id, profile=PROFILE)
    step = mcp_translate.next_translate_step(task_id)
    assert step["phase"] == "translate"
    submitted = mcp_translate.submit_translate_step(task_id, units=_translated_units(step))
    assert submitted["status"] == "completed"


def test_translate_phase_claims_groups_in_parallel(project_root: Path) -> None:
    """翻译阶段按组并行领取：不同 agent 拿到不同组，译完即完成。"""
    _write_story(project_root, "parallel_story.txt")
    task_id = mcp_translate.init_translate_task(
        source_files="parallel_story.txt",
        target_units=1,
        output_report=False,
    )["task_id"]

    chunks = len(tasks.get_translate_task(task_id, project_root)["analysis_chunks"])
    for _ in range(chunks):
        mcp_translate.next_translate_step(task_id, agent_id="a")
        mcp_translate.submit_translate_step(task_id, profile=PROFILE)

    steps = [mcp_translate.next_translate_step(task_id, agent_id=name) for name in "abc"]
    group_ids = [step["group"]["group_id"] for step in steps]
    assert len(set(group_ids)) == 3, "三个代理应各自领到不同组"

    for step in steps:
        mcp_translate.submit_translate_step(task_id, units=_translated_units(step))
    assert tasks.get_translate_task(task_id, project_root)["status"] == "completed"


def test_batch_delete_tasks_removes_multiple_and_reports_failures(
    project_root: Path,
) -> None:
    """批量删除逐个处理：不存在的 id 记入 failed，其余照常删除。"""
    _write_story(project_root, "bd_a.txt", "ボムをドロップ\n")
    _write_story(project_root, "bd_b.txt", "ケーターが来た\n")
    created = mcp_translate.init_translate_task(
        source_files=["bd_a.txt", "bd_b.txt"], output_report=False, root=str(project_root)
    )
    ids = created["task_ids"]
    assert len(ids) == 2

    result = tasks.batch_delete_tasks([*ids, "tr-不存在"], root=project_root)
    assert result["deleted_count"] == 2
    assert result["failed_count"] == 1
    assert set(result["deleted"]) == set(ids)
    assert result["failed"][0]["task_id"] == "tr-不存在"

    remaining = tasks.list_translate_tasks(project_root)["tasks"]
    assert not [row for row in remaining if row["task_id"] in set(ids)]


def test_batch_delete_dedupes_and_rejects_empty(project_root: Path) -> None:
    _write_story(project_root, "bd_c.txt", "ボムをドロップ\n")
    task_id = mcp_translate.init_translate_task(
        source_files=["bd_c.txt"], output_report=False, root=str(project_root)
    )["task_id"]

    # 重复 id 只删一次，不报错。
    result = tasks.batch_delete_tasks([task_id, task_id], root=project_root)
    assert result["deleted_count"] == 1

    with pytest.raises(ValueError, match="不能为空"):
        tasks.batch_delete_tasks([], root=project_root)


def test_delete_task_clears_runtime_draft_but_keeps_export(project_root: Path) -> None:
    """删除任务清掉它的运行时稿件，已确认导出的产物保留。"""
    from cf_translate import store

    _write_story(project_root, "del_a.txt")
    _write_story(project_root, "del_b.txt")
    created = mcp_translate.init_translate_task(
        source_files=["del_a.txt", "del_b.txt"],
        target_units=1,
        output_report=False,
        root=str(project_root),
    )
    first, second = created["task_ids"]

    def run_to_completion(task_id: str) -> None:
        for _ in range(12):
            step = mcp_translate.next_translate_step(task_id, root=str(project_root))
            if step.get("status") == "completed":
                return
            if step.get("phase") == "profile":
                mcp_translate.submit_translate_step(
                    task_id, profile=PROFILE, root=str(project_root)
                )
            elif step.get("phase") == "translate":
                mcp_translate.submit_translate_step(
                    task_id, units=_translated_units(step), root=str(project_root)
                )
        raise AssertionError("任务未在预期步数内完成")

    for task_id in (first, second):
        run_to_completion(task_id)

    work = project_root / "data" / "runtime" / "translations"
    exported = project_root / "output" / "translations"
    assert len(list(work.rglob("*_zh.json"))) == 2

    store.save_translation_edits("del_a", confirm_scope="all", root=project_root)
    # 产物按原稿同名同结构输出，可直接覆盖原文件。
    assert (exported / "del_a.txt").is_file()

    result = tasks.delete_task(first, root=project_root)
    assert result["removed"]["workspace_files"] == 1
    assert not (work / "del_a_zh.json").exists()
    assert (work / "del_b_zh.json").exists(), "别的任务的稿件不能删"
    assert (exported / "del_a.txt").is_file(), "已导出的产物不能删"


def test_delete_task_cleans_artifacts_even_if_task_json_is_corrupt(project_root: Path) -> None:
    """删除不能依赖任务 JSON 的清单：文件坏了也要把该 task_id 的产物清干净。"""
    _write_story(project_root, "corrupt.txt")
    created = mcp_translate.init_translate_task(
        source_files=["corrupt.txt"], target_units=3, output_report=True,
        root=str(project_root),
    )
    task_id = created["task_id"]

    for _ in range(6):
        step = mcp_translate.next_translate_step(task_id, root=str(project_root))
        if step.get("status") == "completed":
            break
        if step.get("phase") == "profile":
            mcp_translate.submit_translate_step(
                task_id, profile=PROFILE, root=str(project_root)
            )
        elif step.get("phase") == "translate":
            mcp_translate.submit_translate_step(
                task_id, units=_translated_units(step), root=str(project_root)
            )

    checks = list((project_root / "output" / "checkups").glob(f"*_{task_id}*"))
    drafts = list((project_root / "data" / "runtime" / "translations").rglob("*_zh.json"))
    assert checks and drafts

    # 人为破坏任务 JSON，模拟损坏
    (project_root / "data" / "tasks" / f"{task_id}.json").write_text(
        "{坏掉的任务", encoding="utf-8"
    )

    result = tasks.delete_task(task_id, root=project_root)
    assert result["deleted"] is True
    assert result["leftovers"] == [], f"仍有残留：{result['leftovers']}"
    assert not list((project_root / "output" / "checkups").glob(f"*_{task_id}*"))
    assert not list((project_root / "data" / "runtime" / "translations").rglob("*_zh.json"))


def test_profile_cache_dropped_only_after_last_task_released(project_root: Path) -> None:
    """档案缓存按任务归属回收：还有别的任务在用就保留，最后一人删掉才清。"""
    import json as _json

    _write_story(project_root, "shared.txt")

    def run(task_id: str) -> None:
        for _ in range(6):
            step = mcp_translate.next_translate_step(task_id, root=str(project_root))
            if step.get("status") == "completed":
                return
            if step.get("phase") == "profile":
                mcp_translate.submit_translate_step(
                    task_id, profile=PROFILE, root=str(project_root)
                )
            elif step.get("phase") == "translate":
                mcp_translate.submit_translate_step(
                    task_id, units=_translated_units(step), root=str(project_root)
                )

    first = mcp_translate.init_translate_task(
        source_files=["shared.txt"], target_units=3, output_report=False,
        root=str(project_root),
    )["task_id"]
    run(first)

    profiles = project_root / "data" / "profiles"
    caches = list(profiles.glob("*.json"))
    assert len(caches) == 1
    assert _json.loads(caches[0].read_text(encoding="utf-8"))["task_ids"] == [first]

    # 同内容再建一个任务：命中缓存，并登记为共同使用者
    second = mcp_translate.init_translate_task(
        source_files=["shared.txt"], target_units=3, output_report=False,
        root=str(project_root),
    )["task_id"]
    assert sorted(
        _json.loads(caches[0].read_text(encoding="utf-8"))["task_ids"]
    ) == sorted([first, second])

    # 删第一个：缓存仍被 second 使用，必须保留
    assert tasks.delete_task(first, root=project_root)["removed"]["profile_caches"] == 0
    assert caches[0].is_file()
    assert _json.loads(caches[0].read_text(encoding="utf-8"))["task_ids"] == [second]

    # 删最后一个：缓存无人使用，应当回收
    assert tasks.delete_task(second, root=project_root)["removed"]["profile_caches"] == 1
    assert not caches[0].exists()


def test_mcp_output_drops_duplicated_and_private_fields(project_root: Path) -> None:
    """prompt 已含术语/文风/档案/契约，返回值不应再给一份，也不外发本机绝对路径。"""
    _write_story(project_root, "slim.txt")
    created = mcp_translate.init_translate_task(
        source_files=["slim.txt"], target_units=3, output_report=True,
        root=str(project_root),
    )
    task_id = created["task_id"]

    for key in ("snapshot", "report_files", "translation_doc", "kind"):
        assert key not in created
    assert "tasks" not in created, "单文件时 tasks 与顶层重复"

    for _ in range(4):
        step = mcp_translate.next_translate_step(task_id, root=str(project_root))
        if step.get("phase") == "translate":
            break
        mcp_translate.submit_translate_step(
            task_id, profile=PROFILE, root=str(project_root)
        )
    for key in ("style_guide", "terms", "document_profile", "output_contract",
                "rules_path", "prompt_key", "injection"):
        assert key not in step, f"{key} 已包含在 prompt 中，不应重复返回"
    assert step["prompt"], "prompt 必须保留"
    assert "units" not in step, "unit_id 已在 prompt 的原文段与输出契约里"
    assert "progress" not in step, "progress 是管理台统计，客户端不看"
    assert _prompt_sources(step["prompt"]), "prompt 必须含 [n] 原文 段"

    listed = mcp_translate.list_translate_tasks(root=str(project_root))
    assert "report_files" not in listed["tasks"][0]


# ---------------------------------------------------------------- MCP 分发


def test_mcp_call_tool_dispatch_smoke(project_root: Path) -> None:
    async def call(module, name: str, arguments: dict) -> list:
        # MCP 2.x：on_call_tool(ctx, params) → CallToolResult，测试只关心 content。
        from mcp import types as _types

        params = _types.CallToolRequestParams(name=name, arguments=arguments)
        return (await module._on_call_tool(None, params)).content

    extract_result = asyncio.run(call(mcp_extract, "list_extract_tasks", {}))
    assert json.loads(extract_result[0].text)["total"] == 0

    translate_result = asyncio.run(call(mcp_translate, "list_translate_tasks", {}))
    assert json.loads(translate_result[0].text)["total"] == 0

    # _dispatch 是内部层，仍然抛异常；对外 on_call_tool 转成 isError 结果。
    with pytest.raises(ValueError, match="未知工具"):
        mcp_extract._dispatch("no_such_tool", {})
    unknown = asyncio.run(call(mcp_translate, "no_such_tool", {}))
    assert "未知工具" in unknown[0].text


def test_translate_submit_rejects_unknown_duplicate_and_missing_units(
    project_root: Path,
) -> None:
    """回填必须严丝合缝：未知 / 重复 / 漏项都要说清是哪种错，而不是笼统「译文为空」。"""
    _write_story(project_root, "strict.txt")
    task_id = mcp_translate.init_translate_task(
        source_files=["strict.txt"], target_units=40, output_report=False,
        root=str(project_root),
    )["task_id"]
    mcp_translate.submit_translate_step(
        task_id, profile=PROFILE, root=str(project_root)
    )
    step = mcp_translate.next_translate_step(task_id, root=str(project_root))
    ids = list(_prompt_sources(step["prompt"]))
    assert len(ids) >= 2

    with pytest.raises(ValueError, match="不存在的 unit_id"):
        mcp_translate.submit_translate_step(
            task_id, units=[{"unit_id": "u_不存在", "translation": "x"}],
            root=str(project_root),
        )

    with pytest.raises(ValueError, match="重复提交"):
        mcp_translate.submit_translate_step(
            task_id,
            units=[
                {"unit_id": ids[0], "translation": "甲"},
                {"unit_id": ids[0], "translation": "乙"},
            ],
            root=str(project_root),
        )

    with pytest.raises(ValueError, match="缺少"):
        mcp_translate.submit_translate_step(
            task_id, units=[{"unit_id": ids[0], "translation": "甲"}],
            root=str(project_root),
        )
