from __future__ import annotations

import json
from pathlib import Path

import pytest

from cf_translate import mcp_extract, mcp_translate, tasks
from cf_translate.paths import tasks_dir
from cf_translate.schema import now_iso


def _write_extract_task(root: Path, chunks: int = 2) -> str:
    task_id = "ext-test"
    task = {
        "task_id": task_id,
        "kind": "extract",
        "status": "in_progress",
        "step_index": 0,
        "candidate_total": 0,
        "task_name": "测试",
        "document_name": "测试",
        "source_files": ["x.json"],
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "chunks": [
            {
                "chunk_id": f"c{index}",
                "index": index,
                "text": f"テスト{index}",
                "source_doc": "x.json",
                "status": "pending",
                "reference_terms": [],
                "claim_token": "",
                "claimed_by": "",
                "claimed_at": "",
                "claim_expires_at": "",
            }
            for index in range(chunks)
        ],
    }
    path = tasks_dir(root) / f"{task_id}.json"
    path.write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")
    return task_id


def _write_translate_task(
    root: Path, profile_chunks: int = 2, groups: int = 2
) -> str:
    task_id = "tr-test"
    units = [
        {
            "unit_id": f"u{index}",
            "source": f"原文{index}",
            "source_doc": "x.json",
            "status": "pending",
        }
        for index in range(groups)
    ]
    task = {
        "task_id": task_id,
        "kind": "translate",
        "status": "profiling" if profile_chunks else "translating",
        "document_profile_enabled": bool(profile_chunks),
        "document_name": "测试",
        "source_files": ["x.json"],
        "source_sha256": "",
        "document_profile": {},
        "profile_index": 0,
        "translate_index": 0,
        "units": units,
        "analysis_chunks": [
            {
                "chunk_id": f"a{index}",
                "index": index,
                "text": f"分析{index}",
                "status": "pending",
                "profile_done": False,
                "claim_token": "",
                "claimed_by": "",
                "claimed_at": "",
                "claim_expires_at": "",
            }
            for index in range(profile_chunks)
        ],
        "groups": [
            {
                "group_id": f"g{index}",
                "index": index,
                "text": unit["source"],
                "unit_ids": [unit["unit_id"]],
                "unit_count": 1,
                "status": "pending",
                "translate_done": False,
                "claim_token": "",
                "claimed_at": "",
                "claim_expires_at": "",
            }
            for index, unit in enumerate(units)
        ],
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    path = tasks_dir(root) / f"{task_id}.json"
    path.write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")
    return task_id


def _read_task(root: Path, task_id: str) -> dict:
    return json.loads((tasks_dir(root) / f"{task_id}.json").read_text(encoding="utf-8"))


def test_extract_claim_is_per_chunk_and_token_is_required(project_root: Path) -> None:
    task_id = _write_extract_task(project_root, chunks=2)

    first = tasks.next_extract_step(task_id, root=project_root)
    second = tasks.next_extract_step(task_id, root=project_root)

    assert (first["step_index"], second["step_index"]) == (0, 1)
    assert first["claim_token"] and second["claim_token"]
    assert first["claim_token"] != second["claim_token"]
    assert tasks.next_extract_step(task_id, root=project_root)["status"] == "waiting"

    detail = tasks.get_extract_task(task_id, project_root)
    assert "claim_token" not in detail["chunks"][0]["claim"]

    with pytest.raises(ValueError, match="claim_token"):
        tasks.submit_extract_step(task_id, [], root=project_root)

    assert (
        tasks.submit_extract_step(
            task_id, [], root=project_root, claim_token=first["claim_token"]
        )["status"]
        == "in_progress"
    )
    # 同一 token 重复提交：切块已提交，凭证失效。
    with pytest.raises(ValueError, match="领取凭证无效"):
        tasks.submit_extract_step(
            task_id, [], root=project_root, claim_token=first["claim_token"]
        )

    assert (
        tasks.submit_extract_step(
            task_id, [], root=project_root, claim_token=second["claim_token"]
        )["status"]
        == "completed"
    )
    assert tasks.next_extract_step(task_id, root=project_root)["status"] == "completed"


def test_extract_list_hides_fully_claimed_task(project_root: Path) -> None:
    task_id = _write_extract_task(project_root, chunks=1)
    tasks.next_extract_step(task_id, root=project_root)

    raw = tasks.list_extract_tasks(project_root)
    hidden = mcp_extract._compact_list_extract_tasks(raw, limit=10)
    assert hidden["matched"] == 1
    assert hidden["occupied"] == 1
    assert hidden["available"] == 0
    assert hidden["tasks"] == []

    full = mcp_extract._compact_list_extract_tasks(
        raw, limit=10, include_claimed=True
    )
    assert len(full["tasks"]) == 1
    assert full["available"] == 0

    exact = mcp_extract._compact_list_extract_tasks(raw, limit=10, task_id=task_id)
    assert len(exact["tasks"]) == 1


def test_translate_profile_is_single_holder_then_groups_are_parallel(
    project_root: Path,
) -> None:
    task_id = _write_translate_task(project_root, profile_chunks=2, groups=2)

    first = tasks.next_translate_step(task_id, root=project_root)
    assert first["phase"] == "profile"
    assert first["claim_token"]
    assert tasks.next_translate_step(task_id, root=project_root)["status"] == "waiting"

    with pytest.raises(ValueError, match="claim_token"):
        tasks.submit_profile_step(
            task_id, {"story_theme": "测试"}, root=project_root
        )

    submitted = tasks.submit_profile_step(
        task_id,
        {"story_theme": "测试"},
        root=project_root,
        claim_token=first["claim_token"],
    )
    assert submitted["status"] == "profiling"
    assert submitted["profile_index"] == 1
    # 提交单块不释放：整段档案仍由同一 token 持有。
    assert _read_task(project_root, task_id)["claim"]["token"] == first["claim_token"]
    assert tasks.next_translate_step(task_id, root=project_root)["status"] == "waiting"

    second = tasks.next_translate_step(
        task_id, root=project_root, claim_token=first["claim_token"]
    )
    assert second["profile_index"] == 1
    assert second["claim_token"] == first["claim_token"]

    finished = tasks.submit_profile_step(
        task_id,
        {"story_theme": "测试"},
        root=project_root,
        claim_token=first["claim_token"],
    )
    assert finished["status"] == "translating"
    assert _read_task(project_root, task_id)["claim"] == {}

    group_one = tasks.next_translate_step(task_id, root=project_root)
    group_two = tasks.next_translate_step(task_id, root=project_root)
    assert {group_one["group"]["group_id"], group_two["group"]["group_id"]} == {
        "g0",
        "g1",
    }
    assert group_one["claim_token"] != group_two["claim_token"]
    assert tasks.next_translate_step(task_id, root=project_root)["status"] == "waiting"

    with pytest.raises(ValueError, match="claim_token"):
        tasks.submit_translate_step(
            task_id,
            [{"unit_id": "u0", "translation": "译文0"}],
            root=project_root,
            force=True,
        )

    assert (
        tasks.submit_translate_step(
            task_id,
            [{"unit_id": "u0", "translation": "译文0"}],
            root=project_root,
            force=True,
            claim_token=group_one["claim_token"],
        )["status"]
        == "translating"
    )
    with pytest.raises(ValueError, match="领取凭证无效"):
        tasks.submit_translate_step(
            task_id,
            [{"unit_id": "u0", "translation": "译文0"}],
            root=project_root,
            force=True,
            claim_token=group_one["claim_token"],
        )

    assert (
        tasks.submit_translate_step(
            task_id,
            [{"unit_id": "u1", "translation": "译文1"}],
            root=project_root,
            force=True,
            claim_token=group_two["claim_token"],
        )["status"]
        == "completed"
    )


def test_translate_list_hides_claimed_profile_task(project_root: Path) -> None:
    task_id = _write_translate_task(project_root, profile_chunks=1, groups=1)
    tasks.next_translate_step(task_id, root=project_root)

    hidden = mcp_translate.list_translate_tasks(
        root=str(project_root), include_claimed=False
    )
    assert hidden["matched"] == 1
    assert hidden["occupied"] == 1
    assert hidden["available"] == 0
    assert hidden["tasks"] == []

    full = mcp_translate.list_translate_tasks(
        root=str(project_root), include_claimed=True
    )
    assert len(full["tasks"]) == 1
    assert full["available"] == 0
