from __future__ import annotations

import json
from pathlib import Path

from cf_translate import store
from cf_translate.paths import staging_context_sources_path


def _term_rows(root: Path) -> dict[str, dict]:
    return {item["src"]: item for item in store.load_release(root)["terms"]}


def test_context_sources_survive_release_write(project_root: Path) -> None:
    """写入词表后，语境来源仍在旁路表和历史行里。"""
    store.append_candidates(
        [
            {
                "category": "机制",
                "src": "テスト語",
                "target": "测试词",
                "contexts": ["テスト語の説明"],
                "context_sources": {"テスト語の説明": "01_机制/0001.json"},
                "status": "approved",
            }
        ],
        doc_name="01_机制/0001.json",
        root=project_root,
        apply_noise=False,
    )

    store.merge_staging_into_release(root=project_root)

    # release 不落审核元数据
    assert "context_sources" not in _term_rows(project_root)["テスト語"]

    # 旁路表保存来源
    sidecar = json.loads(
        staging_context_sources_path(project_root).read_text(encoding="utf-8")
    )
    assert sidecar["terms"]["テスト語"] == {"テスト語の説明": "01_机制/0001.json"}

    # 历史审定行重新带出来源
    rows = store._release_review_rows(project_root)
    row = next(item for item in rows if item["src"] == "テスト語")
    assert row["context_sources"] == {"テスト語の説明": "01_机制/0001.json"}


def test_context_sources_merge_new_context_for_existing_term(project_root: Path) -> None:
    """已有条目新增语境时，来源也要一起并入。"""
    store.save_release(
        store.load_release(project_root)["characters"],
        [
            {
                "src": "ボム",
                "target": "炸弹",
                "domain": "机制",
                "contexts": ["ボムを消す"],
                "context_sources": {"ボムを消す": "01_机制/0002.json"},
                "status": "approved",
            }
        ],
        store.load_release(project_root)["manifest"],
        root=project_root,
        bump=False,
    )
    store.reset_release_draft(project_root)

    store.append_candidates(
        [
            {
                "category": "机制",
                "src": "ボム",
                "target": "炸弹",
                "contexts": ["ボムで攻撃"],
                "context_sources": {"ボムで攻撃": "02_技能/0003.json"},
                "status": "approved",
            }
        ],
        doc_name="02_技能/0003.json",
        root=project_root,
        apply_noise=False,
    )
    store.merge_staging_into_release(root=project_root)

    sidecar = json.loads(
        staging_context_sources_path(project_root).read_text(encoding="utf-8")
    )
    assert sidecar["terms"]["ボム"] == {
        "ボムを消す": "01_机制/0002.json",
        "ボムで攻撃": "02_技能/0003.json",
    }
    rows = store._release_review_rows(project_root)
    row = next(item for item in rows if item["src"] == "ボム")
    assert row["context_sources"]["ボムで攻撃"] == "02_技能/0003.json"


def test_row_hash_ignores_context_sources() -> None:
    row = {"src": "ボム", "target": "炸弹", "contexts": ["ボム"]}
    assert store._row_hash(row) == store._row_hash(
        {**row, "context_sources": {"ボム": "01_机制/0001.json"}}
    )


def test_context_sources_pruned_for_deleted_item(project_root: Path) -> None:
    """条目从词库删除后，旁路表里的旧来源也要清掉。"""
    store.save_release(
        store.load_release(project_root)["characters"],
        [
            {
                "src": "消える語",
                "target": "消失词",
                "domain": "机制",
                "contexts": ["消える語の例"],
                "context_sources": {"消える語の例": "01_机制/0004.json"},
                "status": "approved",
            }
        ],
        store.load_release(project_root)["manifest"],
        root=project_root,
        bump=False,
    )
    store.delete_release_term("消える語", root=project_root)

    sidecar = json.loads(
        staging_context_sources_path(project_root).read_text(encoding="utf-8")
    )
    assert "消える語" not in sidecar["terms"]
