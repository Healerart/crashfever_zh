from __future__ import annotations

import json
from pathlib import Path

from cf_translate import store
from cf_translate.extractor import (
    extract_contexts_for_source,
    normalize_extracted_items,
    render_extraction_prompt,
    surface_in_text,
)

HALF = "お邪魔&ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ&ｳｨﾙｽ無効\nポイズンを受けずにポイズンパネルを破壊できる"
FULL = "お邪魔&ポイズンブレイク&ウィルス無効"


def test_contexts_match_halfwidth_when_model_submits_fullwidth() -> None:
    """模型提交规范全角，原文是半角片假名时仍要抓到语境。"""
    rows = extract_contexts_for_source("ポイズンブレイク", HALF)
    assert rows == ["お邪魔&ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ&ｳｨﾙｽ無効"]


def test_contexts_keep_original_halfwidth_surface() -> None:
    """语境返回原文原样，不做归一化改写。"""
    rows = extract_contexts_for_source("ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ", HALF)
    assert rows and "ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ" in rows[0]
    assert "ポイズンブレイク" not in rows[0]


def test_surface_in_text_restores_halfwidth_form() -> None:
    """src 还原成原文实际形态，全半角不会各存一条。"""
    assert surface_in_text("ポイズンブレイク", HALF) == "ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ"
    assert surface_in_text("ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ", HALF) == "ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ"


def test_surface_in_text_keeps_fullwidth_when_source_is_fullwidth() -> None:
    assert surface_in_text("ポイズンブレイク", FULL) == "ポイズンブレイク"


def test_surface_in_text_returns_input_when_absent() -> None:
    assert surface_in_text("ダメージ", HALF) == "ダメージ"


def test_normalize_items_writes_back_source_surface() -> None:
    rows = normalize_extracted_items(
        [{"src": "ポイズンブレイク", "tgt": "毒破坏", "category": "机制"}],
        chunk_text=HALF,
        source_doc="x.json",
        task_id="t1",
    )
    assert rows[0]["src"] == "ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ"
    assert rows[0]["contexts"] == ["お邪魔&ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ&ｳｨﾙｽ無効"]


def _glossary_block(prompt: str) -> str:
    """只取【参考词库】到【待提炼日文原文】之间的内容。"""
    start = prompt.rindex("【参考词库")
    end = prompt.index("【待提炼日文原文】", start)
    return prompt[start:end]


def test_prompt_includes_matching_staging_candidates(project_root: Path) -> None:
    """草稿区命中当前切块的词条要进参考词库，避免重复提炼。"""
    store.append_candidates(
        [
            {
                "category": "机制",
                "src": "ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ",
                "target": "毒破坏",
            }
        ],
        doc_name="a.json",
        root=project_root,
    )
    block = _glossary_block(render_extraction_prompt(HALF, [], project_root))
    assert "ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ" in block
    assert '"kind": "staging"' in block


def test_prompt_skips_staging_candidates_not_in_chunk(project_root: Path) -> None:
    """不命中当前切块的草稿不进提示词，避免提示词膨胀。"""
    store.append_candidates(
        [{"category": "机制", "src": "フィーバータイム", "target": "狂热时间"}],
        doc_name="a.json",
        root=project_root,
    )
    block = _glossary_block(render_extraction_prompt(HALF, [], project_root))
    assert "フィーバータイム" not in block


def test_prompt_dedupes_staging_against_released_terms(project_root: Path) -> None:
    """已发布词库已有的 src 不重复追加 staging 条目。"""
    store.append_candidates(
        [{"category": "机制", "src": "ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ", "target": "毒破坏"}],
        doc_name="a.json",
        root=project_root,
    )
    released = [
        {"src": "ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ", "target": "毒破坏", "category": "机制", "kind": "term"}
    ]
    block = _glossary_block(render_extraction_prompt(HALF, released, project_root))
    assert block.count("ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ") == 1


def test_prompt_can_disable_staging_injection(project_root: Path) -> None:
    store.append_candidates(
        [{"category": "机制", "src": "ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ", "target": "毒破坏"}],
        doc_name="a.json",
        root=project_root,
    )
    block = _glossary_block(
        render_extraction_prompt(HALF, [], project_root, include_staging=False)
    )
    assert "ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ" not in block
