"""语境匹配：全量扫描 + 记录来源。

旧实现有个隐蔽上限 MAX_SOURCE_FILES=200，扫描按目录顺序进行，前 200 个文件
全落在 01_角色图鉴，其余目录永远扫不到——表现为「168 条命中但无需更新」。
"""

from __future__ import annotations

import json
from pathlib import Path

from cf_translate import contexts, store
from cf_translate.paths import ensure_project_layout


def _seed_project(root: Path, *, dirs: list[tuple[str, str]], entries: list[tuple[str, str]]) -> None:
    """造一个含多目录原稿的小项目：dirs = [(目录名, 该目录里的句子)]。"""
    ensure_project_layout(root)
    (root / "rules").mkdir(exist_ok=True)
    for folder, sentence in dirs:
        base = root / "input" / "to_extract" / folder
        base.mkdir(parents=True, exist_ok=True)
        (base / "a.json").write_text(
            json.dumps([{"source": sentence}], ensure_ascii=False), encoding="utf-8"
        )
    rel = root / "data" / "release"
    rel.mkdir(parents=True, exist_ok=True)
    (rel / "characters.json").write_text("[]", encoding="utf-8")
    (rel / "terms.json").write_text(
        json.dumps(
            [
                {
                    "src": src,
                    "target": tgt,
                    "domain": "机制",
                    "ambiguous": False,
                    "ambiguous_reason": "",
                    "translation_note": "",
                    "contexts": [],
                    "status": "approved",
                }
                for src, tgt in entries
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (rel / "manifest.json").write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "updated_at": "",
                "character_count": 0,
                "alias_count": 0,
                "term_count": len(entries),
                "notes": "",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_scans_all_directories(tmp_path: Path) -> None:
    """不同目录里的原稿都要被扫到，不能只扫第一个目录。"""
    root = tmp_path / "p"
    _seed_project(
        root,
        dirs=[
            ("01_角色图鉴", "これはキャラの説明です。"),
            ("06_剧情故事", "これはストーリーの説明です。"),
            ("07_敌方技能说明", "これはスキルの説明です。"),
        ],
        entries=[("キャラ", "角色"), ("ストーリー", "剧情"), ("スキル", "技能")],
    )
    rows = store.all_review_rows(root)
    result = contexts.match_contexts_for_terms(rows, root=root)

    assert result["scanned_files"] == 3
    found = {item["src"] for item in result["items"]}
    assert found == {"キャラ", "ストーリー", "スキル"}


def test_context_records_source(tmp_path: Path) -> None:
    """每条语境要带来源原稿路径。"""
    root = tmp_path / "p"
    _seed_project(
        root,
        dirs=[("06_剧情故事", "ここにインサイトが出ます。")],
        entries=[("インサイト", "洞察")],
    )
    rows = store.all_review_rows(root)
    result = contexts.match_contexts_for_terms(rows, root=root)

    item = result["items"][0]
    assert item["contexts"] == ["ここにインサイトが出ます。"]
    sources = item["context_sources"]
    assert sources["ここにインサイトが出ます。"] == "06_剧情故事/a.json"


def test_source_survives_apply_and_reload(tmp_path: Path) -> None:
    """来源要能落库并在读回后仍然存在。"""
    root = tmp_path / "p"
    _seed_project(
        root,
        dirs=[("06_剧情故事", "ここにインサイトが出ます。")],
        entries=[("インサイト", "洞察")],
    )
    rows = store.all_review_rows(root)
    result = contexts.match_contexts_for_terms(rows, root=root)
    applied = store.apply_contexts(result["items"], root=root)
    assert applied["updated"] == 1

    term = store.load_release(root)["terms"][0]
    assert term["contexts"] == ["ここにインサイトが出ます。"]
    assert term["context_sources"]["ここにインサイトが出ます。"] == "06_剧情故事/a.json"

    # 视图行也要带出来，前端才显示得出出处。
    row = store.list_review_items(root=root)["items"][0]
    assert row["context_sources"]["ここにインサイトが出ます。"] == "06_剧情故事/a.json"


def test_orphan_sources_are_dropped(tmp_path: Path) -> None:
    """语境被替换后，不对应任何现存语境的来源记录要被丢弃。"""
    from cf_translate.schema import normalize_context_sources

    result = normalize_context_sources(
        {"旧句子": "a.json", "新句子": "b.json"}, ["新句子"]
    )
    assert result == {"新句子": "b.json"}


def test_source_text_cache_reuses_parse(tmp_path: Path) -> None:
    """同一文件二次读取应走缓存（解析函数只被调用一次）。"""
    root = tmp_path / "p"
    _seed_project(
        root,
        dirs=[("01_角色图鉴", "テスト文です。")],
        entries=[("テスト", "测试")],
    )
    path = root / "input" / "to_extract" / "01_角色图鉴" / "a.json"
    contexts.clear_source_text_cache()

    calls = {"n": 0}
    original = contexts.parse_document

    def counting(doc_path):
        calls["n"] += 1
        return original(doc_path)

    contexts.parse_document = counting
    try:
        first = contexts._source_text(path)
        second = contexts._source_text(path)
    finally:
        contexts.parse_document = original

    assert first == second
    assert calls["n"] == 1


def test_scan_index_matches_nested_terms(tmp_path: Path) -> None:
    """嵌套词条要同时命中，长词不能吞掉同起点的短词。"""
    from cf_translate import contexts

    index = contexts._build_scan_index(["ユニット", "ユニ", "ヒューマン"])
    buckets = {"ユニット": [], "ユニ": [], "ヒューマン": []}
    hits = contexts._scan_terms(index, "種族ヒューマンユニット", buckets, 10)
    assert [term for term, _ in hits] == ["ヒューマン", "ユニット", "ユニ"]


def test_scan_index_buckets_by_first_char() -> None:
    """按首字符分桶，桶内长词在前。"""
    from cf_translate import contexts

    index = contexts._build_scan_index(["ユニ", "ユニット", "ヒューマン"])
    assert index["ユ"] == ["ユニット", "ユニ"]
    assert index["ヒ"] == ["ヒューマン"]


def test_scan_result_equals_per_term_scan(tmp_path: Path) -> None:
    """字符索引扫描与逐词扫描结果必须完全一致。"""
    from cf_translate import contexts
    from cf_translate.extractor import extract_contexts_for_source

    root = tmp_path / "p"
    _seed_project(
        root,
        dirs=[("06_剧情故事", "インサイトで攻撃。ヒューマンユニットに効果大。")],
        entries=[("インサイト", "洞察"), ("ユニ", "尤尼"), ("ヒューマン", "人类")],
    )
    text = "インサイトで攻撃。ヒューマンユニットに効果大。"
    terms = ["インサイト", "ユニ", "ヒューマン"]

    expected: dict[str, set[str]] = {}
    for term in terms:
        found = extract_contexts_for_source(term, text, max_items=10, exact=True)
        if found:
            expected[term] = set(found)

    buckets = {t: [] for t in terms}
    index = contexts._build_scan_index(buckets)
    for term, sentence in contexts._scan_terms(index, text, buckets, 10):
        if sentence not in buckets[term] and len(buckets[term]) < 10:
            buckets[term].append(sentence)

    actual = {k: set(v) for k, v in buckets.items() if v}
    assert actual == expected
