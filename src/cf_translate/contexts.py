"""按需语境匹配：从本地原稿里为已入库词条补抓真实原句。

与提炼阶段的自动抓取不同，这里是**人工触发的补充手段**：

* 词条已经存在（在 ``data/release/`` 里），只是语境为空或需要刷新；
* 扫描范围是 ``input/to_extract`` 下的原稿，不依赖任何任务状态；
* 只读原稿、只写词条语境，不改译名、不改状态。

匹配按**原文精确形态**（首字符分桶 + ``startswith``），所以词库写全角时
半角原稿不命中；预筛阶段用 NFKC 折叠字符集，只用于跳过确定不命中的文件。
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from .extractor import CONTEXT_SENTENCE_RE, _nfkc, extract_contexts_for_source
from .paths import get_project_root, input_extract_dir
from .parser import parse_document
from .schema import is_standalone_span, merge_contexts, normalize_contexts

# 单次按需匹配最多处理多少条词条（0 表示不限）。
MAX_TERMS_PER_RUN = 2000
# 语境放宽判定用的片假名范围，与 schema.is_standalone_span 保持一致。
_KATAKANA_CHAR = re.compile(r"[\u30a1-\u30fa\u30fd\u30fe]")
# 每条词条最多补到多少条语境（与词库容量一致）。
MAX_CONTEXTS_PER_TERM = 10
# 单次扫描最多读多少个原稿文件（0 表示不限，默认全量）。
# 原稿解析结果按文件指纹缓存，所以首次全量较慢，之后接近瞬时。
MAX_SOURCE_FILES = 0


def _iter_sources(root: Path) -> Iterable[Path]:
    """遍历 ``input/to_extract`` 下的原稿。

    只扫这一份收件箱：``to_translate`` 是同一批原文的另一份拷贝，
    两边都扫等于全量跑两遍。语境只认原文形态，与翻译任务无关。
    """
    count = 0
    for folder in (input_extract_dir(root),):
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob("*")):
            if not path.is_file():
                continue
            if path.suffix.lower() not in {".json", ".md", ".txt"}:
                continue
            yield path
            count += 1
            if MAX_SOURCE_FILES and count >= MAX_SOURCE_FILES:
                return


# 原稿解析缓存：路径 → (指纹, 纯文本)。全量上万文件时，解析是主要耗时，
# 文件不变就不重复解析。
_SOURCE_TEXT_CACHE: dict[str, tuple[tuple, str]] = {}
_SOURCE_TEXT_CACHE_LIMIT = 20000


def _source_text(path: Path) -> str:
    """把原稿还原成纯文本：JSON 取可翻译字段，其余按原文。

    结果按「修改时间 + 大小」缓存，原稿不变时直接复用，避免每次全量重解析。
    """
    try:
        stat = path.stat()
    except OSError:
        return ""
    key = str(path)
    fingerprint = (stat.st_mtime_ns, stat.st_size)
    hit = _SOURCE_TEXT_CACHE.get(key)
    if hit is not None and hit[0] == fingerprint:
        return hit[1]
    try:
        units = parse_document(path)
    except Exception:
        return ""
    text = "\n".join(
        str(unit.get("source") or unit.get("src") or "") for unit in units
    )
    if len(_SOURCE_TEXT_CACHE) >= _SOURCE_TEXT_CACHE_LIMIT:
        _SOURCE_TEXT_CACHE.clear()
    _SOURCE_TEXT_CACHE[key] = (fingerprint, text)
    return text


def _raw_source(path: Path) -> str:
    """原稿原始文本，仅用于跳过前的廉价预筛（不做 JSON 解析）。

    解析上万份 JSON 是扫描的主要成本；先在原文上做字符/整词预筛，
    确定不命中的文件连 ``parse_document`` 都不必调用。
    """
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _source_label(path: Path, root: Path) -> str:
    """来源标签：相对 input/ 的路径，取最后两级便于阅读。"""
    try:
        rel = path.relative_to(root / "input").as_posix()
    except ValueError:
        rel = path.name
    parts = rel.split("/")
    return "/".join(parts[-2:]) if len(parts) > 2 else rel


def clear_source_text_cache() -> None:
    """清空原稿解析缓存（原稿批量更新后调用）。"""
    _SOURCE_TEXT_CACHE.clear()


def _prefilter_chars(needles: Iterable[str]) -> set[str]:
    """候选词条的预筛字符集。

    文件里只要出现这些字符之一才值得做后续扫描（NFKC 归一化、切句、
    逐字符匹配）；一个都没有的文件直接跳过，省掉最贵的归一化与切句。

    同时收**原形态与折叠形态**的字符：词条写全角、原稿写半角时，
    半角文件里没有全角字符，只按原形态判断会把命中文件误跳过。
    """
    chars: set[str] = set()
    for needle in needles:
        raw = str(needle or "").strip()
        if not raw:
            continue
        chars.update(raw)
        chars.update(_nfkc(raw))
    return chars


def _build_scan_index(terms: Iterable[str]) -> dict[str, list[str]]:
    """按首字符给词条分桶，供逐字符扫描。

    不用一条大正则：词条上千时，正则要在每个字符位置尝试上千个分支，
    22 万字符的文件单次扫描要 1.2 秒。改成「按首字符查桶 + startswith」
    后，每个位置只需试该字符开头的几个词条（实测快 10 倍）。

    桶内按长度倒序，保证同一起点先试长词；同一起点的多个词条都会被
    返回，所以「ヒューマンユニット」与「ユニ」这类嵌套词不会互相吞掉。
    """
    index: dict[str, list[str]] = {}
    for term in {t for t in terms if t}:
        index.setdefault(term[0], []).append(term)
    for bucket in index.values():
        bucket.sort(key=len, reverse=True)
    return index


def _terms_at(text: str, index: int, terms: list[str]) -> list[str]:
    """列出在 ``index`` 位置起始的全部词条（长词在前）。"""
    return [term for term in terms if text.startswith(term, index)]


def _prefix_then_known(text: str, end: int, index: dict[str, list[str]]) -> bool:
    """前缀型词条：紧接的片假名若是另一个已收录词条的开头，仍算独立出现。

    拆分后的商品/活动前缀（``初心者応援``、``超フェス``）在原文里总是紧接
    ``パック`` / ``チケット`` 等后缀，按普通判定会被当成粘连而拿不到任何语境。
    这里只放宽「后接已知词条」一种情况；``ジェリー`` 里的 ``リー``（前接粘连）
    与 ``ユニット`` 里的 ``ユニ``（后接未知片假名）仍按原规则拒绝。
    """
    if end >= len(text):
        return False
    char = text[end]
    if not _KATAKANA_CHAR.match(char):
        return False
    return bool(_terms_at(text, end, index.get(char) or []))


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    """按句切分，返回每句的 (起, 止) 区间。每个文件只切一次。"""
    return [(m.start(), m.end()) for m in CONTEXT_SENTENCE_RE.finditer(text)]


def _span_of(spans: list[tuple[int, int]], index: int) -> tuple[int, int]:
    """二分定位包含 ``index`` 的句子区间。"""
    low, high = 0, len(spans) - 1
    while low <= high:
        mid = (low + high) // 2
        start, end = spans[mid]
        if index < start:
            high = mid - 1
        elif index >= end:
            low = mid + 1
        else:
            return start, end
    return index, index


def _combo_members(term: str) -> set[str]:
    """组合名的成员集合（``A＆B`` / ``A&B`` / ``A×B``）。"""
    if not any(sep in term for sep in ("＆", "&", "×")):
        return set()
    parts = {term}
    for sep in ("＆", "&", "×"):
        parts = {piece for part in parts for piece in part.split(sep)}
    return {part for part in parts if part and part != term}


def _scan_terms(
    index: dict[str, list[str]],
    text: str,
    buckets: dict[str, list[str]],
    limit: int,
) -> list[tuple[str, str]]:
    """一次扫完文本，返回 (词条, 原句) 列表。

    逐字符查首字符桶，桶内按长度倒序尝试 startswith，再按**最长命中优先**
    去掉被更长词条完整覆盖的短词。

    不做这一步会产出大量假语境：``ユニ``（角色名）会命中 ``ユニット``
    （角色/单位）里的子串，``ペイン`` 会命中 ``ペイント``，``パネル``
    会几乎全部来自 ``ダメージパネル`` 这类复合词。语境是给人工核对与
    注入翻译看的，串到别的词上就失去意义。
    """
    spans = _sentence_spans(text)
    if not spans:
        return []
    # 同一句里可能命中多个词条，句子只切一次，按 (词条, 句号) 去重。
    # 第一遍：收集全部命中及其字符区间。
    raw: list[tuple[str, int, int]] = []
    for pos, char in enumerate(text):
        candidates = index.get(char)
        if not candidates:
            continue
        for term in _terms_at(text, pos, candidates):
            # 不是独立出现就不算：リー 不该命中 ジェリー 里的片段。
            # 但「前缀 + 已收录后缀」例外：初心者応援 后面紧跟 パック 时仍要收语境。
            if not is_standalone_span(text, pos, pos + len(term)) and not _prefix_then_known(
                text, pos + len(term), index
            ):
                continue
            raw.append((term, pos, pos + len(term)))
    if not raw:
        return []

    # 第二遍：被更长命中完整覆盖的短词让位。
    # 同一起点的词条桶已按长度倒序，这里再按区间覆盖判断，
    # 才能处理起点不同的嵌套（如 マルチチェイン 里的 チェイン）。
    spans_by_len = sorted(raw, key=lambda row: row[2] - row[1], reverse=True)
    kept: list[tuple[str, int, int]] = []
    for term, begin, stop in raw:
        length = stop - begin
        covered = any(
            other != term and other_begin <= begin and other_stop >= stop
            and (other_stop - other_begin) > length
            # 组合名里的成员不算被覆盖：阿良々木火憐＆月火 命中时，
            # 阿良々木火憐 本身仍是独立条目，需要自己的语境。
            and term not in _combo_members(other)
            for other, other_begin, other_stop in spans_by_len
        )
        if not covered:
            kept.append((term, begin, stop))

    sentence_cache: dict[int, str] = {}
    seen: set[tuple[str, int]] = set()
    hits: list[tuple[str, str]] = []
    for term, pos, _stop in kept:
        # 索引里可能装着完整词库（用于判断覆盖），只收集本次要补的词条。
        if term not in buckets:
            continue
        start, end = _span_of(spans, pos)
        if end <= start or (term, start) in seen:
            continue
        seen.add((term, start))
        sentence = sentence_cache.get(start)
        if sentence is None:
            sentence = text[start:end].strip()
            if sentence and len(sentence) > 400:
                # 与 extract_contexts_for_source 一致：以命中点为中心截 320 字。
                offset = pos - start
                cut = max(0, offset - 120)
                sentence = sentence[cut : cut + 320].strip()
            sentence_cache[start] = sentence
        if sentence:
            hits.append((term, sentence))
    return hits


def match_contexts_for_terms(
    terms: list[dict[str, Any]],
    root: str | Path | None = None,
    refresh: bool = False,
    max_contexts: int = MAX_CONTEXTS_PER_TERM,
    progress: "Callable[[int, int, int], None] | None" = None,
    vocabulary: "Iterable[str] | None" = None,
) -> dict[str, Any]:
    """为给定词条从原稿中补抓语境。

    * ``refresh=False``（默认）：只在语境不足 ``max_contexts`` 时补抓，
      已经满额的条目直接跳过，不再扫描原稿。
    * ``refresh=True``：丢弃已有语境，按精确形态重新抓取。
    * 匹配始终按原文**精确形态**，半角不匹配全角。
    * ``vocabulary``：完整词库（原文列表）。只补单条时传入，才能判断
      ``パネル`` 是否被 ``お邪魔パネル`` 覆盖；缺省则只用待补词条自身。
    """
    base = get_project_root(root)
    targets = [item for item in terms if isinstance(item, dict)]
    if not targets:
        return {"ok": True, "items": [], "matched_terms": 0, "total_contexts": 0}

    limit = max(1, int(max_contexts))
    # 每个条目各自待匹配；关联角色已是独立条目，不再从父级展开。
    work: list[dict[str, Any]] = [item for item in targets]
    # 词条原文 → 累积中的语境列表；已满额且不刷新时不进桶，省掉后续扫描。
    buckets: dict[str, list[str]] = {}
    for item in work:
        src = str(item.get("src") or "").strip()
        if not src:
            continue
        existing = [] if refresh else normalize_contexts(item.get("contexts"), limit=limit)
        if not refresh and len(existing) >= limit:
            continue
        buckets[src] = list(existing)

    if not buckets:
        return {
            "ok": True,
            "items": [],
            "matched_terms": 0,
            "total_contexts": 0,
            "scanned_files": 0,
            "skipped_full": len(targets),
            "refresh": bool(refresh),
        }

    scanned_files = 0
    # 语境原句 → 来源文档（相对 input/ 的路径），供人工回溯。
    sources: dict[str, dict[str, str]] = {src: {} for src in buckets}
    # 按首字符分桶后逐字符扫描：逐词调 extract_contexts_for_source 会把
    # 同一段文本切句上千遍（1.2 万文件 × 2 千词条），实测慢 50 倍以上。
    # 覆盖判断要用完整词库：只补一条时 buckets 里就它自己，
    # 否则 パネル 会重新命中 お邪魔パネル 这类复合词。
    index_terms = set(buckets)
    if vocabulary:
        index_terms.update(str(v) for v in vocabulary if str(v))
    scan_index = _build_scan_index(index_terms)
    filter_chars = _prefilter_chars(buckets)
    # 第二层预筛：候选词条拼成一条正则，C 层一次扫完。
    # 文件里没有任何待补词条 → 一定不会命中（覆盖判断只会减少命中，不会新增）。
    filter_re = (
        re.compile("|".join(re.escape(src) for src in sorted(buckets, key=len, reverse=True)))
        if buckets
        else None
    )
    sources_list = list(_iter_sources(base))
    total_files = len(sources_list)
    # 进度按「已遍历文件」计数并按时间节流：命中预筛的文件只有几十个，
    # 若按命中数每 50 个回报一次，单条刷新会长时间停在 0%。
    last_report = 0.0

    def _tick(visited: int, force: bool = False) -> None:
        nonlocal last_report
        if progress is None:
            return
        now = time.monotonic()
        if force or now - last_report >= 0.4:
            last_report = now
            progress(visited, total_files, len(buckets))

    _tick(0, force=True)
    for visited, path in enumerate(sources_list, 1):
        if all(len(bucket) >= limit for bucket in buckets.values()):
            break
        try:
            raw = _raw_source(path)
            # JSON 里若出现 \uXXXX 转义，原文看不到假名，预筛会误跳过：
            # 这类文件退回解析后的文本再判断。
            if raw and "\\u" not in raw:
                if filter_chars and not any(char in raw for char in filter_chars):
                    # 不含任何候选字符：一定不会命中，跳过解析。
                    continue
                if filter_re is not None and not filter_re.search(raw):
                    # 字符有、但整词一个都不在：同样不会命中。
                    continue
            text = _source_text(path)
            if not text:
                continue
            if filter_chars and not any(char in text for char in filter_chars):
                continue
            if filter_re is not None and not filter_re.search(text):
                continue
            scanned_files += 1
            label = _source_label(path, base)
            if not scan_index:
                # 没有可用词条（全为空），无需扫描。
                for src, bucket in buckets.items():
                    if len(bucket) >= limit:
                        continue
                    found = extract_contexts_for_source(src, text, max_items=limit, exact=True)
                    if found:
                        merged = merge_contexts(bucket, found, limit=limit)
                        for sentence in merged:
                            if sentence not in bucket and sentence not in sources[src]:
                                sources[src][sentence] = label
                        bucket[:] = merged
                continue
            for src, sentence in _scan_terms(scan_index, text, buckets, limit):
                bucket = buckets[src]
                if len(bucket) >= limit:
                    continue
                merged = merge_contexts(bucket, [sentence], limit=limit)
                for kept in merged:
                    if kept not in bucket and kept not in sources[src]:
                        sources[src][kept] = label
                bucket[:] = merged
        finally:
            _tick(visited)
    _tick(len(sources_list), force=True)

    items: list[dict[str, Any]] = []
    total_contexts = 0
    for item in work:
        src = str(item.get("src") or "").strip()
        bucket = buckets.get(src)
        if not bucket:
            continue
        total_contexts += len(bucket)
        items.append(
            {
                "src": src,
                "contexts": bucket,
                # 语境 → 来源文档，前端在每条原句下标注出处。
                "context_sources": sources.get(src) or {},
                # 调用方按身份定位回写目标：草稿用 id，历史词库行用 row_id。
                "id": str(item.get("id") or ""),
                "row_id": str(item.get("row_id") or ""),
                "category": str(item.get("category") or ""),
            }
        )

    return {
        "ok": True,
        "items": items,
        "matched_terms": len(items),
        "total_contexts": total_contexts,
        "scanned_files": scanned_files,
        "skipped_full": len(work) - len(buckets),
        "refresh": bool(refresh),
    }
