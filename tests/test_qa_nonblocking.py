from __future__ import annotations

import json
from pathlib import Path

from cf_translate import tasks
from cf_translate.paths import tasks_dir
from cf_translate.schema import now_iso


def _task(root: Path, source: str = "ケーターが来た") -> str:
    task_id = "tr-qa-soft"
    task = {
        "task_id": task_id,
        "kind": "translate",
        "status": "translating",
        "document_profile_enabled": False,
        "document_name": "软校验",
        "source_files": ["x.json"],
        "source_sha256": "",
        "document_profile": {},
        "profile_index": -1,
        "translate_index": 0,
        "units": [
            {
                "unit_id": "u0",
                "source": source,
                "source_doc": "x.json",
                "status": "pending",
            }
        ],
        "analysis_chunks": [],
        "groups": [
            {
                "group_id": "g_001",
                "index": 0,
                "unit_ids": ["u0"],
                "unit_count": 1,
                "char_count": 7,
                "status": "pending",
                "profile_done": True,
                "translate_done": False,
                "qa_rejected": False,
                "claim_token": "",
                "claimed_by": "",
                "claimed_at": "",
                "claim_expires_at": "",
            }
        ],
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "report_files": {},
        "match_summary": {},
        "translation_doc": "",
    }
    (tasks_dir(root) / f"{task_id}.json").write_text(
        json.dumps(task, ensure_ascii=False), encoding="utf-8"
    )
    return task_id


def _saved(root: Path, task_id: str) -> dict:
    return json.loads((tasks_dir(root) / f"{task_id}.json").read_text(encoding="utf-8"))


def test_first_submit_only_runs_qa_then_confirm_writes(project_root: Path) -> None:
    task_id = _task(project_root)
    token = tasks.next_translate_step(task_id, root=project_root)["claim_token"]

    pending = tasks.submit_translate_step(
        task_id,
        units=[{"unit_id": "u0", "translation": "他来了"}],
        claim_token=token,
        root=project_root,
    )
    assert pending["ok"] is True
    assert pending["status"] == "qa_pending"
    assert pending["warning_count"] == 1
    assert pending["qa_flagged"][0]["unit_id"] == "u0"

    untouched = _saved(project_root, task_id)
    assert untouched["units"][0].get("translation", "") == ""
    assert untouched["units"][0]["status"] == "pending"
    assert untouched["groups"][0]["translate_done"] is False

    done = tasks.submit_translate_step(
        task_id,
        units=[{"unit_id": "u0", "translation": "凯特来了"}],
        claim_token=token,
        confirm=True,
        root=project_root,
    )
    assert done["ok"] is True
    assert done["status"] == "completed"
    assert done["warning_count"] == 0

    saved = _saved(project_root, task_id)
    assert saved["units"][0]["translation"] == "凯特来了"
    assert saved["groups"][0]["translate_done"] is True


def test_clean_first_submit_writes_without_extra_round_trip(project_root: Path) -> None:
    task_id = _task(project_root)
    token = tasks.next_translate_step(task_id, root=project_root)["claim_token"]

    result = tasks.submit_translate_step(
        task_id,
        units=[{"unit_id": "u0", "translation": "凯特来了"}],
        claim_token=token,
        root=project_root,
    )
    assert result["status"] == "completed"
    assert result["warning_count"] == 0
    assert _saved(project_root, task_id)["units"][0]["translation"] == "凯特来了"