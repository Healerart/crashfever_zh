from __future__ import annotations

from pathlib import Path

from cf_translate.extractor import (
    iter_source_files,
    prepare_extraction_payload,
)


def test_extraction_scans_nested_inbox_with_relative_sources(project_root: Path) -> None:
    nested = project_root / "input" / "to_extract" / "01_角色图鉴"
    nested.mkdir(parents=True, exist_ok=True)
    (nested / "0001_ジェリー.json").write_text(
        '{"name":"ジェリー","comment":"全体に赤属性の小ダメージ"}',
        encoding="utf-8",
    )
    story = project_root / "input" / "to_extract" / "06_剧情故事"
    story.mkdir(parents=True, exist_ok=True)
    (story / "0001_開始.txt").write_text("ケーターが来た。", encoding="utf-8")

    files = iter_source_files(project_root / "input" / "to_extract")
    assert [path.name for path in files] == ["0001_ジェリー.json", "0001_開始.txt"]

    payload = prepare_extraction_payload(root=project_root)
    assert payload["ok"] is True
    assert payload["files"] == ["01_角色图鉴/0001_ジェリー.json", "06_剧情故事/0001_開始.txt"]
    assert payload["total_files"] == 2
    assert payload["truncated"] is False
    source_docs = {chunk["source_doc"] for chunk in payload["chunks"]}
    assert source_docs == {"01_角色图鉴/0001_ジェリー.json", "06_剧情故事/0001_開始.txt"}

    single = prepare_extraction_payload("06_剧情故事/0001_開始.txt", root=project_root)
    assert single["files"] == ["06_剧情故事/0001_開始.txt"]
    assert single["chunks"][0]["source_doc"] == "06_剧情故事/0001_開始.txt"