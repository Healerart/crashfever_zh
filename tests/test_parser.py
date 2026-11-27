from __future__ import annotations

import json
from pathlib import Path

from cf_translate.parser import (
    extract_clean_chunks,
    parse_document,
    protect_text,
    rebuild_json,
    restore_protected,
)


def test_protect_and_restore_url_html_image_and_placeholder() -> None:
    source = "来て https://example.test/a?x=1 <b>ボム</b> ![图](https://img.test/a.png) {0} %s {{name}}"
    masked, mapping = protect_text(source)
    assert "https://example.test" not in masked
    assert "<b>" not in masked
    assert "![图]" not in masked
    assert "{0}" not in masked
    assert len(mapping) >= 5
    assert restore_protected(masked, mapping) == source


def test_parse_json_collects_translatable_fields_with_paths(tmp_path: Path) -> None:
    payload = {
        "story": [
            {
                "id": "s001",
                "message": "ボムを {0} 個ドロップ",
                "image": "https://cdn.example.test/bg.png",
            }
        ],
        "skill": {"name": "ハートパネル", "description": "<b>ダメージ</b>"},
    }
    path = tmp_path / "script.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    units = parse_document(path)
    by_source = {unit["source"]: unit for unit in units}
    assert "ボムを {0} 個ドロップ" in by_source
    assert "ハートパネル" in by_source
    assert "<b>ダメージ</b>" in by_source
    assert by_source["ボムを {0} 個ドロップ"]["json_path"] == ["story", 0, "message"]
    assert all(unit["json_path"] != ["story", 0, "image"] for unit in units)
    assert "⟦CFP" in by_source["ボムを {0} 個ドロップ"]["text"]
    assert "{0}" not in by_source["ボムを {0} 個ドロップ"]["text"]


def test_rebuild_json_preserves_mapping_and_original(tmp_path: Path) -> None:
    payload = {"story": [{"message": "ボム"}, {"message": "ドロップ"}]}
    path = tmp_path / "script.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    units = parse_document(path)
    translations = {unit["unit_id"]: f"译:{unit['source']}" for unit in units}
    rebuilt = rebuild_json(payload, units, translations)
    assert rebuilt["story"][0]["message"] == "译:ボム"
    assert rebuilt["story"][1]["message"] == "译:ドロップ"
    assert payload["story"][0]["message"] == "ボム"


def test_parse_text_and_chunks_are_balanced(tmp_path: Path) -> None:
    text = "\n".join("ボムをドロップする。" * 3 for _ in range(80))
    path = tmp_path / "story.txt"
    path.write_text(text, encoding="utf-8")
    units = parse_document(path)
    assert len(units) == 80
    chunks = extract_clean_chunks(path, max_chunk_chars=100)
    assert chunks
    assert all(chunk["char_count"] <= 100 for chunk in chunks)
    assert chunks[0]["source_doc"] == "story.txt"
    assert all("chunk_id" in chunk for chunk in chunks)
