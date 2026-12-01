from __future__ import annotations

from cf_translate.store import _row_matches, _search_score


ROW = {
    "src": "アリス",
    "canonical": "アリス",
    "target": "爱丽丝",
    "translation_note": "主角备注",
    "ambiguous_reason": "条件1：A；条件2：B",
    "related": ["ボブ"],
    "contexts": ["彼女が来た"],
}


def test_content_only_skips_source_and_related() -> None:
    assert _row_matches(ROW, "アリス") is True
    assert _row_matches(ROW, "アリス", content_only=True) is False
    assert _row_matches(ROW, "ボブ") is True
    assert _row_matches(ROW, "ボブ", content_only=True) is False


def test_content_only_keeps_target_note_ambiguous_context() -> None:
    for keyword in ("爱丽丝", "主角备注", "条件1", "彼女が来た"):
        assert _row_matches(ROW, keyword, content_only=True) is True


def test_search_fields_restrict_to_selected_field() -> None:
    assert _row_matches(ROW, "爱丽丝", search_fields="target") is True
    assert _row_matches(ROW, "アリス", search_fields="target") is False
    assert _row_matches(ROW, "主角备注", search_fields="note") is True
    assert _row_matches(ROW, "彼女が来た", search_fields="contexts") is True
    assert _row_matches(ROW, "爱丽丝", search_fields="contexts") is False


def test_search_score_uses_only_selected_fields() -> None:
    assert _search_score(ROW, "爱丽丝", search_fields="target") > 0
    assert _search_score(ROW, "アリス", search_fields="target") == 0


def test_search_score_prefers_source_then_target_then_context() -> None:
    source = _search_score(ROW, "アリス")
    target = _search_score(ROW, "爱丽丝")
    context = _search_score(ROW, "アリスが来た")
    assert source > target > context