"""文风总纲读取与 story / skill / ui 场景判定。"""

from __future__ import annotations

import re
from pathlib import Path

from .paths import rules_dir


_SECTION_RE = re.compile(r"^##\s+(.+?)\s*$", re.M)
_SKILL_WORDS = (
    "スキル",
    "必殺",
    "ダメージ",
    "パネル",
    "ターン",
    "発動",
    "リーダー",
    "アビリティ",
    "チェイン",
    "ブレイク",
    "効果",
    "攻撃力",
    "HP",
)
_UI_WORDS = (
    "ガチャ",
    "イベント",
    "ショップ",
    "ログイン",
    "期間限定",
    "ミッション",
    "報酬",
    "メニュー",
    "お知らせ",
    "画面",
    "受取",
)
_DIALOGUE_RE = re.compile(r"[「『].+?[」』]", re.S)


def load_style_guide(root: str | Path | None = None) -> str:
    path = rules_dir(root) / "style_guide.md"
    if not path.is_file():
        raise FileNotFoundError(f"缺少风格规范：{path}")
    return path.read_text(encoding="utf-8-sig")


def _sections(text: str) -> list[tuple[str, str]]:
    matches = list(_SECTION_RE.finditer(text))
    result: list[tuple[str, str]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        result.append((match.group(1).strip(), text[match.start() : end].strip()))
    return result


def get_style_guide(scene: str = "all", root: str | Path | None = None) -> str:
    if scene not in {"story", "skill", "ui", "all"}:
        raise ValueError("scene 必须为 story、skill、ui 或 all")
    text = load_style_guide(root)
    if scene == "all":
        return text
    blocks = _sections(text)
    if not blocks:
        return text
    common = [
        body
        for title, body in blocks
        if title.startswith(("世界观", "共通", "通用", "总则"))
    ]
    target = [
        body
        for title, body in blocks
        if title.lower().startswith(scene) or title.lower().startswith(scene + " ")
    ]
    if not target:
        raise ValueError(f"风格规范缺少 {scene} 章节")
    return "\n\n".join([*common, *target]).strip()


def scene_from_name(file_name: str) -> str:
    lowered = (file_name or "").lower()
    if "skill" in lowered or "技能" in lowered:
        return "skill"
    if "ui" in lowered or "界面" in lowered:
        return "ui"
    if "story" in lowered or "剧情" in lowered:
        return "story"
    return ""


def detect_scene(text: str, file_name: str = "") -> str:
    """按关键词计分判定场景；对白密度高时优先判为 story。"""
    by_name = scene_from_name(file_name)
    if by_name:
        return by_name
    haystack = text or ""
    skill_score = sum(haystack.count(word) for word in _SKILL_WORDS)
    ui_score = sum(haystack.count(word) for word in _UI_WORDS)
    dialogue_score = len(_DIALOGUE_RE.findall(haystack))
    if dialogue_score >= 2 and skill_score <= dialogue_score:
        return "story"
    if skill_score >= 2 and skill_score >= ui_score:
        return "skill"
    if ui_score >= 2 and ui_score > skill_score:
        return "ui"
    if skill_score == 1 and not dialogue_score:
        return "skill"
    if ui_score == 1 and not dialogue_score:
        return "ui"
    return "story"