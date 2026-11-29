"""任务队列清理后的「仅成品」文档。

清理会删掉 data/runtime/translations 的中间产物，但成品留在 output/translations。
列表不能因此让文档凭空消失，也不能让点击时报「文档不存在」。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cf_translate import store
from cf_translate.paths import translations_dir, working_translations_dir


def _write_artifact(root: Path, doc_name: str, payload: dict) -> Path:
    path = translations_dir(root) / (doc_name + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _write_workspace(root: Path, doc_name: str, units: list[dict]) -> Path:
    path = working_translations_dir(root) / (doc_name + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"doc_name": doc_name, "units": units, "groups": []}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def test_artifact_only_document_listed(tmp_path: Path) -> None:
    """工作区清空但成品在 → 列表仍能列出，标 workspace_ready=False。"""
    _write_artifact(tmp_path, "ep/001", {"doc_name": "ep/001", "units": []})
    items = store.list_translations(tmp_path)["items"]
    assert len(items) == 1
    assert items[0]["doc_name"] == "ep/001"
    assert items[0]["workspace_ready"] is False
    assert items[0]["exported"] is True


def test_workspace_document_marked_ready(tmp_path: Path) -> None:
    """工作区有稿件 → workspace_ready=True。"""
    _write_workspace(tmp_path, "ep/001", [{"unit_id": "1", "source": "a", "translation": "b"}])
    items = store.list_translations(tmp_path)["items"]
    assert len(items) == 1
    assert items[0]["workspace_ready"] is True


def test_workspace_takes_precedence_over_artifact(tmp_path: Path) -> None:
    """两者都有时只出现一条，且以工作区为准（可继续编辑）。"""
    _write_workspace(tmp_path, "ep/001", [{"unit_id": "1", "source": "a", "translation": "b"}])
    _write_artifact(tmp_path, "ep/001", {"doc_name": "ep/001", "units": []})
    items = store.list_translations(tmp_path)["items"]
    assert len(items) == 1
    assert items[0]["workspace_ready"] is True


def test_load_view_raises_cleared_error_when_artifact_exists(tmp_path: Path) -> None:
    """只剩成品时读稿件抛 WorkspaceClearedError，带成品路径。"""
    artifact = _write_artifact(tmp_path, "ep/001", {"doc_name": "ep/001", "units": []})
    with pytest.raises(store.WorkspaceClearedError) as excinfo:
        store.load_translation_view("ep/001", tmp_path)
    assert excinfo.value.artifact_path == str(artifact)
    # 仍然兼容 FileNotFoundError 的捕获
    assert isinstance(excinfo.value, FileNotFoundError)


def test_load_view_raises_plain_notfound_when_nothing_left(tmp_path: Path) -> None:
    """成品也没了 → 普通 FileNotFoundError，不是 WorkspaceClearedError。"""
    with pytest.raises(FileNotFoundError) as excinfo:
        store.load_translation_view("ep/999", tmp_path)
    assert not isinstance(excinfo.value, store.WorkspaceClearedError)


def test_artifact_removed_document_disappears(tmp_path: Path) -> None:
    """成品删除后条目自动消失，不需要手动清理列表。"""
    artifact = _write_artifact(tmp_path, "ep/001", {"doc_name": "ep/001", "units": []})
    assert len(store.list_translations(tmp_path)["items"]) == 1
    artifact.unlink()
    assert store.list_translations(tmp_path)["items"] == []
