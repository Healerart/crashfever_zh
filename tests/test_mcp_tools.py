from __future__ import annotations

import asyncio
import json
from pathlib import Path

from cf_translate import mcp_extract, mcp_translate
from cf_translate.store import list_staging, load_release, load_translation


def test_mcp_usage_doc_lists_every_tool() -> None:
    doc = (Path(__file__).resolve().parents[1] / "docs" / "MCP使用说明.html").read_text(
        encoding="utf-8"
    )
    for module in (mcp_extract, mcp_translate):
        for spec in module.TOOL_SPECS:
            assert f"<code>{spec['name']}</code>" in doc


def test_translate_mcp_registers_fifteen_tools(project_root: Path) -> None:
    assert len(mcp_translate.TOOL_SPECS) == 15
    assert {item["name"] for item in mcp_translate.TOOL_SPECS} == {
        "list_inbox",
        "prepare_translation",
        "match_terms",
        "lookup_character",
        "lookup_term",
        "get_style_guide",
        "check_translation",
        "save_translation",
        "init_translate_task",
        "next_translate_step",
        "submit_profile_step",
        "submit_translate_step",
        "submit_audit_step",
        "get_translate_task",
        "list_translate_tasks",
    }
    assert mcp_translate.server is not None
    assert mcp_translate.mcp is mcp_translate.server


def test_translate_mcp_end_to_end(project_root: Path) -> None:
    source = project_root / "input" / "to_translate" / "story_01.txt"
    source.write_text("ボムをドロップ\nケーターが来た\n", encoding="utf-8")

    inbox = mcp_translate.list_inbox()
    assert inbox["ok"] is True
    assert inbox["files"][0]["file_name"] == "story_01.txt"
    assert inbox["files"][0]["unit_count"] == 2
    assert inbox["files"][0]["status"] == "not_started"

    prepared = mcp_translate.prepare_translation("story_01.txt", offset=0, limit=1, scene="story")
    assert prepared["scene"] == "story"
    assert prepared["total"] == 2
    assert len(prepared["units"]) == 1
    assert "ボム" in prepared["units"][0]["constraints"]
    assert "剧情对话" in prepared["style_guide"]

    matched = mcp_translate.match_terms("ボム+ドロップ")
    assert [item["src"] for item in matched["matches"]] == ["ボム", "ドロップ"]
    assert "炸弹" in matched["constraints"]

    character = mcp_translate.lookup_character("ケータ")
    assert character["found"] is True
    assert character["character"]["canonical"] == "ケーター"
    term = mcp_translate.lookup_term("ボム", domain="机制")
    assert term["count"] >= 1
    style = mcp_translate.get_style_guide("skill")
    assert "技能" in style["style_guide"]
    qa = mcp_translate.check_translation("ボム", "炸弹", scene="skill")
    assert qa["passed"] is True

    saved = mcp_translate.save_translation(
        "story_01",
        [
            {"unit_id": "u1", "source": "ボムをドロップ", "translation": "炸弹掉落"},
            {"unit_id": "u2", "source": "ケーターが来た", "translation": "凯特来了"},
        ],
        scene="story",
        source_file="story_01.txt",
        mode="append",
    )
    assert saved["unit_count"] == 2
    assert saved["qa_summary"]["qa_pass_rate"] == 100.0
    saved_doc = load_translation("story_01", project_root)
    assert saved_doc["units"][0]["translation"] == "炸弹掉落"
    assert mcp_translate.list_inbox()["files"][0]["status"] == "complete"


def test_extract_mcp_registers_ten_tools(project_root: Path) -> None:
    assert len(mcp_extract.TOOL_SPECS) == 10
    assert {item["name"] for item in mcp_extract.TOOL_SPECS} == {
        "prepare_extraction",
        "submit_candidates",
        "list_staging",
        "update_staging",
        "publish_release",
        "init_extract_task",
        "next_extract_step",
        "submit_extract_step",
        "get_extract_task",
        "list_extract_tasks",
    }
    assert mcp_extract.server is not None


def test_extract_mcp_end_to_end(project_root: Path) -> None:
    source = project_root / "input" / "to_extract" / "terms_01.txt"
    source.write_text("ボムをドロップする。\nケーター卿が来た。\n", encoding="utf-8")
    prepared = mcp_extract.prepare_extraction()
    assert prepared["ok"] is True
    assert prepared["files"] == ["terms_01.txt"]
    assert prepared["chunks"]
    assert "严禁提炼" in prepared["prompt"]
    assert "去重参考词" in prepared["prompt"] or prepared["reference_glossary"]

    submitted = mcp_extract.submit_candidates(
        [
            {"kind": "character", "src": "新角色", "target": "新角色译名", "contexts": ["新角色"]},
            {"kind": "term", "src": "コスプレ", "target": "角色扮演", "contexts": ["コスプレ"]},
            {"kind": "character", "src": "ケーター卿", "target": "凯特阁下", "contexts": ["ケーター卿"]},
        ],
        doc_name="terms_01.txt",
    )
    assert submitted["added"] == 1
    assert submitted["filtered"] == 2
    staged = mcp_extract.list_staging()
    assert staged["counts"]["pending"] == 1
    candidate = staged["items"][0]
    updated = mcp_extract.update_staging(
        [{"id": candidate["id"], "status": "approved", "target": "定稿译名"}]
    )
    assert updated["updated"] == 1
    published = mcp_extract.publish_release()
    assert published["ok"] is True
    assert published["character_count"] == 3
    assert any(item["canonical"] == "新角色" for item in load_release(project_root)["characters"])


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

    got = mcp_extract.get_extract_task(init["task_id"])
    assert got["status"] == "completed"
    assert got["progress"]["done"] == 1
    assert mcp_extract.list_extract_tasks()["count"] == 1


def test_extract_completion_copies_source_to_translate_preserving_path(
    project_root: Path,
) -> None:
    relative = Path("01_角色图鉴") / "0001_テスト.txt"
    source = project_root / "input" / "to_extract" / relative
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("テストキャラの説明。\n", encoding="utf-8")

    init = mcp_extract.init_extract_task(
        source_files=str(relative), output_report=False
    )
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
    second = mcp_extract.init_extract_task(
        source_files=str(relative), output_report=False
    )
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
    assert init["total_chunks"] == 2

    first = mcp_extract.next_extract_step(init["task_id"], agent_id="agent-a")
    second = mcp_extract.next_extract_step(init["task_id"], agent_id="agent-b")
    assert first["chunk_id"] != second["chunk_id"]
    assert first["claim_token"] != second["claim_token"]

    waiting = mcp_extract.next_extract_step(init["task_id"], agent_id="agent-c")
    assert waiting["status"] == "waiting"

    mcp_extract.submit_extract_step(
        init["task_id"], [], claim_token=first["claim_token"]
    )
    submitted = mcp_extract.submit_extract_step(
        init["task_id"], [], claim_token=second["claim_token"]
    )
    assert submitted["status"] == "completed"
    assert mcp_extract.get_extract_task(init["task_id"])["progress"]["done"] == 2


def test_translate_mcp_task_state_machine(project_root: Path) -> None:
    source = project_root / "input" / "to_translate" / "task_story.txt"
    source.write_text("ボムをドロップ\n", encoding="utf-8")

    init = mcp_translate.init_translate_task(
        source_files="task_story.txt", scene="skill", output_report=False
    )
    assert init["task_id"].startswith("tr-")
    assert init["unit_count"] == 1

    step = mcp_translate.next_translate_step(init["task_id"])
    assert step["ok"] is True
    assert step["task_id"] == init["task_id"]
    assert "prompt" in step

    got = mcp_translate.get_translate_task(init["task_id"])
    assert got["task_id"] == init["task_id"]
    assert mcp_translate.list_translate_tasks()["count"] == 1


def test_mcp_call_tool_dispatch_smoke(project_root: Path) -> None:
    (project_root / "input" / "to_translate" / "empty.txt").write_text("テスト\n", encoding="utf-8")

    async def call() -> list:
        return await mcp_translate._call_tool("list_inbox", {})

    result = asyncio.run(call())
    assert result
    payload = json.loads(result[0].text)
    assert payload["ok"] is True
