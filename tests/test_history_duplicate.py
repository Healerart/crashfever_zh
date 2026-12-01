from __future__ import annotations

from pathlib import Path

import pytest

from cf_translate import store


def test_rename_to_existing_term_is_rejected(project_root: Path) -> None:
    store.save_release_item(
        {"category": "专名", "src": "エナドリ", "target": "能量饮料"},
        root=project_root,
    )
    store.save_release_item(
        {"category": "专名", "src": "[毎月]エナドリ", "target": "[每月]能量饮料"},
        root=project_root,
    )

    with pytest.raises(ValueError, match="原文已存在：エナドリ"):
        store.save_release_item(
            {
                "category": "专名",
                "src": "エナドリ",
                "old_src": "[毎月]エナドリ",
                "target": "[每月]能量饮料",
            },
            root=project_root,
        )