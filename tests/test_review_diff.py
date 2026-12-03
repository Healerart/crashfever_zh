"""审定页「改动前值」与「改原文」的回归测试。

历史条目改动以后，审定页要靠 ``_edit_before`` 在卡片上显示「原 … → …」。
这里锁住三件事：

* 改过哪个字段就只记哪个字段的旧值；
* 只改语境也算改动；
* 改原文（``src``）算「变更一条」，不能显示成「新增 + 删除」，也不能被
  外部词库同步复活成两条。
"""

from __future__ import annotations

import json
from pathlib import Path

from cf_translate import store


def _review_row(root: Path, src: str) -> dict | None:
    for row in store.all_review_rows(root, include_deleted=True):
        if store.clean_text(row.get("src")) == src:
            return row
    return None


def _save(root: Path, **item) -> dict:
    payload = {
        "origin": "history",
        "ambiguous_reason": "",
        "status": "approved",
        **item,
    }
    return store.save_review_item(payload, root=root)


def test_edit_records_only_changed_field(project_root: Path) -> None:
    _save(
        project_root,
        category="机制",
        src="ボム",
        old_src="ボム",
        old_category="机制",
        target="爆弹",
    )

    row = _review_row(project_root, "ボム")
    assert row is not None
    assert row["_edit_action"] == "update"
    assert row["_edit_before"] == {"target": "炸弹"}


def test_contexts_only_change_is_reported(project_root: Path) -> None:
    _save(
        project_root,
        category="机制",
        src="ボム",
        old_src="ボム",
        old_category="机制",
        target="炸弹",
        contexts=["ボムを消す", "ボムが降ってくる"],
    )

    row = _review_row(project_root, "ボム")
    assert row is not None
    assert row["_edit_action"] == "update"
    assert row["_edit_before"]["contexts"] == []
    counts = store.list_review_items(diff="changed", root=project_root)["diff_counts"]
    assert counts["changed"] == 1


def test_unchanged_row_is_not_marked(project_root: Path) -> None:
    _save(
        project_root,
        category="机制",
        src="ボム",
        old_src="ボム",
        old_category="机制",
        target="炸弹",
    )

    row = _review_row(project_root, "ボム")
    assert row is not None
    assert row.get("_edit_action") is None
    counts = store.list_review_items(diff="changed", root=project_root)["diff_counts"]
    assert counts["changed"] == 0


def test_rename_is_update_not_new(project_root: Path) -> None:
    _save(
        project_root,
        category="机制",
        src="ボム改",
        old_src="ボム",
        old_category="机制",
        target="炸弹",
    )

    row = _review_row(project_root, "ボム改")
    assert row is not None
    # 改了原文但仍认得出旧基线 → 是「改动」，不是「词库无此条」。
    assert row["_edit_action"] == "update"
    assert not row.get("_is_new")
    assert row["_edit_before"] == {"src": "ボム"}

    counts = store.list_review_items(diff="changed", root=project_root)["diff_counts"]
    assert counts == {"changed": 1, "added": 0, "deleted": 0}


def test_rename_counts_as_one_update_when_merging(project_root: Path) -> None:
    _save(
        project_root,
        category="机制",
        src="ボム改",
        old_src="ボム",
        old_category="机制",
        target="炸弹",
    )

    preview = store.preview_merge(root=project_root)
    assert len(preview["edited"]["added"]) == 0
    assert len(preview["edited"]["deleted"]) == 0
    assert [item["src"] for item in preview["edited"]["updated"]] == ["ボム改"]


def test_rename_survives_release_sync(project_root: Path) -> None:
    _save(
        project_root,
        category="机制",
        src="ボム改",
        old_src="ボム",
        old_category="机制",
        target="炸弹",
    )

    # 制造一次「外部词库变了」：指纹对不上就会触发三方合并。
    path = store.release_draft_path(project_root)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["base_fingerprint"] = [["forced", "mismatch"]]
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    draft = store.load_release_draft(project_root)
    names = [store.clean_text(item.get("src")) for item in draft["terms"]]
    assert "ボム改" in names
    # 旧原文不能因为我们按旧键回填而复活成第二条。
    assert "ボム" not in names


def test_publish_does_not_leak_internal_keys(project_root: Path) -> None:
    _save(
        project_root,
        category="机制",
        src="ボム改",
        old_src="ボム",
        old_category="机制",
        target="炸弹",
    )

    store.publish_release("patch", root=project_root)
    release = store.load_release(project_root)
    for item in release["terms"] + release["characters"]:
        assert "_src_from" not in item
        assert "_deleted" not in item
        assert "context_sources" not in item
    srcs = [store.clean_text(item.get("src")) for item in release["terms"]]
    assert "ボム改" in srcs and "ボム" not in srcs