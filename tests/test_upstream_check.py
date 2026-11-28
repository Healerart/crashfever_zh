from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from cf_translate import git_sync


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(root),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _make_upstream(tmp_path: Path) -> tuple[Path, Path]:
    """建一个带 origin 的裸仓库 + 本地克隆，返回 (origin, clone)。"""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-q", ".")

    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", ".")
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "t")
    (seed / "data" / "release").mkdir(parents=True)
    (seed / "rules").mkdir(parents=True)
    (seed / "data" / "release" / "characters.json").write_text("[]", encoding="utf-8")
    (seed / "rules" / "term_extraction.txt").write_text("v1", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", "init")
    branch = subprocess.run(
        ["git", "branch", "--show-current"],
        cwd=str(seed), capture_output=True, text=True, encoding="utf-8",
    ).stdout.strip()
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-q", "-u", "origin", branch)

    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", str(origin), str(clone)],
        check=True, capture_output=True, text=True, encoding="utf-8",
    )
    return seed, clone


def _push_change(seed: Path, rel: str, content: str) -> None:
    target = seed / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", f"update {rel}")
    _git(seed, "push", "-q", "origin", "HEAD")


def test_check_upstream_reports_glossary_change(tmp_path: Path) -> None:
    """上游改了 data/release/ 时，要标记为影响词库并给出提醒。"""
    seed, clone = _make_upstream(tmp_path)
    _push_change(seed, "data/release/characters.json", '[{"canonical":"A","target":"甲"}]')

    result = git_sync.check_upstream(clone, cache_seconds=0)
    assert result["ok"] is True
    assert result["has_update"] is True
    assert result["behind"] == 1
    assert result["affects_glossary"] is True
    assert "data/release/characters.json" in result["critical_files"]
    assert "上游词库有更新" in result["reminder"]
    assert "拉取" in result["reminder"]


def test_check_upstream_flags_rule_change_without_glossary(tmp_path: Path) -> None:
    """只改规则文件时，提醒里不应出现「词库有更新」。"""
    seed, clone = _make_upstream(tmp_path)
    _push_change(seed, "rules/term_extraction.txt", "v2")

    result = git_sync.check_upstream(clone, cache_seconds=0)
    assert result["has_update"] is True
    assert result["affects_glossary"] is False
    assert "rules/term_extraction.txt" in result["critical_files"]
    assert "上游词库有更新" not in result["reminder"]
    assert "上游有更新" in result["reminder"]


def test_check_upstream_ignores_unrelated_change(tmp_path: Path) -> None:
    """上游只改了无关文件（如 README）时，不产生提醒。"""
    seed, clone = _make_upstream(tmp_path)
    _push_change(seed, "README.md", "# hi")

    result = git_sync.check_upstream(clone, cache_seconds=0)
    assert result["has_update"] is True
    assert result["critical_files"] == []
    assert result["reminder"]


def test_check_upstream_no_update_when_in_sync(tmp_path: Path) -> None:
    _seed, clone = _make_upstream(tmp_path)
    result = git_sync.check_upstream(clone, cache_seconds=0)
    assert result["has_update"] is False
    assert result["behind"] == 0
    assert result["reminder"] == ""


def test_check_upstream_non_repo_is_safe(tmp_path: Path) -> None:
    """非 Git 目录不应抛异常，返回 is_repo=False。"""
    plain = tmp_path / "plain"
    plain.mkdir()
    result = git_sync.check_upstream(plain, cache_seconds=0)
    assert result["ok"] is True
    assert result["is_repo"] is False
    assert result["has_update"] is False


def test_check_upstream_cache_avoids_repeat_work(tmp_path: Path) -> None:
    """缓存生效期内直接复用上次结论。"""
    _seed, clone = _make_upstream(tmp_path)
    first = git_sync.check_upstream(clone, cache_seconds=60)
    git_sync.clear_upstream_cache(clone)
    second = git_sync.check_upstream(clone, cache_seconds=60)
    assert first["behind"] == second["behind"] == 0


def test_clear_upstream_cache_resets_state(tmp_path: Path) -> None:
    seed, clone = _make_upstream(tmp_path)
    git_sync.check_upstream(clone, cache_seconds=60)
    _push_change(seed, "data/release/characters.json", '[{"canonical":"D","target":"丁"}]')

    # 缓存未清时仍读到旧结论。
    cached = git_sync.check_upstream(clone, cache_seconds=60)
    assert cached["has_update"] is False

    git_sync.clear_upstream_cache(clone)
    fresh = git_sync.check_upstream(clone, cache_seconds=0)
    assert fresh["has_update"] is True


def test_mcp_extract_list_carries_upstream_reminder(tmp_path: Path) -> None:
    """提炼 MCP 的列表返回要带上上游提醒字段。"""
    seed, clone = _make_upstream(tmp_path)
    _push_change(seed, "data/release/characters.json", '[{"canonical":"B","target":"乙"}]')
    git_sync.clear_upstream_cache(clone)

    from cf_translate import mcp_extract

    result = mcp_extract.list_extract_tasks(root=str(clone))
    assert result["upstream"]["behind"] == 1
    assert result["upstream"]["affects_glossary"] is True
    assert "上游词库有更新" in result["upstream_reminder"]


def test_mcp_translate_list_carries_upstream_reminder(tmp_path: Path) -> None:
    """翻译 MCP 的列表返回同样带上游提醒。"""
    seed, clone = _make_upstream(tmp_path)
    _push_change(seed, "data/release/characters.json", '[{"canonical":"C","target":"丙"}]')
    git_sync.clear_upstream_cache(clone)

    from cf_translate import mcp_translate

    result = mcp_translate.list_translate_tasks(root=str(clone))
    assert result["upstream"]["behind"] == 1
    assert "上游词库有更新" in result["upstream_reminder"]


def test_mcp_payload_unchanged_when_no_update(tmp_path: Path) -> None:
    """无更新时不插入任何 upstream 字段，保持返回结构稳定。"""
    _seed, clone = _make_upstream(tmp_path)
    git_sync.clear_upstream_cache(clone)

    from cf_translate import mcp_extract

    result = mcp_extract.list_extract_tasks(root=str(clone))
    assert "upstream" not in result
    assert "upstream_reminder" not in result
