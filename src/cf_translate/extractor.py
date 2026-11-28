"""术语提炼：极简 5 字段解析、程序自动抓真实语境、提示词渲染与候选预警。

AI 只输出 ``src`` / ``tgt`` / ``category``（以及可选的
``related_characters`` / ``ambiguous_reason``）；``contexts`` 一律由本模块
从原文切块中自动抓取真实原句。提示词已明确禁止模型输出 ``contexts`` /
``note``；下面的过滤只用于防御模型越界多输出旧字段，并不表示提示词要求这些字段。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

from .matcher import Matcher
from .noise import COMMON_WORDS
from .paths import input_extract_dir, rules_dir
from .schema import as_string_list


SUPPORTED_INPUT_SUFFIXES = {".json", ".md", ".markdown", ".txt"}
CONTEXT_SENTENCE_RE = re.compile(r"[^。！？!?\n]+[。！？!?]?")
_UNLISTED_STOP = {
    "プレイヤー",
    "キャラクター",
    "モンスター",
    "エネミー",
    "ユーザー",
    "ゲーム",
    "ステージ",
    "クエスト",
    "データ",
    "レベル",
    "ポイント",
    "アイテム",
    "テキスト",
    "メッセージ",
    "バトル",
    "チーム",
    "パーティー",
    "デッキ",
    "カード",
    "イベント",
    "ストーリー",
    "システム",
    "プログラム",
    "サービス",
    "コンテンツ",
    "リザルト",
    "ミッション",
    "ログイン",
    "ボーナス",
    "チャンス",
    "タイミング",
    "ケース",
    "パターン",
    "ルール",
    "スタート",
    "スタイル",
    "スピード",
    "サイズ",
    "タイプ",
    "シリーズ",
    "セリフ",
    "セット",
    "コーナー",
    "センター",
}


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
            "aliases",
        ):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        if payload.get("src") or payload.get("canonical"):
            return [payload]
    return []


def extract_contexts_for_source(
    src: str,
    chunk_text: str,
    max_items: int = 3,
) -> list[str]:
    """从原文切块中抓取包含 ``src`` 的真实原句（去重、限量）。"""
    needle = str(src or "").strip()
    text = str(chunk_text or "")
    if not needle or not text:
        return []
    contexts: list[str] = []
    for match in CONTEXT_SENTENCE_RE.finditer(text):
        sentence = match.group(0).strip()
        if not sentence or needle not in sentence:
            continue
        if len(sentence) > 400:
            index = sentence.find(needle)
            start = max(0, index - 120)
            sentence = sentence[start : start + 320].strip()
        if sentence not in contexts:
            contexts.append(sentence)
        if len(contexts) >= max(1, int(max_items)):
            break
    return contexts


def reference_for_text(text: str, matcher: Matcher | None = None) -> list[dict[str, Any]]:
    """返回切块命中的已发布参考词（去重、按首次出现排序）。"""
    matcher = matcher or Matcher.load()
    seen: set[tuple[str, str]] = set()
    result: list[dict[str, Any]] = []
    for match in matcher.match(text or ""):
        key = (str(match.get("kind")), str(match.get("src")))
        if key in seen:
            continue
        seen.add(key)
        result.append(
            {
                "src": match.get("src"),
                "target": match.get("target"),
                "category": match.get("category") or match.get("domain"),
                "kind": match.get("kind"),
                "alias_kind": match.get("alias_kind", ""),
                "ambiguous": bool(match.get("ambiguous")),
                "ambiguous_reason": match.get("ambiguous_reason", ""),
                "related": match.get("related") or [],
                "related_character": match.get("canonical")
                if match.get("kind") == "alias"
                else "",
            }
        )
    return result


def render_extraction_prompt(
    text: str,
    ref_glossary: Iterable[dict[str, Any]] | None = None,
    root: str | Path | None = None,
    template: str | None = None,
) -> str:
    """渲染 ``rules/term_extraction.txt``：显式替换占位符，避开示例双花括号。"""
    template = template if template is not None else read_rule("term_extraction.txt", root)
    reference = list(ref_glossary or [])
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
    """把极简字段（含旧键名）统一成草稿，并自动抓取真实语境。"""
    result: list[dict[str, Any]] = []
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        cleaned = _drop_model_meta(raw)
        src = str(cleaned.get("src") or cleaned.get("source") or "").strip()
        ctx = extract_contexts_for_source(src, chunk_text) if src else []
        # 兼容旧键名：target/tgt、kind/domain/category、related_*。
        cleaned.setdefault("target", cleaned.get("tgt") or "")
        if "category" not in cleaned:
            domain = str(cleaned.get("domain") or "").strip()
            if domain in {"机制", "专名"}:
                cleaned["category"] = domain
            elif str(cleaned.get("kind") or "").lower() in {"character", "char", "alias"}:
                cleaned["category"] = "角色"
        result.append(
            {
                **cleaned,
                "contexts": ctx,
                "source_doc": source_doc or cleaned.get("source_doc", ""),
                "task_id": task_id or cleaned.get("task_id", ""),
            }
        )
    return result


def detect_unlisted_candidates(
    texts: Iterable[str],
    matcher: Matcher,
    min_freq: int = 2,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """统计高频、未被词库覆盖的疑似新词（片假名 / 汉字名词）。"""
    counter: Counter[str] = Counter()
    samples: dict[str, str] = {}
    for text in texts or []:
        source = str(text or "")
        if not source:
            continue
        for token in matcher.tokens(source):
            surface = token["surface"]
            pos = token.get("pos") or ""
            if pos and not pos.startswith("名詞"):
                continue
            if pos.startswith("名詞") and ("数詞" in pos or "代名詞" in pos):
                continue
            if len(surface) < 2:
                continue
            if surface in COMMON_WORDS or surface in _UNLISTED_STOP:
                continue
            if token.get("covered"):
                continue
            if not (
                re.fullmatch(r"[\u30a0-\u30ffー・]+", surface)
                or re.fullmatch(r"[\u4e00-\u9fff々]+", surface)
                or re.fullmatch(r"[A-Z][A-Z0-9_\-]{2,}", surface)
            ):
                continue
            counter[surface] += 1
            contexts = extract_contexts_for_source(surface, source, max_items=1)
            samples.setdefault(surface, contexts[0] if contexts else source[:120])
    rows: list[dict[str, Any]] = []
    for surface, count in counter.most_common():
        if count < max(2, int(min_freq)):
            continue
        rows.append(
            {
                "src": surface,
                "count": count,
                "category_hint": "专名",
                "sample": samples.get(surface, ""),
            }
        )
        if len(rows) >= max(1, int(limit)):
            break
    return rows


def prepare_extraction_payload(
    source_path: str = "",
    max_chunk_chars: int = 3000,
    root: str | Path | None = None,
) -> dict[str, Any]:
    """零任务的一次性预览（MCP 零散工具与单测共用）。"""
    from .parser import extract_clean_chunks
    from .paths import get_project_root

    base = get_project_root(root)
    folder = input_extract_dir(base)
    files: list[Path] = []
    if source_path:
        files = [resolve_source_path(source_path, folder, base)]
    else:
        files = iter_source_files(folder)
    matcher = Matcher.load(base)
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
        "prompt": read_rule("term_extraction.txt", base),
        "reference_glossary": [
            item
            for item in (reference_for_text("\n".join(chunk["text"] for chunk in chunks), matcher))
        ],
        "max_chunk_chars": max_chunk_chars,
    }


# 兼容别名：旧调用方仍可用 preview 名称。
prepare_extraction_preview = prepare_extraction_payload