from __future__ import annotations

import json
from pathlib import Path

from cf_translate.store import (
    append_candidates,
    list_staging,
    list_translations,
    load_release,
    load_translation,
    publish_release,
    save_translation,
    update_staging,
)


def test_staging_append_merges_without_overwriting_manual_edits(project_root: Path) -> None:
    first = append_candidates(
        [
            {
                "kind": "term",
                "src": "ボム",
                "target": "炸弹",
                "contexts": ["ボムを消す"],
                "source_doc": "a.txt",
            },
            {
                "kind": "character",
                "src": "新角色",
                "target": "新角色译名",
                "contexts": ["新角色登场"],
                "source_doc": "a.txt",
            },
        ],
        root=project_root,
    )
    assert first["added"] == 2
    candidates = list_staging(root=project_root)["items"]
    term = next(item for item in candidates if item["src"] == "ボム")
    update_staging(
        [{"id": term["id"], "target": "爆弹（人工定稿）", "translation_note": "翻译备注"}],
        root=project_root,
    )

    second = append_candidates(
        [
            {
                "kind": "term",
                "src": "ボム",
                "target": "不要覆盖",
                "contexts": ["ボムを消す", "ボムを落とす"],
                "source_doc": "b.txt",
            }
        ],
        root=project_root,
    )
    assert second["merged"] == 1
    candidates = list_staging(root=project_root)["items"]
    term = next(item for item in candidates if item["category"] != "角色" and item["src"] == "ボム")
    assert term["target"] == "爆弹（人工定稿）"
    assert term["translation_note"] == "翻译备注"
    assert "note" not in term
    assert term["contexts"] == ["ボムを消す", "ボムを落とす"]
    assert term["source_doc"] == "a.txt；b.txt"


def test_noise_gate_blocks_all_forbidden_shapes(project_root: Path) -> None:
    items = [
        {"kind": "character", "src": "秀雅の郁香者 ケーター"},
        {"kind": "character", "src": "鎌振の定貌者"},
        {"kind": "character", "src": "ケーター卿"},
        {"kind": "term", "src": "コスプレ"},
        {"kind": "term", "src": "黄のヌルポン"},
        {"kind": "term", "src": "赤ボム"},
        {"kind": "term", "src": "攻撃力UP"},
    ]
    result = append_candidates(items, root=project_root)
    assert result["added"] == 0
    assert result["filtered"] == len(items)
    reasons = {item["src"]: item["noise_reason"] for item in result["rejected"]}
    assert "称号" in reasons["秀雅の郁香者 ケーター"]
    assert "敬称" in reasons["ケーター卿"]
    assert reasons["コスプレ"] == "日常通用词"
    assert "透明派生" in reasons["黄のヌルポン"]


def test_publish_release_incremental_merge_versions(project_root: Path) -> None:
    append_candidates(
        [
            {"kind": "character", "src": "新角色", "target": "新角色译名"},
            {
                "kind": "alias",
                "src": "新角",
                "target": "小新",
                "related_character": "新角色",
            },
            {"kind": "term", "src": "ハートパネル", "target": "心之面板", "domain": "机制"},
        ],
        root=project_root,
    )
    updates = [{"id": item["id"], "status": "approved"} for item in list_staging(root=project_root)["items"]]
    update_staging(updates, root=project_root)
    first = publish_release(root=project_root)
    assert first["version"] == "1.0.1"
    release = load_release(project_root)
    names = {item["canonical"] for item in release["characters"]}
    assert names >= {"ケーター", "新角色"}
    assert release["manifest"]["alias_count"] == 2
    assert release["manifest"]["term_count"] == 3

    # 再次发布只追加，不丢失已有词条，并递增 patch。
    append_candidates(
        [{"kind": "term", "src": "プロテクトブレイク", "target": "护盾破坏"}],
        root=project_root,
    )
    new_item = next(
        item for item in list_staging(root=project_root)["items"] if item["src"] == "プロテクトブレイク"
    )
    update_staging([{"id": new_item["id"], "status": "approved"}], root=project_root)
    second = publish_release(root=project_root)
    assert second["version"] == "1.0.2"
    release = load_release(project_root)
    assert any(item["canonical"] == "ケーター" and item["target"] == "凯特" for item in release["characters"])
    assert any(item["src"] == "プロテクトブレイク" for item in release["terms"])


def test_publish_never_creates_self_referential_alias(project_root: Path) -> None:
    append_candidates(
        [
            {
                "kind": "alias",
                "src": "ケーター",
                "target": "凯特",
                "related_character": "ケーター",
            }
        ],
        root=project_root,
        apply_noise=False,
    )
    item = list_staging(root=project_root)["items"][0]
    update_staging([{"id": item["id"], "status": "approved"}], root=project_root)
    result = publish_release(root=project_root)
    assert result["added_aliases"] == 0
    release = load_release(project_root)
    for character in release["characters"]:
        for alias in character["aliases"]:
            assert alias["src"] != character["canonical"]


def test_translation_append_preserves_other_units_and_replace_mode(project_root: Path) -> None:
    first = save_translation(
        "story_01",
        [
            {"unit_id": "u1", "source": "ボムをドロップ", "translation": "炸弹掉落"},
            {"unit_id": "u2", "source": "ケーター", "translation": "凯特"},
        ],
        scene="story",
        root=project_root,
    )
    assert first["unit_count"] == 2
    second = save_translation(
        "story_01",
        [
            {"unit_id": "u1", "source": "ボムをドロップ", "translation": "炸弹掉落！"},
            {"unit_id": "u3", "source": "カグツチ", "translation": "迦具土"},
        ],
        scene="story",
        mode="append",
        root=project_root,
    )
    assert second["unit_count"] == 3
    doc = load_translation("story_01", project_root)
    by_id = {unit["unit_id"]: unit for unit in doc["units"]}
    assert by_id["u1"]["translation"] == "炸弹掉落！"
    assert by_id["u2"]["translation"] == "凯特"
    assert by_id["u3"]["translation"] == "迦具土"
    assert (project_root / "output/translations/story_01.json").is_file()

    replaced = save_translation(
        "story_01",
        [{"unit_id": "u9", "source": "新しい", "translation": "新的"}],
        scene="story",
        mode="replace",
        root=project_root,
    )
    assert replaced["unit_count"] == 1
    assert load_translation("story_01", project_root)["units"][0]["unit_id"] == "u9"

def test_each_write_bumps_revision_and_data_revision(project_root: Path) -> None:
    from cf_translate.revision import current_revision
    from cf_translate.state_view import compute_data_revision

    revision_before = current_revision(project_root)
    digest_before = compute_data_revision(project_root)
    append_candidates(
        [{"kind": "term", "src": "新术语", "target": "新术语译名"}], root=project_root
    )
    assert current_revision(project_root) > revision_before
    digest_after = compute_data_revision(project_root)
    assert digest_after != digest_before
    save_translation(
        "doc_auto",
        [{"unit_id": "u1", "source": "ボム", "translation": "炸弹"}],
        root=project_root,
    )
    assert load_translation("doc_auto", project_root)["units"][0]["translation"] == "炸弹"
    assert compute_data_revision(project_root) != digest_after
    assert any(
        doc["doc_name"] == "doc_auto" for doc in list_translations(project_root)["documents"]
    )
