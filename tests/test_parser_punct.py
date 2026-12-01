"""切句不得在连续标点中间断开。

原稿里 ``デュラララ!!タイプ`` 这类写法，种族名的 ``!!`` 是名字的一部分。
若切句落在两个 ``!`` 之间，块文本会变成 ``デュラララ!`` + 换行 + ``!`` + ``タイプ``，
匹配时先命中「作品名」形态的词条，种族语境就被译成作品名（DRRR → 无头骑士异闻录）。
"""

from __future__ import annotations

from cf_translate.extractor import extract_contexts_for_source
from cf_translate.parser import (
    _sentences_for_chunking,
    _split_balanced,
    extract_clean_chunks,
    split_sentences,
)

TEXT = "3ターン、デュラララ!!タイプの攻撃力と防御力と回復力を特大UP"


def test_sentences_for_chunking_keeps_punct_run():
    parts = _sentences_for_chunking(TEXT, max_chars=1000)
    assert parts == ["3ターン、デュラララ!!", "タイプの攻撃力と防御力と回復力を特大UP"]
    assert not any(part == "!" for part in parts)


def test_split_balanced_keeps_punct_run():
    parts = _split_balanced(TEXT, max_chars=12)
    assert "!" not in parts
    assert "".join(parts) == TEXT


def test_closing_bracket_stays_with_sentence():
    assert _sentences_for_chunking("「デュラララ!!」", max_chars=1000) == [
        "「デュラララ!!」"
    ]


def test_split_sentences_keeps_punct_run():
    text = "あ" * 100 + "!!" + "い" * 100
    assert split_sentences(text) == ["あ" * 100 + "!!", "い" * 100]


def test_chunk_text_has_no_broken_bang(tmp_path):
    source = tmp_path / "card.txt"
    source.write_text(TEXT, encoding="utf-8")
    chunks = extract_clean_chunks(source, max_chunk_chars=3000)
    assert chunks
    joined = "\n".join(chunk["text"] for chunk in chunks)
    assert "!\n!" not in joined
    assert "デュラララ!!" in joined


def test_context_keeps_punct_run():
    # 语境取的是「包含词条的那一句」，句界在两个 ``!`` 之后；
    # 旧正则会丢掉第二个 ``!``，得到 ``3ターン、デュラララ!``。
    contexts = extract_contexts_for_source("デュラララ!!", TEXT)
    assert contexts == ["3ターン、デュラララ!!"]