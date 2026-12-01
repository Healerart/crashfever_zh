from __future__ import annotations

from pathlib import Path

from cf_translate import store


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