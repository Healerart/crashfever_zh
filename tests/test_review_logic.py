from __future__ import annotations

from pathlib import Path

from cf_translate import store
from cf_translate.review_logic import merge_review_fields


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