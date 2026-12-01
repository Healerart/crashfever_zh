from __future__ import annotations

from pathlib import Path

from cf_translate import store


def test_review_sorts_by_source_length(project_root: Path) -> None:
    result = store.list_review_items(sort="length", page_size=100, root=project_root)
    lengths = [len(str(item.get("src") or "")) for item in result["items"]]
    assert lengths == sorted(lengths)
    assert result["sort"] == "length"


def test_old_extract_sort_is_mapped_to_length(project_root: Path) -> None:
    result = store.list_review_items(sort="extract", page_size=100, root=project_root)
    assert result["sort"] == "length"