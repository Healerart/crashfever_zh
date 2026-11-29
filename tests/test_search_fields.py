"""搜索字段覆盖：原文 / 译名 / 备注 / 多义 / 别称 / 语境。

三个列表（词库页、草稿页、审定页）曾各自实现一遍搜索，口径不一致：
审定页搜不到别称译名，词库页搜不到备注与语境。统一到 _row_matches 后
口径一致，新增字段只需改一处。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cf_translate import store
from cf_translate.paths import ensure_project_layout


def _seed(root: Path) -> None:
    ensure_project_layout(root)
    (root / "rules").mkdir(exist_ok=True)
    rel = root / "data" / "release"
    rel.mkdir(parents=True, exist_ok=True)
    (rel / "characters.json").write_text(
        json.dumps(
            [
                {
                    "canonical": "AA",
                    "target": "AA",
                    "aliases": [{"src": "エーエー", "target": "双A", "kind": "简称"}],
                    "status": "approved",
                    "contexts": ["被害レベルAAの話"],
                    "ambiguous": True,
                    "ambiguous_reason": "同名异义：角色名与危害等级",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (rel / "terms.json").write_text(
        json.dumps(
            [
                {
                    "src": "ポイズン",
                    "target": "毒珠",
                    "domain": "机制",
                    "ambiguous": False,
                    "ambiguous_reason": "",
                    "translation_note": "技能场景统一译作毒珠",
                    "contexts": ["お邪魔ブレイク ポイズン"],
                    "status": "approved",
                }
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
                "character_count": 1,
                "alias_count": 1,
                "term_count": 1,
                "notes": "",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("keyword", "expected"),
    [
        ("AA", "AA"),                 # 原文
        ("双A", "AA"),                # 别称译名
        ("エーエー", "AA"),           # 别称原文
        ("危害等级", "AA"),           # 多义消歧说明
        ("被害", "AA"),               # 语境
        ("毒珠", "ポイズン"),         # 译名
        ("技能场景", "ポイズン"),     # 翻译备注
        ("お邪魔", "ポイズン"),       # 语境
    ],
)
def test_review_search_covers_all_fields(tmp_path: Path, keyword: str, expected: str) -> None:
    """审定页搜索要覆盖全部六个字段。"""
    root = tmp_path / "p"
    _seed(root)
    items = store.list_review_items(keyword=keyword, root=root)["items"]
    assert expected in [row["src"] for row in items]


@pytest.mark.parametrize(
    ("keyword", "expected"),
    [
        ("AA", "AA"),
        ("双A", "AA"),
        ("危害等级", "AA"),
        ("被害", "AA"),
        ("毒珠", "ポイズン"),
        ("技能场景", "ポイズン"),
    ],
)
def test_release_search_covers_all_fields(tmp_path: Path, keyword: str, expected: str) -> None:
    """词库页搜索同样覆盖备注、多义、语境（原先只搜原文与译名）。"""
    root = tmp_path / "p"
    _seed(root)
    items = store.list_release_items(keyword=keyword, root=root)["items"]
    assert expected in [row["src"] for row in items]


def test_search_is_case_insensitive(tmp_path: Path) -> None:
    """搜索不区分大小写。"""
    root = tmp_path / "p"
    _seed(root)
    assert store.list_review_items(keyword="aa", root=root)["items"]
    assert store.list_review_items(keyword="AA", root=root)["items"]


def test_empty_keyword_matches_everything(tmp_path: Path) -> None:
    """空关键字不做过滤，记录数不变。"""
    root = tmp_path / "p"
    _seed(root)
    assert store.list_review_items(keyword="", root=root)["filtered"] == 2
    assert store.list_release_items(keyword="", root=root)["total"] == 2
