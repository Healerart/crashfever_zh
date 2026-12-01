"""待确认词条在提炼阶段的参考词库：与翻译阶段同一套匹配规则。"""

from __future__ import annotations

import json
from pathlib import Path

from cf_translate.extractor import _staging_reference_rows


def _row(
    src: str,
    target: str,
    status: str = "pending",
    category: str = "机制",
) -> dict:
    return {
        "id": src,
        "src": src,
        "target": target,
        "category": category,
        "status": status,
    }


def _make_root(tmp_path: Path, rows: list[dict]) -> Path:
    batches = tmp_path / "data" / "staging" / "batches"
    batches.mkdir(parents=True, exist_ok=True)
    (batches / "batch_0001_test.json").write_text(
        json.dumps({"candidates": rows}, ensure_ascii=False), encoding="utf-8"
    )
    return tmp_path


def _write_release(tmp_path: Path, terms: list[dict]) -> None:
    release = tmp_path / "data" / "release"
    release.mkdir(parents=True, exist_ok=True)
    (release / "terms.json").write_text(
        json.dumps(terms, ensure_ascii=False), encoding="utf-8"
    )


def test_short_pending_term_does_not_match_inside_longer_word(tmp_path: Path) -> None:
    root = _make_root(tmp_path, [_row("ユニ", "尤妮")])
    assert _staging_reference_rows("ユニットを強化", root) == []
    assert [row["src"] for row in _staging_reference_rows("ユニが来た", root)] == ["ユニ"]


def test_width_is_part_of_the_term_identity(tmp_path: Path) -> None:
    root = _make_root(tmp_path, [_row("ポイズン", "毒")])
    assert [row["src"] for row in _staging_reference_rows("ポイズン", root)] == ["ポイズン"]
    assert _staging_reference_rows("ﾎﾟｲｽﾞﾝ", root) == []


def test_longest_pending_term_wins(tmp_path: Path) -> None:
    root = _make_root(tmp_path, [_row("サン", "桑"), _row("サンダルフォン", "圣德芬")])
    assert [row["src"] for row in _staging_reference_rows("サンダルフォンが来た", root)] == [
        "サンダルフォン"
    ]


def test_term_already_in_release_is_not_repeated(tmp_path: Path) -> None:
    _write_release(
        tmp_path,
        [{"src": "解除", "target": "解除", "domain": "机制", "status": "approved"}],
    )
    root = _make_root(tmp_path, [_row("解除", "解除")])
    assert _staging_reference_rows("ウィルス解除", root) == []


def test_ignored_candidate_is_skipped(tmp_path: Path) -> None:
    root = _make_root(tmp_path, [_row("ユニ", "尤妮", status="ignored")])
    assert _staging_reference_rows("ユニが来た", root) == []