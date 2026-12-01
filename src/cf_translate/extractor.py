"""术语提炼：极简 5 字段解析、程序自动抓真实语境、提示词渲染与候选预警。

AI 只输出 ``src`` / ``tgt`` / ``category``（以及可选的
``related_characters`` / ``ambiguous_reason``）；``contexts`` 一律由本模块
从原文切块中自动抓取真实原句。提示词已明确禁止模型输出 ``contexts`` /
``note``；下面的过滤只用于防御模型越界多输出旧字段，并不表示提示词要求这些字段。
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any, Iterable

from .matcher import Matcher, term_key
from .paths import input_extract_dir, rules_dir
from .schema import is_ambiguous, is_standalone_span, related_of


SUPPORTED_INPUT_SUFFIXES = {".json", ".md", ".markdown", ".txt"}
# 切句：连续标点（``!!``、``！？``）算一个整体，不在串中间断开——
# 否则 ``デュラララ!!タイプ`` 会被切成 ``デュラララ!`` + ``タイプ``，
# 种族名被拆成作品名形态。
CONTEXT_SENTENCE_RE = re.compile(r"[^。！？!?\n]+(?:[。！？!?]+)?")


def read_rule(name: str, root: str | Path | None = None) -> str:
    path = rules_dir(root) / name
    if not path.is_file():
        raise FileNotFoundError(f"缺少规则文件：{path}")
    return path.read_text(encoding="utf-8-sig")


def iter_source_files(folder: Path, recursive: bool = True) -> list[Path]:
    """列出收件箱中支持的源文件，忽略隐藏文件与非文本格式。"""
    candidates = folder.rglob("*") if recursive else folder.iterdir()
    return [
        path
        for path in sorted(candidates)
        if path.is_file()
        and path.suffix.lower() in SUPPORTED_INPUT_SUFFIXES
        and not any(part.startswith(".") for part in path.relative_to(folder).parts)
    ]


def relative_source_name(path: Path, folder: Path) -> str:
    try:
        return path.relative_to(folder).as_posix()
    except ValueError:
        return path.name


def resolve_source_path(
    source_path: str,
    folder: Path | None = None,
    root: str | Path | None = None,
) -> Path:
    """把相对名 / 绝对路径统一解析到 input/to_extract 下的真实文件。"""
    text = str(source_path or "").strip()
    if not text:
        raise ValueError("source_path 不能为空")
    folder = folder or input_extract_dir(root)
    candidate = Path(text)
    if candidate.is_absolute():
        if not candidate.is_file():
            raise FileNotFoundError(text)
        return candidate
    in_folder = folder / text
    if in_folder.is_file():
        return in_folder
    root_candidate = Path(root).expanduser().resolve() / text if root else None
    if root_candidate and root_candidate.is_file():
        return root_candidate
    raise FileNotFoundError(text)


def _extract_json_candidate(text: str) -> str:
    stripped = (text or "").strip()
    stripped = re.sub(r"^```(?:json)?\s*", "", stripped, flags=re.I)
    stripped = re.sub(r"\s*```$", "", stripped)
    starts = [index for index in (stripped.find("["), stripped.find("{")) if index >= 0]
    if not starts:
        return stripped
    start = min(starts)
    opening = stripped[start]
    closing = "]" if opening == "[" else "}"
    end = stripped.rfind(closing)
    if end > start:
        stripped = stripped[start : end + 1]
    stripped = stripped.replace("\u00a0", " ").replace("\ufeff", "")
    stripped = re.sub(r",(\s*[}\]])", r"\1", stripped)
    stripped = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", stripped)
    return stripped


def tolerant_json_loads(text: str) -> Any:
    """容错解析模型返回的 JSON。"""
    candidate = _extract_json_candidate(text)
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        if candidate.startswith("[") or candidate.startswith("{"):
            try:
                return json.loads(candidate.replace("'", '"'))
            except json.JSONDecodeError:
                pass
    raise ValueError(f"模型返回不是合法 JSON：{candidate[:240]}")


def candidates_from_payload(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in (
            "items",
            "candidates",
            "add",
            "data",
            "results",
            "terms",
            "characters",
        ):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        if payload.get("src") or payload.get("canonical"):
            return [payload]
    return []


def _nfkc(text: str) -> str:
    """NFKC 归一化：把半角片假名（ﾎﾟｲｽﾞﾝ）折成全角（ポイズン）。

    原文里半角与全角混用很常见（如 ``お邪魔&ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ&ｳｨﾙｽ無効``），
    模型提交的是规范全角形，逐字比较会整条漏掉语境。
    """
    return unicodedata.normalize("NFKC", str(text or ""))


def surface_in_text(src: str, text: str) -> str:
    """返回 ``src`` 在原文里**独立出现**的实际形态；找不到时返回空串。

    模型习惯把半角片假名写成规范全角（``ﾎﾟｲｽﾞﾝﾌﾞﾚｲｸ`` → ``ポイズンブレイク``），
    但词库要收录原文真实形态，否则翻译时匹配不到。

    不能用逐字符偏移映射：NFKC 会把 ``ﾎ`` + ``ﾟ`` 两个字符合成 ``ポ`` 一个，
    偏移会错位。这里改用滑窗，对每个起点归一化后再比对。

    「独立出现」指前后都不紧邻片假名：``リー`` 不会因为 ``ジェリー`` 里有
    ``リー`` 三个字就判定存在，避免把别的词里的片段当成词条。
    """
    raw = str(src or "").strip()
    source = str(text or "")
    if not raw or not source:
        return ""
    start = 0
    while True:
        index = source.find(raw, start)
        if index < 0:
            break
        if is_standalone_span(source, index, index + len(raw)):
            return raw
        start = index + 1

    needle = _nfkc(raw)
    if not needle:
        return ""
    # 半角片假名最多 2 个字符折成 1 个，窗口开够即可覆盖。
    span = len(needle) * 2 + 2
    for begin in range(len(source)):
        window = source[begin : begin + span]
        if not _nfkc(window).startswith(needle):
            continue
        # 逐字符扩展，找到归一化后正好等于 needle 的最短原文片段。
        for end in range(begin + 1, min(len(source), begin + span) + 1):
            piece = source[begin:end]
            folded = _nfkc(piece)
            if folded == needle:
                if is_standalone_span(source, begin, end):
                    return piece
                break
            if len(folded) > len(needle):
                break
    return ""


def _standalone_hit(haystack: str, needle: str) -> int:
    """返回 ``needle`` 在 ``haystack`` 里第一个独立出现的位置。"""
    start = 0
    while True:
        index = haystack.find(needle, start)
        if index < 0:
            return -1
        if is_standalone_span(haystack, index, index + len(needle)):
            return index
        start = index + 1


def extract_contexts_for_source(
    src: str,
    chunk_text: str,
    max_items: int = 10,
    exact: bool = False,
) -> list[str]:
    """从原文切块中抓取包含 ``src`` 的真实原句（去重、限量）。

    ``exact=False``（默认，提炼阶段用）：两边都做 NFKC 归一化后比对，
    半角原文也能命中全角词条，避免模型提交规范全角时整条漏抓。

    ``exact=True``（按需语境匹配用）：只认原文里的**精确形态**，
    半角 ``ﾎﾟｲｽﾞﾝ`` 不会被 ``ポイズン`` 命中——人工补语境时要求字面一致。

    返回的都是**原文原样**的句子，不改动字符形态。
    """
    raw = str(src or "").strip()
    text = str(chunk_text or "")
    if not raw or not text:
        return []
    needle = raw if exact else _nfkc(raw)
    if not needle:
        return []

    contexts: list[str] = []
    for match in CONTEXT_SENTENCE_RE.finditer(text):
        sentence = match.group(0).strip()
        if not sentence:
            continue
        haystack = sentence if exact else _nfkc(sentence)
        index = _standalone_hit(haystack, needle)
        if index < 0:
            continue
        if len(sentence) > 400:
            start = max(0, index - 120)
            sentence = sentence[start : start + 320].strip()
        if sentence not in contexts:
            contexts.append(sentence)
        if len(contexts) >= max(1, int(max_items)):
            break
    if contexts:
        return contexts
    # 兜底：词条在语料里只剩复合形态时（ﾊｯｷﾝｸﾞﾊﾟﾈﾙ 只出现在
    # ﾊｯｷﾝｸﾞﾊﾟﾈﾙマルチチェイン 里），「独立出现」永远抓不到句子。
    # 退回串匹配，取命中所在的那一行（超长则取前后 320 字），
    # 保证词条至少有一条真实出处，不至于语境为空。
    index = text.find(raw)
    if index < 0 and needle != raw:
        index = text.find(needle)
    if index < 0:
        return []
    line_start = text.rfind("\n", 0, index) + 1
    line_end = text.find("\n", index)
    if line_end < 0:
        line_end = len(text)
    line = text[line_start:line_end].strip()
    if 0 < len(line) <= 320:
        return [line]
    return [text[max(0, index - 120) : index + 200].strip()]


def reference_for_text(text: str, matcher: Matcher | None = None) -> list[dict[str, Any]]:
    """返回切块命中的已发布参考词（去重、按首次出现排序）。"""
    matcher = matcher or Matcher.load(fold_width=False)
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for match in matcher.match(text or ""):
        key = str(match.get("key") or term_key(match))
        if not key or key in seen:
            continue
        seen.add(key)
        row = {
            "src": match.get("src"),
            "target": match.get("target"),
            "category": match.get("category") or match.get("domain"),
            "kind": match.get("kind"),
            "ambiguous": is_ambiguous(match),
            "ambiguous_reason": match.get("ambiguous_reason", ""),
            # 参考词库用契约同名字段，模型照着这个键名回填 related_characters。
            "related_characters": match.get("related") or [],
        }
        note = str(match.get("translation_note") or "").strip()
        if note:
            row["translation_note"] = note
        result.append(row)
    return result


def _staging_reference_rows(
    text: str,
    root: str | Path | None = None,
) -> list[dict[str, Any]]:
    """把草稿区里**还没进发布词库**的条目按当前切块命中情况挑出来。

    命中判定与翻译阶段共用同一个 ``Matcher``（归一化 / 长词优先 / 短词独立），
    不再用裸子串：半角片假名、短词粘连、长短重叠都按词库口径处理，
    否则同一词会重复提炼、或者本该提炼的词被误判为已存在。
    已在发布词库里的条目由 :func:`reference_for_text` 负责，这里只补差集。
    """
    from .store import load_staging

    source = str(text or "")
    if not source:
        return []
    release_sources = Matcher.load(root, fold_width=False).known_sources()
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in load_staging(root).get("candidates") or []:
        if not isinstance(item, dict):
            continue
        src = str(item.get("src") or "").strip()
        target = str(item.get("target") or "").strip()
        if not src or not target or src in seen or src in release_sources:
            continue
        if str(item.get("status") or "pending") == "ignored":
            continue
        seen.add(src)
        candidates.append(item)
    if not candidates:
        return []
    statuses = {str(item.get("status") or "pending") for item in candidates}
    staged = Matcher(
        terms=candidates,
        statuses=statuses | {"pending", "approved"},
        fold_width=False,
    )
    by_src = {str(item.get("src") or "").strip(): item for item in candidates}
    rows: list[dict[str, Any]] = []
    for match in staged.match(source):
        item = by_src.get(str(match.get("src") or ""))
        if item is None:
            continue
        row = {
            "src": match.get("src"),
            "target": match.get("target"),
            "category": match.get("category") or "",
            "kind": "staging",
            "ambiguous": is_ambiguous(match),
            "ambiguous_reason": match.get("ambiguous_reason", ""),
            "related_characters": match.get("related") or [],
        }
        note = str(match.get("translation_note") or "").strip()
        if note:
            row["translation_note"] = note
        rows.append(row)
    return rows


def render_extraction_prompt(
    text: str,
    ref_glossary: Iterable[dict[str, Any]] | None = None,
    root: str | Path | None = None,
    template: str | None = None,
    include_staging: bool = True,
) -> str:
    """渲染 ``rules/term_extraction.md``：显式替换占位符，避开示例双花括号。

    ``include_staging`` 为真时，把草稿区里命中当前切块的词条并入参考词库，
    避免同一词在不同文件里被重复提炼。
    """
    template = template if template is not None else read_rule("term_extraction.md", root)
    reference = list(ref_glossary or [])
    if include_staging:
        known = {str(row.get("src") or "") for row in reference if isinstance(row, dict)}
        for row in _staging_reference_rows(text, root):
            if row["src"] not in known:
                known.add(row["src"])
                reference.append(row)
    reference_text = (
        json.dumps(reference, ensure_ascii=False, indent=2) if reference else "[]"
    )
    return (
        template.replace("{ref_glossary}", reference_text)
        .replace("{text}", str(text or ""))
    )


def _drop_model_meta(item: dict[str, Any]) -> dict[str, Any]:
    """防御性清理：提示词禁止 contexts/note，若模型越界返回这些键则丢弃。"""
    cleaned = {
        key: value
        for key, value in item.items()
        if key not in {"contexts", "context", "note", "notes"}
    }
    return cleaned


def normalize_extracted_items(
    items: Iterable[dict[str, Any]],
    chunk_text: str = "",
    source_doc: str = "",
    task_id: str = "",
) -> list[dict[str, Any]]:
    """把极简字段（含旧键名）统一成草稿，并自动抓取真实语境。

    ``src`` 会被还原成原文里**实际出现的形态**：模型常把半角片假名写成
    规范全角，若直接入库，翻译阶段按原文匹配就会漏词。

    只有**角色名**需要核对「原文独立出现」——防止把 ``ジェリー`` 里的
    ``リー`` 当成角色。机制 / 专名不做该拒收校验，模型提交的写法可直接入库。
    """
    result: list[dict[str, Any]] = []
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        cleaned = _drop_model_meta(raw)
        src = str(cleaned.get("src") or cleaned.get("source") or "").strip()
        # 兼容旧键名：target/tgt、kind/domain/category、related_*。
        cleaned.setdefault("target", cleaned.get("tgt") or "")
        if "category" not in cleaned:
            domain = str(cleaned.get("domain") or "").strip()
            if domain in {"机制", "专名"}:
                cleaned["category"] = domain
            elif str(cleaned.get("kind") or "").lower() in {"character", "char", "alias"}:
                cleaned["category"] = "角色"
        category = str(cleaned.get("category") or "").strip()
        if src and chunk_text:
            # 能对上原文真实形态就覆盖；对不上时只有角色名算「原文无此写法」。
            surface = surface_in_text(src, chunk_text)
            if surface:
                cleaned["src"] = surface
                src = surface
            elif category == "角色":
                cleaned["_not_in_source"] = True
        ctx = (
            []
            if cleaned.get("_not_in_source")
            else extract_contexts_for_source(src, chunk_text) if src else []
        )
        # 关联角色统一成 related：提示词契约写 related_characters，
        # 下游（任务门禁、草稿合并、词库）只认 related 一个键。
        related = related_of(cleaned)
        for key in ("related_characters",):
            cleaned.pop(key, None)
        if cleaned.get("category") != "角色":
            related = []
        if related:
            cleaned["related"] = related
        else:
            cleaned.pop("related", None)
        result.append(
            {
                **cleaned,
                "contexts": ctx,
                "source_doc": source_doc or cleaned.get("source_doc", ""),
                "task_id": task_id or cleaned.get("task_id", ""),
            }
        )
    return result


def prepare_extraction_payload(
    source_path: str = "",
    max_chunk_chars: int = 3000,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """不创建任务的一次性预览（MCP 工具与单测共用）。"""
    from .parser import extract_clean_chunks
    from .paths import get_project_root

    base = get_project_root(root)
    folder = input_extract_dir(base)
    files: list[Path] = []
    if source_path:
        files = [resolve_source_path(source_path, folder, base)]
    else:
        files = iter_source_files(folder)
    # 提炼阶段的参考词库按原文半角/全角区分，不折叠宽度。
    matcher = Matcher.load(base, fold_width=False)
    chunks: list[dict[str, Any]] = []
    for path in files:
        relative = relative_source_name(path, folder)
        for chunk in extract_clean_chunks(path, max_chunk_chars=max_chunk_chars):
            chunk["source_doc"] = relative
            chunk["reference_terms"] = reference_for_text(chunk["text"], matcher)
            chunks.append(chunk)
    return {
        "ok": True,
        "files": [relative_source_name(path, folder) for path in files],
        "total_files": len(files),
        "truncated": False,
        "chunks": chunks,
        "prompt": read_rule("term_extraction.md", base),
        "reference_glossary": [
            item
            for item in (reference_for_text("\n".join(chunk["text"] for chunk in chunks), matcher))
        ],
        "max_chunk_chars": max_chunk_chars,
    }


# 兼容别名：旧调用方仍可用 preview 名称。
prepare_extraction_preview = prepare_extraction_payload