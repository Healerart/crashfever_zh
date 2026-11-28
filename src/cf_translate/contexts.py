"""按需语境匹配：从本地原稿里为已入库词条补抓真实原句。

与提炼阶段的自动抓取不同，这里是**人工触发的补充手段**：

* 词条已经存在（在 ``data/release/`` 里），只是语境为空或需要刷新；
* 扫描范围是本机 ``input/`` 下的原稿，不依赖任何任务状态；
* 只读原稿、只写词条语境，不改译名、不改状态。

匹配用 NFKC 归一化比对，所以词库写全角、原稿写半角也能命中。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from .extractor import extract_contexts_for_source
from .paths import get_project_root, input_extract_dir, input_translate_dir
from .parser import parse_document
from .schema import merge_contexts, normalize_contexts

# 单次按需匹配最多处理多少条词条（0 表示不限）。
MAX_TERMS_PER_RUN = 2000
# 每条词条最多补到多少条语境（与词库容量一致）。
MAX_CONTEXTS_PER_TERM = 10
# 单次扫描最多读多少个原稿文件（0 表示不限，默认全量）。
# 原稿解析结果按文件指纹缓存，所以首次全量较慢，之后接近瞬时。
MAX_SOURCE_FILES = 0


def _iter_sources(root: Path) -> Iterable[Path]:
    """按固定顺序遍历两份收件箱里的原稿。"""
    count = 0
    for folder in (input_translate_dir(root), input_extract_dir(root)):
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


def match_contexts_for_terms(
    terms: list[dict[str, Any]],
    root: str | Path | None = None,
    refresh: bool = False,
    max_contexts: int = MAX_CONTEXTS_PER_TERM,
) -> dict[str, Any]:
    """为给定词条从原稿中补抓语境。

    * ``refresh=False``（默认）：只在语境不足 ``max_contexts`` 时补抓，
      已经满额的条目直接跳过，不再扫描原稿。
    * ``refresh=True``：丢弃已有语境，按精确形态重新抓取。
    * 匹配始终按原文**精确形态**，半角不匹配全角。
    """
    base = get_project_root(root)
    targets = [item for item in terms if isinstance(item, dict)]
    if not targets:
        return {"ok": True, "items": [], "matched_terms": 0, "total_contexts": 0}

    limit = max(1, int(max_contexts))
    # 词条原文 → 累积中的语境列表；已满额且不刷新时不进桶，省掉后续扫描。
    buckets: dict[str, list[str]] = {}
    for item in targets:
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
    for path in _iter_sources(base):
        if all(len(bucket) >= limit for bucket in buckets.values()):
            break
        text = _source_text(path)
        if not text:
            continue
        scanned_files += 1
        label = _source_label(path, base)
        for src, bucket in buckets.items():
            if len(bucket) >= limit:
                continue
            found = extract_contexts_for_source(
                src, text, max_items=limit, exact=True
            )
            if found:
                merged = merge_contexts(bucket, found, limit=limit)
                # 只给「本次新进来」的句子记来源，已有语境不动。
                for sentence in merged:
                    if sentence not in bucket and sentence not in sources[src]:
                        sources[src][sentence] = label
                bucket[:] = merged

    items: list[dict[str, Any]] = []
    total_contexts = 0
    for item in targets:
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
        "skipped_full": len(targets) - len(buckets),
        "refresh": bool(refresh),
    }
