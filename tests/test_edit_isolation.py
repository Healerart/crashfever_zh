"""文件隔离：历史词库条目改动不直接写词库，先落 edits.json。

词库 ``data/release/`` 是上游拉取的基线，本地只读；审定页对历史条目的
编辑 / 删除都记进 ``data/staging/edits.json``，并入时才应用并清空。
"""

from __future__ import annotations

import json
from pathlib import Path

from cf_translate import store
from cf_translate.paths import ensure_project_layout, staging_edits_path


def _seed(root: Path, terms: list[dict], characters: list[dict] | None = None) -> None:
    ensure_project_layout(root)
    base = root / "data" / "release"
    base.mkdir(parents=True, exist_ok=True)
    (base / "characters.json").write_text(
        json.dumps(characters or [], ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (base / "terms.json").write_text(
        json.dumps(terms, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (base / "manifest.json").write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "updated_at": "",
                "character_count": len(characters or []),
                "alias_count": 0,
                "term_count": len(terms),
                "notes": "",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _term(src: str = "ポイズン", target: str = "毒珠") -> dict:
    return {
        "src": src,
        "target": target,
        "domain": "机制",
        "ambiguous": False,
        "ambiguous_reason": "",
        "translation_note": "",
        "contexts": [],
        "status": "approved",
    }


def test_edit_history_does_not_touch_release_file(tmp_path: Path) -> None:
    """核心保证：编辑历史条目后，data/release/ 文件必须原封不动。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    before = (root / "data" / "release" / "terms.json").read_text(encoding="utf-8")

    store.save_review_item(
        {
            "origin": "history",
            "category": "机制",
            "src": "ポイズン",
            "old_src": "ポイズン",
            "target": "毒珠破坏",
            "status": "approved",
        },
        root=root,
    )

    after = (root / "data" / "release" / "terms.json").read_text(encoding="utf-8")
    assert after == before
    assert staging_edits_path(root).is_file()


def test_edit_recorded_with_before_snapshot(tmp_path: Path) -> None:
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.save_review_item(
        {
            "origin": "history",
            "category": "机制",
            "src": "ポイズン",
            "target": "毒珠破坏",
            "status": "approved",
        },
        root=root,
    )
    edits = store.load_edits(root)
    edit = edits["机制::ポイズン"]
    assert edit["action"] == "update"
    assert edit["before"]["target"] == "毒珠"
    assert edit["after"]["target"] == "毒珠破坏"


def test_review_view_shows_edited_value(tmp_path: Path) -> None:
    """审定页看到的是「基线 + 改动」后的值。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.save_review_item(
        {
            "origin": "history",
            "category": "机制",
            "src": "ポイズン",
            "target": "毒珠破坏",
            "status": "approved",
        },
        root=root,
    )
    row = next(r for r in store.all_review_rows(root) if r["src"] == "ポイズン")
    assert row["target"] == "毒珠破坏"
    assert row["_edit_action"] == "update"
    assert row["_edit_before"]["target"] == "毒珠"


def test_delete_history_only_records_edit(tmp_path: Path) -> None:
    """删除历史条目只记改动，词库不动，视图里隐藏。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.delete_review_item(
        {"origin": "history", "category": "机制", "src": "ポイズン"}, root=root
    )

    terms = store.load_release(root)["terms"]
    assert len(terms) == 1  # 词库仍在
    assert store.load_edits(root)["机制::ポイズン"]["action"] == "delete"
    assert not any(r["src"] == "ポイズン" for r in store.all_review_rows(root))


def test_merge_applies_edits_and_clears(tmp_path: Path) -> None:
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.save_review_item(
        {
            "origin": "history",
            "category": "机制",
            "src": "ポイズン",
            "target": "毒珠破坏",
            "status": "approved",
        },
        root=root,
    )
    result = store.merge_staging_into_release(root=root)

    assert result["edited_count"] == 1
    changes = result["edited"]["updated"][0]["changes"]
    assert changes == [{"field": "target", "old": "毒珠", "new": "毒珠破坏"}]
    assert store.load_release(root)["terms"][0]["target"] == "毒珠破坏"
    assert not staging_edits_path(root).is_file()


def test_merge_reports_deleted_items(tmp_path: Path) -> None:
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.delete_review_item(
        {"origin": "history", "category": "机制", "src": "ポイズン"}, root=root
    )
    result = store.merge_staging_into_release(root=root)

    assert result["edited"]["deleted"][0]["src"] == "ポイズン"
    assert store.load_release(root)["terms"] == []


def test_edit_back_to_original_cancels(tmp_path: Path) -> None:
    """改回原值时撤销改动，不留空改动。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    for target in ("毒珠破坏", "毒珠"):
        store.save_review_item(
            {
                "origin": "history",
                "category": "机制",
                "src": "ポイズン",
                "target": target,
                "status": "approved",
            },
            root=root,
        )
    assert store.load_edits(root) == {}


def test_pending_diff_counts_only_real_changes(tmp_path: Path) -> None:
    """「待并入」只算真正会改变词表的条数。"""
    root = tmp_path / "p"
    _seed(root, [_term()])

    # 与词库完全一致的草稿：不算改动
    store.append_candidates(
        [{"category": "机制", "src": "ポイズン", "target": "毒珠"}],
        doc_name="a.json",
        root=root,
    )
    draft = store.load_staging(root)["candidates"][0]
    store.update_candidates([{"id": draft["id"], "status": "approved"}], root=root)

    diff = store._pending_change_summary(root)
    assert diff["added"] == 0
    assert diff["updated"] == 0
    assert diff["unchanged"] == 1
    assert diff["total"] == 0

    # 新词：算 1 条新增
    store.append_candidates(
        [{"category": "机制", "src": "ダメージ", "target": "伤害"}],
        doc_name="b.json",
        root=root,
    )
    draft2 = next(
        c for c in store.load_staging(root)["candidates"] if c["src"] == "ダメージ"
    )
    store.update_candidates([{"id": draft2["id"], "status": "approved"}], root=root)
    diff2 = store._pending_change_summary(root)
    assert diff2["added"] == 1
    assert diff2["total"] == 1


def test_draft_edit_to_existing_term_is_not_dropped(tmp_path: Path) -> None:
    """草稿里改已有词的译名，并入时要生效而不是被跳过。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.append_candidates(
        [{"category": "机制", "src": "ポイズン", "target": "毒珠破坏"}],
        doc_name="a.json",
        root=root,
    )
    draft = store.load_staging(root)["candidates"][0]
    store.update_candidates([{"id": draft["id"], "status": "approved"}], root=root)

    result = store.merge_staging_into_release(root=root)
    assert store.load_release(root)["terms"][0]["target"] == "毒珠破坏"
    assert result["edited"]["updated"][0]["changes"][0]["field"] == "target"


def test_character_edit_keeps_aliases(tmp_path: Path) -> None:
    root = tmp_path / "p"
    _seed(
        root,
        [],
        [
            {
                "canonical": "ケーター",
                "target": "凯特",
                "aliases": [{"src": "ケータ", "target": "小凯"}],
                "status": "approved",
            }
        ],
    )
    store.save_review_item(
        {
            "origin": "history",
            "category": "角色",
            "src": "ケーター",
            "target": "凯特改",
            "aliases": [{"src": "ケータ", "target": "小凯改"}],
            "status": "approved",
        },
        root=root,
    )
    row = next(r for r in store.all_review_rows(root) if r["src"] == "ケーター")
    assert row["target"] == "凯特改"
    assert row["aliases"][0]["target"] == "小凯改"

    store.merge_staging_into_release(root=root)
    character = store.load_release(root)["characters"][0]
    assert character["target"] == "凯特改"
    assert character["aliases"][0]["target"] == "小凯改"


def test_category_change_is_single_edit(tmp_path: Path) -> None:
    """改分类只记一条 update，不拆成「删旧 + 增新」。"""
    root = tmp_path / "p"
    _seed(
        root,
        [],
        [{"canonical": "AA", "target": "AA", "aliases": [], "status": "approved"}],
    )
    store.save_review_item(
        {
            "origin": "history",
            "category": "机制",
            "old_category": "角色",
            "src": "AA",
            "old_src": "AA",
            "target": "AA",
            "status": "approved",
        },
        root=root,
    )

    edits = store.load_edits(root)
    assert len(edits) == 1
    edit = next(iter(edits.values()))
    assert edit["action"] == "update"
    assert edit["category"] == "机制"
    assert edit["source_category"] == "角色"
    assert edit["before"]["canonical"] == "AA"


def test_category_change_keeps_row_visible(tmp_path: Path) -> None:
    """改分类后审定视图仍能看到这条，且分类已变成新值。"""
    root = tmp_path / "p"
    _seed(
        root,
        [],
        [{"canonical": "AA", "target": "AA", "aliases": [], "status": "approved"}],
    )
    store.save_review_item(
        {
            "origin": "history",
            "category": "机制",
            "old_category": "角色",
            "src": "AA",
            "old_src": "AA",
            "target": "AA",
            "status": "approved",
        },
        root=root,
    )

    rows = store.all_review_rows(root)
    assert len(rows) == 1
    row = rows[0]
    assert row["category"] == "机制"
    assert row["_edit_category_from"] == "角色"
    assert row["id"] == "rel::机制::AA"


def test_category_change_merge_moves_entry(tmp_path: Path) -> None:
    """并入时把条目从角色列表搬到术语列表，diff 记成一条「修改」。"""
    root = tmp_path / "p"
    _seed(
        root,
        [],
        [{"canonical": "AA", "target": "AA", "aliases": [], "status": "approved"}],
    )
    store.save_review_item(
        {
            "origin": "history",
            "category": "机制",
            "old_category": "角色",
            "src": "AA",
            "old_src": "AA",
            "target": "AA",
            "status": "approved",
        },
        root=root,
    )
    result = store.merge_staging_into_release(root=root)

    assert result["edited_count"] == 1
    assert result["edited"]["updated"][0]["changes"] == [
        {"field": "category", "old": "角色", "new": "机制"}
    ]
    assert result["edited"]["deleted"] == []
    release = store.load_release(root)
    assert release["characters"] == []
    assert release["terms"][0]["src"] == "AA"


def test_preview_does_not_write_files(tmp_path: Path) -> None:
    """预览只算不改：词库与 edits 都不应被改动。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.save_review_item(
        {
            "origin": "history",
            "category": "机制",
            "src": "ポイズン",
            "target": "毒珠破坏",
            "status": "approved",
        },
        root=root,
    )
    terms_before = (root / "data" / "release" / "terms.json").read_text(encoding="utf-8")
    edits_before = staging_edits_path(root).read_text(encoding="utf-8")

    preview = store.preview_merge(root=root)

    assert preview["edited_count"] == 1
    assert preview["edited"]["updated"][0]["src"] == "ポイズン"
    assert (root / "data" / "release" / "terms.json").read_text(encoding="utf-8") == terms_before
    assert staging_edits_path(root).read_text(encoding="utf-8") == edits_before
    # 真实词库仍是旧译名。
    assert store.load_release(root)["terms"][0]["target"] == "毒珠"


def test_preview_counts_staging_additions(tmp_path: Path) -> None:
    """预览也要覆盖草稿里的新增，与实际并入保持一致。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.append_candidates(
        [{"category": "机制", "src": "ダメージ", "target": "伤害"}],
        doc_name="a.json",
        root=root,
    )
    draft = store.load_staging(root)["candidates"][0]
    store.update_candidates([{"id": draft["id"], "status": "approved"}], root=root)

    preview = store.preview_merge(root=root)
    assert preview["edited"]["added"][0]["src"] == "ダメージ"
    # 预览不应真的写进词库。
    assert all(t["src"] != "ダメージ" for t in store.load_release(root)["terms"])


def test_new_draft_marked_is_new(tmp_path: Path) -> None:
    """词库里没有的草稿要标 _is_new，供前端显示「词库无此条」。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.append_candidates(
        [{"category": "机制", "src": "新語", "target": "新词"}],
        doc_name="a.json",
        root=root,
    )
    rows = store.all_review_rows(root)
    new_row = next(r for r in rows if r["src"] == "新語")
    assert new_row["_is_new"] is True
    # 已有条目重新提炼出的草稿不算新增。
    store.append_candidates(
        [{"category": "机制", "src": "ポイズン", "target": "毒珠"}],
        doc_name="b.json",
        root=root,
    )
    rows2 = store.all_review_rows(root)
    dup = next(r for r in rows2 if r["src"] == "ポイズン" and r["origin"] == "staging")
    assert dup["_is_new"] is False


def test_new_draft_has_no_edit_before(tmp_path: Path) -> None:
    """新增没有旧值：不应带 _edit_before，前端据此不显示「原 xxx」。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.append_candidates(
        [{"category": "机制", "src": "新語", "target": "新词"}],
        doc_name="a.json",
        root=root,
    )
    row = next(r for r in store.all_review_rows(root) if r["src"] == "新語")
    assert row.get("_edit_before") is None
    assert row.get("_edit_action") is None


def test_new_draft_appears_in_preview(tmp_path: Path) -> None:
    """新增要出现在预览的 added 里。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.append_candidates(
        [{"category": "机制", "src": "新語", "target": "新词"}],
        doc_name="a.json",
        root=root,
    )
    draft = store.load_staging(root)["candidates"][0]
    store.update_candidates([{"id": draft["id"], "status": "approved"}], root=root)

    preview = store.preview_merge(root=root)
    assert preview["edited"]["added"][0]["src"] == "新語"
    assert preview["edited"]["added"][0]["new"]["target"] == "新词"


def test_deleted_row_visible_in_list(tmp_path: Path) -> None:
    """已记录删除的条目要留在列表里（标 _edit_deleted），否则用户看不到也撤不回。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.delete_review_item(
        {"origin": "history", "category": "机制", "src": "ポイズン"}, root=root
    )

    # 审定列表：包含它，并带删除标记
    listed = store.list_review_items(root=root)
    row = next(r for r in listed["items"] if r["src"] == "ポイズン")
    assert row["_edit_deleted"] is True

    # 语境匹配等批量操作：不应包含已删除条目
    assert not any(
        r["src"] == "ポイズン" for r in store.all_review_rows(root)
    )


def test_discard_edit_restores_entry(tmp_path: Path) -> None:
    """撤销删除后条目回到正常状态，改动记录清空。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.delete_review_item(
        {"origin": "history", "category": "机制", "src": "ポイズン"}, root=root
    )
    assert store.load_edits(root)

    result = store.discard_edit(category="机制", src="ポイズン", root=root)
    assert result["ok"] is True
    assert store.load_edits(root) == {}
    row = next(
        r for r in store.list_review_items(root=root)["items"] if r["src"] == "ポイズン"
    )
    assert not row.get("_edit_deleted")


def test_discard_edit_finds_cross_category(tmp_path: Path) -> None:
    """改分类的改动记在新分类下，撤销要能按旧分类找到。"""
    root = tmp_path / "p"
    _seed(
        root,
        [],
        [{"canonical": "AA", "target": "AA", "aliases": [], "status": "approved"}],
    )
    store.save_review_item(
        {
            "origin": "history",
            "category": "机制",
            "old_category": "角色",
            "src": "AA",
            "old_src": "AA",
            "target": "AA",
            "status": "approved",
        },
        root=root,
    )
    assert store.load_edits(root)

    result = store.discard_edit(category="角色", src="AA", root=root)
    assert result["ok"] is True
    assert store.load_edits(root) == {}


def test_repeated_category_change_keeps_single_edit(tmp_path: Path) -> None:
    """连续改分类（角色→机制→专名）只留一条改动，且基线是最初的。"""
    root = tmp_path / "p"
    _seed(
        root,
        [],
        [{"canonical": "ASH:3-013", "target": "ASH:3-013", "aliases": [], "status": "approved"}],
    )
    store.save_review_item(
        {
            "origin": "history", "category": "机制", "old_category": "角色",
            "src": "ASH:3-013", "old_src": "ASH:3-013",
            "target": "ASH:3-013", "status": "approved",
        },
        root=root,
    )
    store.save_review_item(
        {
            "origin": "history", "category": "专名", "old_category": "机制",
            "src": "ASH:3-013", "old_src": "ASH:3-013",
            "target": "ASH:3-013", "status": "approved",
        },
        root=root,
    )

    edits = store.load_edits(root)
    assert len(edits) == 1
    edit = next(iter(edits.values()))
    # 最终分类是专名，来源应是最初的角色，不是中间态的机制。
    assert edit["category"] == "专名"
    assert edit["source_category"] == "角色"
    assert edit["before"]["canonical"] == "ASH:3-013"

    preview = store.preview_merge(root=root)
    assert preview["edited"]["updated"][0]["changes"] == [
        {"field": "category", "old": "角色", "new": "专名"}
    ]


def test_repeated_category_change_only_one_row(tmp_path: Path) -> None:
    """连续改分类后，预览里不该出现两条同名记录。"""
    root = tmp_path / "p"
    _seed(
        root,
        [],
        [{"canonical": "X", "target": "X", "aliases": [], "status": "approved"}],
    )
    for old_cat, new_cat in (("角色", "机制"), ("机制", "专名")):
        store.save_review_item(
            {
                "origin": "history", "category": new_cat, "old_category": old_cat,
                "src": "X", "old_src": "X", "target": "X", "status": "approved",
            },
            root=root,
        )
    preview = store.preview_merge(root=root)
    assert len(preview["edited"]["updated"]) == 1


def test_diff_filter_is_server_side(tmp_path: Path) -> None:
    """变更筛选要在后端做：只筛当前页会漏掉排在后面的改动。"""
    root = tmp_path / "p"
    # 造 150 条，把改动的那条排在最后（第 2 页）
    many = [
        {"src": f"T{i:03d}", "target": f"译{i}", "domain": "机制",
         "ambiguous": False, "ambiguous_reason": "", "translation_note": "",
         "contexts": [], "status": "approved"}
        for i in range(150)
    ]
    many.append({"src": "ZZZ", "target": "尾", "domain": "机制",
                 "ambiguous": False, "ambiguous_reason": "", "translation_note": "",
                 "contexts": [], "status": "approved"})
    _seed(root, many)
    store.save_review_item(
        {"origin": "history", "category": "机制", "src": "ZZZ",
         "target": "尾改", "status": "approved"},
        root=root,
    )

    # 第 1 页按「变更」筛选，应该能筛到第 151 条（ZZZ）
    page1 = store.list_review_items(page=1, page_size=100, diff="changed", root=root)
    assert [r["src"] for r in page1["items"]] == ["ZZZ"]
    assert page1["diff_counts"]["changed"] == 1


def test_diff_filter_deleted_excludes_from_changed(tmp_path: Path) -> None:
    """删除不算「变更」：两档筛选口径要分开。"""
    root = tmp_path / "p"
    _seed(root, [_term("A", "甲"), _term("B", "乙")])
    store.save_review_item(
        {"origin": "history", "category": "机制", "src": "A", "target": "甲改",
         "status": "approved"},
        root=root,
    )
    store.delete_review_item(
        {"origin": "history", "category": "机制", "src": "B"}, root=root
    )

    changed = store.list_review_items(diff="changed", root=root)
    deleted = store.list_review_items(diff="deleted", root=root)
    assert [r["src"] for r in changed["items"]] == ["A"]
    assert [r["src"] for r in deleted["items"]] == ["B"]


def test_diff_filter_added_matches_is_new(tmp_path: Path) -> None:
    """新增筛选命中词库里没有的草稿。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.append_candidates(
        [{"category": "机制", "src": "新語", "target": "新词"}],
        doc_name="a.json",
        root=root,
    )
    added = store.list_review_items(diff="added", root=root)
    assert [r["src"] for r in added["items"]] == ["新語"]


def test_row_cache_does_not_grow_total(tmp_path: Path) -> None:
    """缓存不能污染结果：多次请求 total 必须稳定。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    totals = [store.list_review_items(root=root)["total"] for _ in range(5)]
    assert totals == [1] * 5


def test_row_cache_invalidates_on_write(tmp_path: Path) -> None:
    """写操作后缓存必须失效，读到新值。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.list_review_items(root=root)  # 预热缓存
    store.save_review_item(
        {"origin": "history", "category": "机制", "src": "ポイズン",
         "target": "毒珠破坏", "status": "approved"},
        root=root,
    )
    row = store.list_review_items(root=root)["items"][0]
    assert row["target"] == "毒珠破坏"


def test_row_cache_invalidates_on_new_draft(tmp_path: Path) -> None:
    """新增草稿后，草稿行缓存也要失效。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    assert store.list_review_items(root=root)["total"] == 1
    store.append_candidates(
        [{"category": "机制", "src": "新語", "target": "新词"}],
        doc_name="a.json",
        root=root,
    )
    assert store.list_review_items(root=root)["total"] == 2


def test_pending_delete_row_has_card_key(tmp_path: Path) -> None:
    """待删除行必须带 id / canonical，前端才能据此发撤销请求。"""
    root = tmp_path / "p"
    _seed(
        root,
        [],
        [{"canonical": "AYON", "target": "AYON", "aliases": [], "status": "approved"}],
    )
    store.delete_review_item(
        {"origin": "history", "category": "角色", "src": "AYON"}, root=root
    )
    row = next(r for r in store.list_review_items(root=root)["items"] if r["src"] == "AYON")
    assert row["_edit_deleted"] is True
    assert row["category"] == "角色"
    assert (row.get("canonical") or row["src"]) == "AYON"

    # 用这两个字段就能撤销（前端 undoDelete 传的就是它们）。
    result = store.discard_edit(
        category=row["category"], src=row.get("canonical") or row["src"], root=root
    )
    assert result["ok"] is True
    assert store.load_edits(root) == {}


def test_revert_target_clears_edit(tmp_path: Path) -> None:
    """改译名再改回原值，改动记录应完全消失（不能只显示在列表里）。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.save_review_item(
        {"origin": "history", "category": "机制", "src": "ポイズン",
         "target": "毒珠破坏", "status": "approved"},
        root=root,
    )
    assert store.load_edits(root)
    store.save_review_item(
        {"origin": "history", "category": "机制", "src": "ポイズン",
         "target": "毒珠", "status": "approved"},
        root=root,
    )
    assert store.load_edits(root) == {}
    assert store._pending_change_summary(root)["total"] == 0


def test_revert_category_clears_edit(tmp_path: Path) -> None:
    """改分类再改回原分类，改动记录应消失。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.save_review_item(
        {"origin": "history", "category": "专名", "old_category": "机制",
         "src": "ポイズン", "old_src": "ポイズン", "target": "毒珠",
         "status": "approved"},
        root=root,
    )
    assert store.load_edits(root)
    store.save_review_item(
        {"origin": "history", "category": "机制", "old_category": "专名",
         "src": "ポイズン", "old_src": "ポイズン", "target": "毒珠",
         "status": "approved"},
        root=root,
    )
    assert store.load_edits(root) == {}


def test_revert_aliases_clears_edit(tmp_path: Path) -> None:
    """改别称再改回，改动记录应消失（布尔/列表比较不能误判）。"""
    root = tmp_path / "p"
    _seed(
        root,
        [],
        [
            {
                "canonical": "C",
                "target": "丙",
                "aliases": [{"src": "C2", "target": "丙2", "kind": "简称"}],
                "status": "approved",
            }
        ],
    )
    store.save_review_item(
        {"origin": "history", "category": "角色", "src": "C", "target": "丙",
         "aliases": [{"src": "C2", "target": "丙2改", "kind": "简称"}],
         "status": "approved"},
        root=root,
    )
    assert store.load_edits(root)
    store.save_review_item(
        {"origin": "history", "category": "角色", "src": "C", "target": "丙",
         "aliases": [{"src": "C2", "target": "丙2", "kind": "简称"}],
         "status": "approved"},
        root=root,
    )
    assert store.load_edits(root) == {}


def test_revert_category_and_target_clears_edit(tmp_path: Path) -> None:
    """分类与译名一起改、再一起还原，改动记录应消失。"""
    root = tmp_path / "p"
    _seed(root, [_term()])
    store.save_review_item(
        {"origin": "history", "category": "专名", "old_category": "机制",
         "src": "ポイズン", "old_src": "ポイズン", "target": "毒珠破坏",
         "status": "approved"},
        root=root,
    )
    store.save_review_item(
        {"origin": "history", "category": "机制", "old_category": "专名",
         "src": "ポイズン", "old_src": "ポイズン", "target": "毒珠",
         "status": "approved"},
        root=root,
    )
    assert store.load_edits(root) == {}


def test_category_change_keeps_contexts(tmp_path: Path) -> None:
    """改分类不能把语境清空。

    跨大类迁移时条目会被重建，历史上漏了 contexts 字段，
    表现为「改个分类，辛苦补的语境全没了」。
    """
    root = tmp_path / "p"
    _seed(
        root,
        [
            {
                "src": "アニマル",
                "target": "动物",
                "domain": "机制",
                "ambiguous": False,
                "ambiguous_reason": "",
                "translation_note": "",
                "contexts": ["アニマルブレイカー", "アニマルに効果大"],
                "status": "approved",
            }
        ],
    )
    store.save_review_item(
        {
            "origin": "history", "category": "专名", "old_category": "机制",
            "src": "アニマル", "old_src": "アニマル", "target": "动物",
            "status": "approved",
        },
        root=root,
    )
    store.preview_merge(root=root)  # 预览不落盘
    store.merge_into_release(root=root) if hasattr(store, "merge_into_release") else None

    # 直接走落盘路径
    from cf_translate.store import _merge_approved_into_release

    _merge_approved_into_release(None, "", root=root)
    term = next(
        t for t in store.load_release(root)["terms"] if t["src"] == "アニマル"
    )
    assert term["domain"] == "专名"
    assert term["contexts"] == ["アニマルブレイカー", "アニマルに効果大"]
