from __future__ import annotations

import json
from pathlib import Path

from cf_translate import contexts, store
from cf_translate.paths import ensure_project_layout, input_translate_dir


def _seed(root: Path, terms: list[dict]) -> None:
    ensure_project_layout(root)
    base = root / "data" / "release"
    base.mkdir(parents=True, exist_ok=True)
    (base / "characters.json").write_text("[]", encoding="utf-8")
    (base / "terms.json").write_text(
        json.dumps(terms, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (base / "manifest.json").write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "updated_at": "",
                "character_count": 0,
                "alias_count": 0,
                "term_count": len(terms),
                "notes": "",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _write_source(root: Path, name: str, text: str) -> Path:
    folder = input_translate_dir(root) / "01_角色图鉴"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(json.dumps({"desc": text}, ensure_ascii=False), encoding="utf-8")
    return path


def test_match_contexts_fills_empty_term(tmp_path: Path) -> None:
    root = tmp_path / "p"
    _seed(
        root,
        [
            {
                "src": "ポイズンブレイク",
                "target": "毒珠破坏",
                "domain": "机制",
                "contexts": [],
                "status": "approved",
            }
        ],
    )
    _write_source(root, "w.json", "お邪魔&ポイズンブレイク&ウィルス無効。ポイズンブレイクで攻撃。")

    rows = [
        row
        for row in store.list_release_items(root=root)["items"]
        if not row.get("contexts")
    ]
    result = contexts.match_contexts_for_terms(rows, root=root)
    assert result["matched_terms"] == 1
    assert result["scanned_files"] == 1
    assert len(result["items"][0]["contexts"]) >= 1

    applied = store.apply_contexts(result["items"], root=root)
    assert applied["updated"] == 1
    term = store.load_release(root)["terms"][0]
    assert term["contexts"]
    assert term["target"] == "毒珠破坏"  # 译名不变


def test_match_contexts_does_not_cross_halfwidth(tmp_path: Path) -> None:
    """按需匹配只认精确形态：半角原文不命中全角词条。"""
    root = tmp_path / "p"
    _seed(
        root,
        [
            {
                "src": "ポイズンブレイク",
                "target": "毒珠破坏",
                "domain": "机制",
                "contexts": [],
                "status": "approved",
            }
        ],
    )
    _write_source(root, "w.json", "お邪魔&ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ&ｳｨﾙｽ無効。")

    rows = store.list_release_items(root=root)["items"]
    result = contexts.match_contexts_for_terms(rows, root=root)
    assert result["matched_terms"] == 0


def test_match_contexts_matches_exact_form_only(tmp_path: Path) -> None:
    """原文与词条形态完全一致时才抓。"""
    root = tmp_path / "p"
    _seed(
        root,
        [
            {
                "src": "ポイズンブレイク",
                "target": "毒珠破坏",
                "domain": "机制",
                "contexts": [],
                "status": "approved",
            }
        ],
    )
    _write_source(root, "w.json", "お邪魔&ポイズンブレイク&ウィルス無効。")

    rows = store.list_release_items(root=root)["items"]
    result = contexts.match_contexts_for_terms(rows, root=root)
    assert result["matched_terms"] == 1
    assert "ポイズンブレイク" in result["items"][0]["contexts"][0]


def test_match_contexts_respects_limit(tmp_path: Path) -> None:
    root = tmp_path / "p"
    _seed(
        root,
        [
            {
                "src": "ポイズン",
                "target": "毒珠",
                "domain": "机制",
                "contexts": [],
                "status": "approved",
            }
        ],
    )
    lines = "。".join([f"ポイズンを使った{i}" for i in range(30)]) + "。"
    _write_source(root, "w.json", lines)

    rows = store.list_release_items(root=root)["items"]
    result = contexts.match_contexts_for_terms(rows, root=root, max_contexts=10)
    assert len(result["items"][0]["contexts"]) <= 10


def test_match_contexts_refresh_discards_existing(tmp_path: Path) -> None:
    root = tmp_path / "p"
    _seed(
        root,
        [
            {
                "src": "ポイズン",
                "target": "毒珠",
                "domain": "机制",
                "contexts": ["旧语境不该保留"],
                "status": "approved",
            }
        ],
    )
    _write_source(root, "w.json", "ポイズンで攻撃した。")

    rows = store.list_release_items(root=root)["items"]
    kept = contexts.match_contexts_for_terms(rows, root=root, refresh=False)
    assert "旧语境不该保留" in kept["items"][0]["contexts"]

    fresh = contexts.match_contexts_for_terms(rows, root=root, refresh=True)
    assert "旧语境不该保留" not in fresh["items"][0]["contexts"]


def test_match_contexts_skips_terms_already_full(tmp_path: Path) -> None:
    """已有 10 条语境的条目不再扫描，除非 refresh。"""
    root = tmp_path / "p"
    full = [f"旧语境{i}" for i in range(10)]
    _seed(
        root,
        [
            {
                "src": "ポイズン",
                "target": "毒珠",
                "domain": "机制",
                "contexts": full,
                "status": "approved",
            }
        ],
    )
    _write_source(root, "w.json", "ポイズンで攻撃した。")

    rows = store.list_release_items(root=root)["items"]
    result = contexts.match_contexts_for_terms(rows, root=root)
    assert result["matched_terms"] == 0
    assert result["skipped_full"] == 1
    assert result["scanned_files"] == 0

    refreshed = contexts.match_contexts_for_terms(rows, root=root, refresh=True)
    assert refreshed["matched_terms"] == 1
    assert refreshed["items"][0]["contexts"] == ["ポイズンで攻撃した。"]


def test_match_contexts_without_source_returns_empty(tmp_path: Path) -> None:
    root = tmp_path / "p"
    _seed(
        root,
        [
            {
                "src": "ポイズン",
                "target": "毒珠",
                "domain": "机制",
                "contexts": [],
                "status": "approved",
            }
        ],
    )
    rows = store.list_release_items(root=root)["items"]
    result = contexts.match_contexts_for_terms(rows, root=root)
    assert result["matched_terms"] == 0
    assert result["scanned_files"] == 0


def test_apply_contexts_does_not_touch_target_or_status(tmp_path: Path) -> None:
    root = tmp_path / "p"
    _seed(
        root,
        [
            {
                "src": "ポイズン",
                "target": "毒珠",
                "domain": "机制",
                "contexts": [],
                "status": "approved",
            }
        ],
    )
    store.apply_contexts(
        [{"src": "ポイズン", "contexts": ["一处语境"], "category": "机制"}], root=root
    )
    term = store.load_release(root)["terms"][0]
    assert term["contexts"] == ["一处语境"]
    assert term["target"] == "毒珠"
    assert term["status"] == "approved"


def test_apply_contexts_matches_character_by_category(tmp_path: Path) -> None:
    """同名角色与术语靠 category 区分。"""
    root = tmp_path / "p"
    ensure_project_layout(root)
    base = root / "data" / "release"
    base.mkdir(parents=True, exist_ok=True)
    (base / "characters.json").write_text(
        json.dumps(
            [{"canonical": "ケーター", "target": "凯特", "aliases": [], "status": "approved"}],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (base / "terms.json").write_text("[]", encoding="utf-8")
    (base / "manifest.json").write_text(
        json.dumps({"version": "1.0.0", "updated_at": "", "character_count": 1,
                    "alias_count": 0, "term_count": 0, "notes": ""}),
        encoding="utf-8",
    )

    store.apply_contexts(
        [{"src": "ケーター", "contexts": ["角色语境"], "category": "角色"}], root=root
    )
    assert store.load_release(root)["characters"][0]["contexts"] == ["角色语境"]


def test_apply_contexts_skips_unknown_src(tmp_path: Path) -> None:
    root = tmp_path / "p"
    _seed(root, [])
    result = store.apply_contexts([{"src": "不存在的词", "contexts": ["x"]}], root=root)
    assert result["updated"] == 0


def test_all_review_rows_includes_staging_and_history(tmp_path: Path) -> None:
    """全量取数要同时包含草稿与历史词库，不受分页上限影响。"""
    root = tmp_path / "p"
    _seed(
        root,
        [
            {
                "src": "ポイズン",
                "target": "毒珠",
                "domain": "机制",
                "contexts": [],
                "status": "approved",
            }
        ],
    )
    store.append_candidates(
        [{"category": "机制", "src": "ダメージ", "target": "伤害"}],
        doc_name="a.json",
        root=root,
    )

    rows = store.all_review_rows(root)
    origins = {row.get("origin") for row in rows}
    assert origins == {"staging", "history"}
    assert len(rows) == 2


def test_all_review_rows_not_limited_by_page_size(tmp_path: Path) -> None:
    """条目数超过分页上限时也要全部返回。"""
    root = tmp_path / "p"
    terms = [
        {
            "src": f"术语{i:03d}",
            "target": f"译名{i:03d}",
            "domain": "机制",
            "contexts": [],
            "status": "approved",
        }
        for i in range(600)
    ]
    _seed(root, terms)

    rows = store.all_review_rows(root)
    assert len(rows) == 600
    # 分页接口仍受 500 上限约束，两者用途不同。
    assert len(store.list_review_items(page_size=9999, root=root)["items"]) == 500
