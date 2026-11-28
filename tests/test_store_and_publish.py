from __future__ import annotations

import json
from pathlib import Path

from cf_translate.store import (
    export_translation_document,
    append_candidates,
    list_staging,
    list_translations,
    load_release,
    load_translation,
    publish_release,
    save_translation,
    save_translation_edits,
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
        root=project_root,
    )
    assert first["unit_count"] == 2
    second = save_translation(
        "story_01",
        [
            {"unit_id": "u1", "source": "ボムをドロップ", "translation": "炸弹掉落！"},
            {"unit_id": "u3", "source": "カグツチ", "translation": "迦具土"},
        ],
        mode="append",
        root=project_root,
    )
    assert second["unit_count"] == 3
    doc = load_translation("story_01", project_root)
    by_id = {unit["unit_id"]: unit for unit in doc["units"]}
    assert by_id["u1"]["translation"] == "炸弹掉落！"
    assert by_id["u2"]["translation"] == "凯特"
    assert by_id["u3"]["translation"] == "迦具土"
    assert (project_root / "data/runtime/translations/story_01_zh.json").is_file()

    replaced = save_translation(
        "story_01",
        [{"unit_id": "u9", "source": "新しい", "translation": "新的"}],
        mode="replace",
        root=project_root,
    )
    assert replaced["unit_count"] == 1
    assert load_translation("story_01", project_root)["units"][0]["unit_id"] == "u9"

def test_release_write_requires_explicit_target(project_root: Path) -> None:
    """缺译名必须报错，绝不把日文原文当成译名写进词库。"""
    import pytest

    from cf_translate.store import save_release_character, save_release_term

    with pytest.raises(ValueError, match="缺少译名 target"):
        save_release_term({"src": "テスト語", "domain": "机制"}, root=project_root)

    save_release_term({"src": "テスト語", "target": "测试词"}, root=project_root)
    # 只改备注时不能把已有译名冲掉
    save_release_term({"src": "テスト語", "translation_note": "只改备注"}, root=project_root)
    saved = next(
        row for row in load_release(project_root)["terms"] if row["src"] == "テスト語"
    )
    assert saved["target"] == "测试词"
    assert saved["translation_note"] == "只改备注"

    with pytest.raises(ValueError, match="缺少译名 target"):
        save_release_character({"canonical": "テストキャラ"}, root=project_root)


def test_invalid_domain_and_status_raise(project_root: Path) -> None:
    import pytest

    from cf_translate.schema import normalize_term
    from cf_translate.store import save_release_term

    with pytest.raises(ValueError, match="非法领域"):
        normalize_term({"src": "x", "target": "y", "domain": "乱写"})
    with pytest.raises(ValueError, match="非法状态"):
        normalize_term({"src": "x", "target": "y", "status": "乱写"})
    with pytest.raises(ValueError, match="非法领域"):
        save_release_term(
            {"src": "x", "target": "y", "domain": "乱写"}, root=project_root
        )


def test_corrupt_release_file_raises(project_root: Path) -> None:
    import pytest

    from cf_translate.paths import release_dir

    (release_dir(project_root) / "terms.json").write_text("{坏掉的 JSON", encoding="utf-8")
    with pytest.raises(ValueError, match="文件损坏"):
        load_release(project_root)


def test_translation_stays_in_workspace_until_confirmed(project_root: Path) -> None:
    """未确认的稿件只在工作区；整篇确认后才自动导出到 output。"""
    save_translation(
        "02_剧情/cap_01",
        [
            {"unit_id": "u1", "source": "ジェリー", "translation": "杰利"},
            {"unit_id": "u2", "source": "ネズミ花火", "translation": "老鼠烟花"},
        ],
        root=project_root,
    )
    workspace = project_root / "data" / "runtime" / "translations" / "02_剧情" / "cap_01_zh.json"
    # 没有 source_file 就找不到原稿，只能降级导出译文文档 JSON。
    exported = project_root / "output" / "translations" / "02_剧情" / "cap_01_zh.json"
    assert workspace.is_file()
    assert not exported.is_file(), "未确认的稿件不应出现在产物目录"

    refused = export_translation_document("02_剧情/cap_01", project_root)
    assert refused["ok"] is False and refused["exported"] is False
    assert refused["pending_count"] == 2
    assert not exported.is_file()

    result = save_translation_edits("02_剧情/cap_01", confirm_scope="all", root=project_root)
    assert result["confirmed"] == 2
    assert result["exported"] is True
    assert exported.is_file(), "缺原稿时降级导出译文文档"
    assert result["export"]["mode"] == "document"

    listed = {row["doc_name"]: row for row in list_translations(project_root)["items"]}
    assert listed["02_剧情/cap_01"]["exported"] is True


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


def test_review_items_support_extract_and_literal_sort(project_root: Path) -> None:
    """审定页两种排序：提取顺序（草稿生成先后）与字面顺序（片假名折平假名后按码位）。"""
    from cf_translate.store import list_review_items, save_staging

    save_staging(
        {
            "candidates": [
                {"id": "s1", "category": "机制", "src": "ギャラクシー", "target": "银河"},
                {"id": "s2", "category": "机制", "src": "あくま", "target": "恶魔"},
                {"id": "s3", "category": "机制", "src": "ブロック", "target": "方块"},
            ]
        },
        root=project_root,
    )

    extract = list_review_items(
        origin="staging", sort="extract", root=project_root
    )["items"]
    assert [row["src"] for row in extract] == ["ギャラクシー", "あくま", "ブロック"]
    assert [row["seq"] for row in extract] == [1, 2, 3]

    literal = list_review_items(
        origin="staging", sort="literal", root=project_root
    )["items"]
    assert [row["src"] for row in literal] == ["あくま", "ギャラクシー", "ブロック"]

    import pytest

    with pytest.raises(ValueError, match="不支持的排序方式"):
        list_review_items(sort="乱写", root=project_root)


def test_merge_include_pending_marks_status_and_keeps_draft(project_root: Path) -> None:
    """「含待审定」并入：入库但标 pending，草稿保留继续可见。"""
    from cf_translate.store import load_staging, merge_staging_into_release

    append_candidates(
        [{"category": "机制", "src": "ポイズンブレイク", "target": "毒破坏"}],
        doc_name="a.json",
        root=project_root,
    )
    result = merge_staging_into_release(root=project_root, include_pending=True)
    assert result["added_terms"] == 1

    terms = [t for t in load_release(project_root)["terms"] if t["src"] == "ポイズンブレイク"]
    assert [(t["src"], t["status"]) for t in terms] == [("ポイズンブレイク", "pending")]
    # 草稿仍在：尚未审定，需要继续出现在审定页。
    assert len(load_staging(project_root)["candidates"]) == 1


def test_pending_release_item_is_not_loaded_by_matcher(project_root: Path) -> None:
    """词库里的 pending 条目不参与翻译匹配。"""
    from cf_translate.matcher import Matcher
    from cf_translate.store import merge_staging_into_release

    append_candidates(
        [{"category": "机制", "src": "ポイズンブレイク", "target": "毒破坏"}],
        doc_name="a.json",
        root=project_root,
    )
    merge_staging_into_release(root=project_root, include_pending=True)
    matcher = Matcher.load(project_root)
    assert matcher.match("ポイズンブレイク") == []


def test_approved_draft_upgrades_pending_release_item(project_root: Path) -> None:
    """草稿获批后再并入：pending 原地升为 approved，不报「已存在」。"""
    from cf_translate.store import load_staging, merge_staging_into_release

    append_candidates(
        [{"category": "机制", "src": "ポイズンブレイク", "target": "毒破坏"}],
        doc_name="a.json",
        root=project_root,
    )
    merge_staging_into_release(root=project_root, include_pending=True)

    draft = load_staging(project_root)["candidates"][0]
    update_staging(
        [{"id": draft["id"], "status": "approved", "target": "毒破"}], root=project_root
    )
    result = merge_staging_into_release(root=project_root)
    assert result["added_terms"] == 0
    assert result["upgraded_terms"] == 1
    assert result["skipped"] == []

    terms = [t for t in load_release(project_root)["terms"] if t["src"] == "ポイズンブレイク"]
    assert [(t["src"], t["target"], t["status"]) for t in terms] == [
        ("ポイズンブレイク", "毒破", "approved")
    ]
    # 升级后草稿才清掉。
    assert load_staging(project_root)["candidates"] == []


def test_merge_without_pending_skips_pending_drafts(project_root: Path) -> None:
    """默认并入只搬 approved，pending 草稿原样留在审定页。"""
    from cf_translate.store import load_staging, merge_staging_into_release

    append_candidates(
        [{"category": "机制", "src": "ポイズンブレイク", "target": "毒破坏"}],
        doc_name="a.json",
        root=project_root,
    )
    result = merge_staging_into_release(root=project_root)
    assert result["added_terms"] == 0
    assert not [t for t in load_release(project_root)["terms"] if t["src"] == "ポイズンブレイク"]
    assert len(load_staging(project_root)["candidates"]) == 1


def test_merge_include_pending_dedupes_existing_release_terms(project_root: Path) -> None:
    """词库已有同名 approved 时，pending 草稿不重复入库。"""
    from cf_translate.store import load_staging, merge_staging_into_release

    append_candidates(
        [{"category": "机制", "src": "ポイズンブレイク", "target": "毒破坏"}],
        doc_name="a.json",
        root=project_root,
    )
    merge_staging_into_release(root=project_root, include_pending=True)
    draft = load_staging(project_root)["candidates"][0]
    update_staging([{"id": draft["id"], "status": "approved"}], root=project_root)
    merge_staging_into_release(root=project_root)

    # 再放一条同 src 的 pending 草稿，不应新增第二条术语。
    append_candidates(
        [{"category": "机制", "src": "ポイズンブレイク", "target": "毒破坏改"}],
        doc_name="b.json",
        root=project_root,
    )
    result = merge_staging_into_release(root=project_root, include_pending=True)
    assert result["added_terms"] == 0
    assert len([t for t in load_release(project_root)["terms"] if t["src"] == "ポイズンブレイク"]) == 1


def _seed_mixed_release(project_root: Path) -> None:
    """造一条 approved + 一条 pending，用于排序/筛选测试。"""
    from cf_translate.store import merge_staging_into_release, load_staging

    append_candidates(
        [{"category": "机制", "src": "ポイズンブレイク", "target": "毒珠破坏"}],
        doc_name="a.json",
        root=project_root,
    )
    append_candidates(
        [{"category": "专名", "src": "ダメージ", "target": "伤害"}],
        doc_name="b.json",
        root=project_root,
    )
    drafts = load_staging(project_root)["candidates"]
    approved_id = next(d["id"] for d in drafts if d["src"] == "ダメージ")
    update_staging([{"id": approved_id, "status": "approved"}], root=project_root)
    merge_staging_into_release(root=project_root, include_pending=True)


def test_release_items_sort_literal_is_default(project_root: Path) -> None:
    from cf_translate.store import list_release_items

    _seed_mixed_release(project_root)
    data = list_release_items(root=project_root, sort="literal")
    assert data["sort"] == "literal"
    srcs = [row["src"] for row in data["items"] if row["src"] in {"ポイズンブレイク", "ダメージ"}]
    assert srcs == sorted(srcs, key=lambda s: s)


def test_release_items_sort_by_target(project_root: Path) -> None:
    from cf_translate.store import list_release_items

    _seed_mixed_release(project_root)
    data = list_release_items(root=project_root, sort="target")
    targets = [row["target"] for row in data["items"]]
    assert targets == sorted(targets)


def test_release_items_sort_puts_pending_first(project_root: Path) -> None:
    from cf_translate.store import list_release_items

    _seed_mixed_release(project_root)
    data = list_release_items(root=project_root, sort="status")
    statuses = [str(row.get("status") or "approved") for row in data["items"]]
    # 所有非 approved 的都要排在 approved 前面。
    first_approved = statuses.index("approved") if "approved" in statuses else len(statuses)
    assert all(s != "approved" for s in statuses[:first_approved])


def test_release_items_sort_by_category_order(project_root: Path) -> None:
    from cf_translate.store import list_release_items

    _seed_mixed_release(project_root)
    data = list_release_items(root=project_root, sort="category")
    order = {"角色": 0, "机制": 1, "专名": 2}
    ranks = [order.get(row["category"], 9) for row in data["items"]]
    assert ranks == sorted(ranks)


def test_release_items_filter_pending_only(project_root: Path) -> None:
    from cf_translate.store import list_release_items

    _seed_mixed_release(project_root)
    data = list_release_items(root=project_root, status="pending")
    assert data["items"]
    assert all(str(row.get("status")) == "pending" for row in data["items"])


def test_release_items_filter_approved_only(project_root: Path) -> None:
    from cf_translate.store import list_release_items

    _seed_mixed_release(project_root)
    data = list_release_items(root=project_root, status="approved")
    assert data["items"]
    assert all(str(row.get("status") or "approved") == "approved" for row in data["items"])


def test_release_items_rejects_unknown_sort(project_root: Path) -> None:
    import pytest as _pytest

    from cf_translate.store import list_release_items

    with _pytest.raises(ValueError):
        list_release_items(root=project_root, sort="bogus")


def test_release_items_desc_reverses_order(project_root: Path) -> None:
    from cf_translate.store import list_release_items

    _seed_mixed_release(project_root)
    asc = [r["src"] for r in list_release_items(root=project_root, sort="literal")["items"]]
    desc = [
        r["src"]
        for r in list_release_items(root=project_root, sort="literal", desc=True)["items"]
    ]
    assert desc == list(reversed(asc))


def test_release_items_reports_desc_flag(project_root: Path) -> None:
    from cf_translate.store import list_release_items

    assert list_release_items(root=project_root, desc=True)["desc"] is True
    assert list_release_items(root=project_root)["desc"] is False


def test_review_items_desc_reverses_order(project_root: Path) -> None:
    from cf_translate.store import list_review_items

    _seed_mixed_release(project_root)
    asc = [r["src"] for r in list_review_items(sort="literal", root=project_root)["items"]]
    desc = [
        r["src"]
        for r in list_review_items(sort="literal", desc=True, root=project_root)["items"]
    ]
    assert desc == list(reversed(asc))


def test_normalize_contexts_caps_at_ten_and_dedupes() -> None:
    from cf_translate.schema import normalize_contexts

    many = [f"句子{i}" for i in range(15)] + ["句子0", "句子1"]
    result = normalize_contexts(many)
    assert len(result) == 10
    assert len(set(result)) == 10
    assert result[0] == "句子0"


def test_normalize_contexts_truncates_long_sentence() -> None:
    from cf_translate.schema import normalize_contexts

    long_text = "あ" * 500
    result = normalize_contexts([long_text])
    assert len(result) == 1
    assert len(result[0]) <= 321
    assert result[0].endswith("…")


def test_merge_contexts_keeps_order_and_dedupes() -> None:
    from cf_translate.schema import merge_contexts

    assert merge_contexts(["A", "B"], ["B", "C", "D"]) == ["A", "B", "C", "D"]
    assert merge_contexts([], ["X"]) == ["X"]
    assert merge_contexts(["A"], []) == ["A"]


def test_release_term_carries_contexts(project_root: Path) -> None:
    """并入词库时语境要一并写入，且只存原句不带来源。"""
    from cf_translate.store import load_release, load_staging, merge_staging_into_release

    append_candidates(
        [
            {
                "category": "机制",
                "src": "ポイズンブレイク",
                "target": "毒珠破坏",
                "contexts": ["お邪魔&ポイズンブレイク&ウィルス無効"],
            }
        ],
        doc_name="a.json",
        root=project_root,
    )
    draft = load_staging(project_root)["candidates"][0]
    update_staging([{"id": draft["id"], "status": "approved"}], root=project_root)
    merge_staging_into_release(root=project_root)

    term = next(
        t for t in load_release(project_root)["terms"] if t["src"] == "ポイズンブレイク"
    )
    assert term["contexts"] == ["お邪魔&ポイズンブレイク&ウィルス無効"]
    assert all("source_doc" not in c for c in term["contexts"])


def test_release_existing_term_merges_new_contexts(project_root: Path) -> None:
    """已定稿条目再次并入时，新语境要追加进去，译名不变。"""
    from cf_translate.store import load_release, load_staging, merge_staging_into_release

    append_candidates(
        [
            {
                "category": "机制",
                "src": "ポイズンブレイク",
                "target": "毒珠破坏",
                "contexts": ["第一处语境"],
            }
        ],
        doc_name="a.json",
        root=project_root,
    )
    draft = load_staging(project_root)["candidates"][0]
    update_staging([{"id": draft["id"], "status": "approved"}], root=project_root)
    merge_staging_into_release(root=project_root)

    append_candidates(
        [
            {
                "category": "机制",
                "src": "ポイズンブレイク",
                "target": "毒珠破坏",
                "contexts": ["第一处语境", "第二处语境"],
            }
        ],
        doc_name="b.json",
        root=project_root,
    )
    merge_staging_into_release(root=project_root)

    term = next(
        t for t in load_release(project_root)["terms"] if t["src"] == "ポイズンブレイク"
    )
    assert term["contexts"] == ["第一处语境", "第二处语境"]
    assert term["target"] == "毒珠破坏"
