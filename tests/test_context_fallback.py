"""语境抓取：独立出现优先，抓不到时退回串匹配兜底。"""

from cf_translate.extractor import extract_contexts_for_source


def test_prefers_standalone_sentence() -> None:
    text = "お邪魔&ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ&ｳｨﾙｽ無効。"
    got = extract_contexts_for_source("ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ", text, exact=True)
    assert got == ["お邪魔&ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ&ｳｨﾙｽ無効。"]


def test_falls_back_to_substring_line() -> None:
    text = '{\n  "name": "青色･お邪魔･ﾊｯｷﾝｸﾞﾊﾟﾈﾙマルチチェイン",\n}'
    got = extract_contexts_for_source("ﾊｯｷﾝｸﾞﾊﾟﾈﾙ", text, exact=True)
    assert got == ['"name": "青色･お邪魔･ﾊｯｷﾝｸﾞﾊﾟﾈﾙマルチチェイン",']


def test_fallback_line_is_capped_at_320() -> None:
    line = "x" * 400 + "ﾊｯｷﾝｸﾞﾊﾟﾈﾙ" + "y" * 400
    got = extract_contexts_for_source("ﾊｯｷﾝｸﾞﾊﾟﾈﾙ", line, exact=True)
    assert len(got) == 1
    assert len(got[0]) <= 320


def test_returns_empty_when_absent() -> None:
    assert extract_contexts_for_source("ﾊｯｷﾝｸﾞﾊﾟﾈﾙ", "何もない", exact=True) == []


def test_exact_mode_keeps_width() -> None:
    text = "ポイズンブレイク&ウィルス無効。"
    assert extract_contexts_for_source("ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ", text, exact=True) == []
    assert extract_contexts_for_source("ポイズンブレイク", text, exact=True) == [
        "ポイズンブレイク&ウィルス無効。"
    ]