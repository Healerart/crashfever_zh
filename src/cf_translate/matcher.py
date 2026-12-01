"""基于 SudachiPy 的 CrashFever 术语切词匹配引擎。

匹配规则：

* 归一化：翻译阶段 NFKC 折叠全半角（``ﾎﾟｲｽﾞﾝ`` = ``ポイズン``）；提炼阶段
  ``fold_width=False``，按原文半角/全角区分（词条按原文写法登记）；
  ``・`` / ``ー`` 两个阶段都是术语身份的一部分。
* 长词优先：全局最长命中优先，命中之间互不重叠。
* 短词独立出现：1~2 字词条必须独立出现，不能被更长的片假名词吞掉
  （``ユニット`` 不算 ``ユニ``）。
* SplitMode.C 形态学切词，并记录全部合法词边界；
* 片假名原子词边界放行：``ハートパネル`` / ``プロテクトブレイク`` 等即使
  被 Sudachi 切成多个 token，也能按完整词条命中；
* 自造片假名连写无缝拆分：``ボムドロップ`` / ``ダメパネブレイク``
  只有在整条连续片假名块能被词表完整覆盖时才允许内部命中；
* 严防腰斩误伤：``ハイドミラージュ`` 不误中 ``ラー``、``ユニット`` 不误中
  ``ユニ``；
* 默认只读取 ``data/release/`` 中 ``status=approved`` 的已确认词库；提炼阶段
  通过 ``statuses`` 把待确认（pending）条目也纳入参考词库。
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

from sudachipy import SplitMode, dictionary

from .paths import release_dir
from .schema import is_ambiguous


_ATOM_RE = re.compile(r"[\u30a0-\u30ff\u3099\u309a\uff01!]")
_CATEGORY_LABELS = {"character": "角色", "term": "术语"}


@lru_cache(maxsize=1)
def _get_tokenizer():
    return dictionary.Dictionary(dict="core").tokenizer()


def _is_combining_mark(char: str) -> bool:
    """是否为需要与前一字符合并的浊点 / 半浊点（含半角形式）。"""
    if char in {"ﾞ", "ﾟ", "\u3099", "\u309a"}:
        return True
    folded = unicodedata.normalize("NFKC", char)
    return bool(folded) and unicodedata.combining(folded[0]) != 0


def _nfkc_stream(text: str) -> tuple[str, list[tuple[int, int]]]:
    """把原文 NFKC 归一化，并记录每个归一化字符对应的原文区间。

    半角片假名两字符（``ﾎ`` + ``ﾟ``）会折成一个（``ポ``），字符数不再一一对应，
    所以必须带着区间映射走，命中后才能还原成原文里的真实切片。
    """
    chars: list[str] = []
    spans: list[tuple[int, int]] = []
    index = 0
    length = len(text)
    while index < length:
        end = index + 1
        # 吸收后续浊点 / 半浊点，保证 ﾎ+ﾟ 一起折成 ポ。
        while end < length and _is_combining_mark(text[end]):
            end += 1
        for char in unicodedata.normalize("NFKC", text[index:end]):
            chars.append(char)
            spans.append((index, end))
        index = end
    return "".join(chars), spans


def _normalize_variant(text: str) -> str:
    """只做 NFKC 全半角折叠，不删除任何原文符号。

    NFKC 会把半角片假名（``ﾎﾟｲｽﾞﾝ``）折成全角（``ポイズン``），
    否则词库里写全角、原文写半角时匹配不上。``・`` / ``ー`` / ``−``
    等符号保留原样：它们是原文的一部分，删掉会改变词条身份。
    """
    return unicodedata.normalize("NFKC", text or "")


def normalize_term_key(text: str) -> str:
    """公开的归一化键：只折叠全角/半角，保留原文术语的所有符号。"""
    return _normalize_variant(text)


@dataclass
class _Entry:
    src: str
    target: str
    kind: str
    category: str
    domain: str = ""
    canonical: str = ""
    character_target: str = ""
    related: list[str] = field(default_factory=list)
    ambiguous: bool = False
    ambiguous_reason: str = ""
    translation_note: str = ""
    priority: int = 0
    # 归一化键（NFKC + 去 ・ 等分隔符，保留 ー），用于索引与切分判断。
    norm_src: str = ""
    # 归一化后的键长，以及是否允许“省略 ・”的宽松匹配。
    # 短词条（如 リー/ムー/トール）归一化后只剩 1~2 个假名，
    # 绝不能把它们当成任意片假名词的一部分去命中，否则
    # リトルフレイム 会被拆成 リ(リー) + トル(トール) + フレイ + ム(ムー)。
    key_len: int = 0
    loose_ok: bool = True


@dataclass
class _Node:
    children: dict[str, "_Node"] = field(default_factory=dict)
    entries: list[_Entry] = field(default_factory=list)


class Matcher:
    """术语匹配器；可传入条目列表，也可从 release 目录加载。"""

    def __init__(
        self,
        characters: Iterable[dict[str, Any]] | None = None,
        terms: Iterable[dict[str, Any]] | None = None,
        statuses: Iterable[str] | None = None,
        fold_width: bool = True,
    ) -> None:
        # 参与匹配的条目状态：翻译阶段只认 approved（默认）；
        # 提炼阶段的参考词库要把待确认（pending）也算进来。
        self.statuses = {str(item) for item in statuses or ()} or {"approved"}
        # 是否折叠全角/半角：翻译阶段折叠（ﾎﾟｲｽﾞﾝ 与 ポイズン 同一个词），
        # 提炼阶段不折叠——词条按原文实际写法登记，宽度是原文的一部分。
        self.fold_width = bool(fold_width)
        self.characters = [item for item in characters or [] if isinstance(item, dict)]
        self.terms = [item for item in terms or [] if isinstance(item, dict)]
        self._root = _Node()
        self._max_key_len = 0
        self._keys: set[str] = set()
        self._entries: list[_Entry] = []
        self._build_index()

    @classmethod
    def load(
        cls,
        root: str | Path | None = None,
        statuses: Iterable[str] | None = None,
        fold_width: bool = True,
    ) -> "Matcher":
        base = release_dir(root)
        characters = _read_release_list(base / "characters.json", "characters")
        terms = _read_release_list(base / "terms.json", "terms")
        return cls(
            characters=characters,
            terms=terms,
            statuses=statuses,
            fold_width=fold_width,
        )

    def _key(self, text: str) -> str:
        """词条键与文本的归一化口径（fold_width=False 时原样保留宽度）。"""
        return _normalize_variant(text) if self.fold_width else (text or "")

    def _prepare(self, text: str) -> tuple[str, list[tuple[int, int]]]:
        """返回扫描用的文本和「归一化字符 → 原文区间」映射。"""
        if self.fold_width:
            return _nfkc_stream(text)
        return text, [(index, index + 1) for index in range(len(text))]

    def _status_ok(self, item: dict[str, Any]) -> bool:
        return str(item.get("status") or "approved") in self.statuses

    def known_sources(self) -> set[str]:
        """已进索引的词条原文集合（用于去重）。"""
        return {entry.src for entry in self._entries}

    # -- 索引 -------------------------------------------------------------
    def _add_entry(self, entry: _Entry) -> None:
        if not entry.src:
            return
        key = self._key(entry.src)
        if not key:
            return
        entry.norm_src = key
        entry.key_len = len(key)
        # 短词条只接受与原文完全一致的整词命中，避免腰斩误伤。
        entry.loose_ok = len(key) >= 3
        node = self._root
        for char in key:
            node = node.children.setdefault(char, _Node())
        node.entries.append(entry)
        if entry.loose_ok:
            self._keys.add(key)
        self._entries.append(entry)
        self._max_key_len = max(self._max_key_len, len(key))

    def _build_index(self) -> None:
        for character in self.characters:
            if not self._status_ok(character):
                continue
            canonical = str(character.get("canonical") or "").strip()
            target = str(character.get("target") or canonical).strip()
            if not canonical:
                continue
            ambiguous = is_ambiguous(character)
            reason = str(character.get("ambiguous_reason") or "").strip()
            # 关联角色随命中结果带出，命中报告按它统计「关联角色」。
            related = [
                str(value).strip()
                for value in character.get("related") or []
                if str(value).strip()
            ]
            self._add_entry(
                _Entry(
                    src=canonical,
                    target=target,
                    kind="character",
                    category="角色",
                    domain="专名",
                    canonical=canonical,
                    character_target=target,
                    related=related,
                    ambiguous=ambiguous,
                    ambiguous_reason=reason if ambiguous else "",
                    translation_note=str(character.get("translation_note") or "").strip(),
                    priority=0,
                )
            )
        for term in self.terms:
            if not self._status_ok(term):
                continue
            src = str(term.get("src") or "").strip()
            if not src:
                continue
            # 发布词库用 domain，草稿 / 待确认用 category；两种键都接受。
            label = str(term.get("category") or term.get("domain") or "机制").strip()
            if label not in {"角色", "机制", "专名"}:
                label = "机制"
            domain = "专名" if label == "角色" else label
            ambiguous = is_ambiguous(term)
            reason = str(term.get("ambiguous_reason") or "").strip()
            related = [
                str(value).strip()
                for value in term.get("related") or []
                if str(value).strip()
            ]
            self._add_entry(
                _Entry(
                    src=src,
                    target=str(term.get("target") or "").strip(),
                    kind="character" if label == "角色" else "term",
                    category=label,
                    domain=domain,
                    canonical=src,
                    character_target=str(term.get("target") or "").strip()
                    if label == "角色"
                    else "",
                    related=related,
                    ambiguous=ambiguous,
                    ambiguous_reason=reason if ambiguous else "",
                    translation_note=str(term.get("translation_note") or "").strip(),
                    priority=2,
                )
            )

    # -- 切词 -------------------------------------------------------------
    def _tokenize(self, text: str):
        return list(_get_tokenizer().tokenize(text, SplitMode.C))

    @staticmethod
    def _boundaries(morphs: list[Any], length: int) -> set[int]:
        boundaries = {0, length}
        for morph in morphs:
            boundaries.add(morph.begin())
            boundaries.add(morph.end())
        return boundaries

    def _segmentable(self, token_surface: str) -> bool:
        """动态规划判断 token 能否被已知词完整覆盖。"""
        text = self._key(token_surface)
        if not text:
            return False
        if text in self._keys:
            return True
        length = len(text)
        reachable = [False] * (length + 1)
        reachable[0] = True
        for end in range(1, length + 1):
            for start in range(end):
                if reachable[start] and text[start:end] in self._keys:
                    reachable[end] = True
                    break
        return reachable[length]

    def _atom_run(self, text: str, start: int, end: int) -> tuple[int, int] | None:
        """命中所在的最大连续「词内字符」段（片假名块 + 词内感叹号）。"""
        if not (_ATOM_RE.match(text[start]) and _ATOM_RE.match(text[end - 1])):
            return None
        left = start
        while left > 0 and _ATOM_RE.match(text[left - 1]):
            left -= 1
        right = end
        while right < len(text) and _ATOM_RE.match(text[right]):
            right += 1
        return left, right

    def _allowed(
        self, text: str, start: int, end: int, boundaries: set[int]
    ) -> tuple[bool, str]:
        if start in boundaries and end in boundaries:
            return True, "boundary"
        # 未对齐 Sudachi 边界时，只允许发生在整条连续片假名块内的命中，
        # 且整块必须能被词表完整覆盖（防腰斩：フレイ 不得命中 リトルフレイム）。
        run = self._atom_run(text, start, end)
        if run is not None and self._segmentable(text[run[0]:run[1]]):
            return True, "katakana_seamless"
        return False, ""

    def _scan(self, text: str) -> list[dict[str, Any]]:
        if not text:
            return []
        # 统一在 NFKC 归一化后的文本上切词与扫描，半角片假名因此能与全角词条对齐；
        # spans 负责把归一化坐标映射回原文，返回的 surface 仍是原文切片。
        norm, spans = self._prepare(text)
        if not norm:
            return []
        morphs = self._tokenize(norm)
        boundaries = self._boundaries(morphs, len(norm))

        def to_source(norm_start: int, norm_end: int) -> tuple[int, int]:
            """归一化区间 → 原文区间（取首字符起点到末字符终点）。"""
            first = spans[norm_start][0]
            last = spans[norm_end - 1][1]
            return first, last

        raw_matches: list[dict[str, Any]] = []
        for start in range(len(norm)):
            node = self._root
            pos = start
            consumed = 0
            while pos < len(norm) and consumed < self._max_key_len:
                char = norm[pos]
                node = node.children.get(char)
                if node is None:
                    break
                consumed += 1
                pos += 1
                if not node.entries:
                    continue
                for entry in node.entries:
                    norm_end = pos
                    src_start, src_end = to_source(start, norm_end)
                    surface = text[src_start:src_end]
                    # 短词条（1~2 字）必须落在词边界上，避免被更长的词吞掉。
                    if not entry.loose_ok and (
                        start not in boundaries or norm_end not in boundaries
                    ):
                        continue
                    allowed, method = self._allowed(norm, start, norm_end, boundaries)
                    if not allowed:
                        continue
                    raw_matches.append(
                        {
                            "src": entry.src,
                            "surface": surface,
                            "target": entry.target,
                            "kind": entry.kind,
                            "category": entry.category,
                            "domain": entry.domain,
                            "canonical": entry.canonical,
                            "character_target": entry.character_target,
                            "related": list(entry.related),
                            "ambiguous": entry.ambiguous,
                            "ambiguous_reason": entry.ambiguous_reason,
                            "translation_note": entry.translation_note,
                            "start": src_start,
                            "end": src_end,
                            "method": method,
                            "method_label": (
                                "词边界"
                                if method == "boundary"
                                else "片假名无缝拆分"
                            ),
                            "_priority": entry.priority,
                            "_pattern_len": len(entry.src),
                        }
                    )

        # 同一个 span 只保留最合适的一个条目：
        # 原文写法一致者优先，其次本名优先于别名/术语。
        grouped: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
        for match in raw_matches:
            grouped[(match["start"], match["end"])].append(match)
        chosen_per_span: list[dict[str, Any]] = []
        for items in grouped.values():
            items.sort(
                key=lambda item: (
                    # 同一归一化键下可能并存半角/全角两条（提炼按原文登记），
                    # 优先返回与原文写法一致的那条，另一条只作兜底。
                    item["surface"] != item["src"],
                    item["_priority"],
                    -item["_pattern_len"],
                    item["src"],
                )
            )
            chosen_per_span.append(items[0])

        # 全局最长优先 + 不重叠选择；同长度时位置靠前者优先。
        chosen_per_span.sort(
            key=lambda item: (
                -(item["end"] - item["start"]),
                item["start"],
                item["_priority"],
            )
        )
        selected: list[dict[str, Any]] = []
        occupied: list[tuple[int, int]] = []
        for match in chosen_per_span:
            if any(
                not (match["end"] <= left or match["start"] >= right)
                for left, right in occupied
            ):
                continue
            selected.append(match)
            occupied.append((match["start"], match["end"]))
        selected.sort(key=lambda item: item["start"])
        for item in selected:
            for key in ("_priority", "_exact", "_exact_full", "_pattern_len"):
                item.pop(key, None)
            item["key"] = term_key(item)
        return selected

    # -- 对外 -------------------------------------------------------------
    def match(self, text: str) -> list[dict[str, Any]]:
        return self._scan(text or "")

    def tokens(self, text: str) -> list[dict[str, Any]]:
        """返回 Sudachi 词块及其是否已被命中词条覆盖（供新词预警）。"""
        source = text or ""
        if not source:
            return []
        spans = [(item["start"], item["end"]) for item in self._scan(source)]
        rows: list[dict[str, Any]] = []
        for morph in self._tokenize(source):
            begin, end = morph.begin(), morph.end()
            covered = any(left <= begin and end <= right for left, right in spans)
            rows.append(
                {
                    "surface": morph.surface(),
                    "pos": "-".join(morph.part_of_speech()),
                    "begin": begin,
                    "end": end,
                    "covered": covered,
                }
            )
        return rows

    def valid_boundaries(self, text: str) -> set[int]:
        return self._boundaries(self._tokenize(text), len(text))

    def format_constraints(self, matched: list[dict[str, Any]] | None) -> str:
        return format_constraints(matched or [])


def _read_release_list(path: Path, key: str) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"词库文件损坏：{path}：{exc}") from exc
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def term_key(item: dict[str, Any]) -> str:
    """命中词条的唯一键：``kind + ':' + src``。

    后端所有聚合（提示词、报告、快照、QA）与前端展示都用这个键去重，
    不再各自决定按 ``src`` 还是 ``(kind, src)`` 合并。
    """
    kind = str(item.get("kind") or "term")
    src = str(item.get("src") or item.get("canonical") or "").strip()
    return f"{kind}:{src}" if src else ""


def format_constraints(matched: list[dict[str, Any]] | None) -> str:
    """把匹配结果格式化为可直接塞入提示词的术语约束。"""
    items = matched or []
    if not items:
        return "【CrashFever 术语约束】\n（本段未命中已发布术语）"

    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        key = str(item.get("key") or term_key(item))
        if not key or key in seen:
            continue
        seen.add(key)
        deduped.append(item)

    lines = ["【CrashFever 术语约束】"]
    for index, item in enumerate(deduped, start=1):
        src = str(item.get("src", ""))
        target = str(item.get("target", ""))
        kind = str(item.get("kind", ""))
        category = str(item.get("category") or item.get("domain") or "术语")
        type_label = "角色本名" if kind == "character" else (category or "术语")
        exact = "多义" if item.get("ambiguous") else "精确"
        line = f"{index}. {src} → {target}｜{type_label}｜{exact}"
        if item.get("ambiguous"):
            reason = str(item.get("ambiguous_reason") or "").strip()
            line += "\n   多义词，必须结合语境消歧"
            if reason:
                line += f"：{reason}"
        translation_note = str(item.get("translation_note") or "").strip()
        if translation_note:
            line += f"；翻译备注：{translation_note}"
        lines.append(line)
    lines.append("以上译名必须优先使用；多义词按消歧说明处理，禁止逐字直译专名。")
    return "\n".join(lines)