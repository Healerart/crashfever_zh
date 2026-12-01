from __future__ import annotations

from pathlib import Path

from cf_translate import store
from cf_translate.review_logic import find_duplicate, merge_review_fields


def test_deleted_tombstone_is_not_a_duplicate() -> None:
    active = {"category": "专名", "src": "エナドリ", "target": "能量饮料"}
    rows = [{"category": "专名", "src": "エナドリ", "target": "能量饮料", "_deleted": True}, active]
    assert find_duplicate(rows, "专名", "エナドリ") is active


def test_history_lookup_prefers_active_row_over_tombstone() -> None:
    active = {"src": "エナドリ", "target": "[每月]能量饮料", "domain": "专名"}
    draft = {
        "characters": [],
        "terms": [
            {"src": "エナドリ", "target": "能量饮料", "domain": "专名", "_deleted": True},
            active,
        ],
    }
    _, row = store._find_draft_row(draft, "专名", "エナドリ")
    assert row is active


def test_batch_delete_marks_draft_only(project_root: Path) -> None:
    result = store.delete_history_items(
        [
            {"category": "机制", "src": "ボム"},
            {"category": "机制", "src": "ドロップ"},
            {"category": "机制", "src": "不存在"},
        ],
        root=project_root,
    )

    assert result["deleted"] == 2
    assert [item["src"] for item in result["missing"]] == ["不存在"]

    draft = store.load_release_draft(project_root)
    tombstoned = {row["src"] for row in draft["terms"] if row.get("_deleted")}
    assert {"ボム", "ドロップ"} <= tombstoned

    release = store.load_release(project_root)
    assert {row["src"] for row in release["terms"]} >= {"ボム", "ドロップ"}
    assert all(not row.get("_deleted") for row in release["terms"])


def test_merge_moves_single_reason_to_note() -> None:
    fields = merge_review_fields(
        {},
        {"target": "能量饮料", "ambiguous_reason": "统一译能量饮料"},
        category="专名",
        src="エナドリ",
        default_status="pending",
    )
    assert fields["ambiguous_reason"] == ""
    assert fields["translation_note"] == "统一译能量饮料"


def test_merge_explicit_empty_note_clears_old_note() -> None:
    fields = merge_review_fields(
        {"target": "能量饮料", "translation_note": "旧备注", "status": "approved"},
        {"translation_note": ""},
        category="专名",
        src="エナドリ",
        default_status="pending",
    )
    assert fields["translation_note"] == ""
    assert fields["status"] == "approved"


def test_staging_rename_to_existing_src_is_rejected(project_root: Path) -> None:
    first = store.add_candidate(
        {"category": "专名", "src": "エナドリ", "target": "能量饮料"},
        root=project_root,
    )["candidate"]
    second = store.add_candidate(
        {"category": "专名", "src": "[毎月]エナドリ", "target": "[每月]能量饮料"},
        root=project_root,
    )["candidate"]

    result = store.update_candidates(
        [
            {
                "id": second["id"],
                "category": "专名",
                "src": "エナドリ",
                "target": "[每月]能量饮料",
            }
        ],
        root=project_root,
    )

    assert result["ok"] is False
    assert any("重复草稿：エナドリ" in error for error in result["errors"])
    assert first["src"] == "エナドリ"