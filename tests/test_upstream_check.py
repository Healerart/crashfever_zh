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
    (seed / "rules" / "term_extraction.md").write_text("v1", encoding="utf-8")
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


def _seed_source(root: Path, rel: str = "a.md", text: str = "ボムを破壊\n") -> None:
    """在 clone 里放一份可提炼的原文与所需提示词，供 init_*_task 使用。"""
    for sub in ("input/to_extract", "input/to_translate"):
        target = root / sub / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    # 翻译侧要读提示词，缺失会直接报错。
    rules = root / "rules"
    rules.mkdir(parents=True, exist_ok=True)
    for name in (
        "document_profile.md",
        "style_guide.md",
        "translation.md",
        "term_extraction.md",
    ):
        path = rules / name
        if not path.is_file():
            path.write_text(f"# {name}\n", encoding="utf-8")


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
    _push_change(seed, "rules/term_extraction.md", "v2")

    result = git_sync.check_upstream(clone, cache_seconds=0)
    assert result["has_update"] is True
    assert result["affects_glossary"] is False
    assert "rules/term_extraction.md" in result["critical_files"]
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


def _next_result(module, task_id: str, root) -> dict:
    """按 MCP 2.x 请求形态调用 next_extract_step，返回解析后的结果。"""
    import asyncio
    import json as _json

    from mcp import types as _types

    params = _types.CallToolRequestParams(
        name="next_extract_step",
        arguments={"task_id": task_id, "root": str(root)},
    )
    raw = asyncio.run(module._on_call_tool(None, params))
    return _json.loads(raw.content[0].text)


def test_mcp_extract_next_carries_upstream_reminder(tmp_path: Path) -> None:
    """提炼 MCP 的列表返回要带上上游提醒字段。"""
    seed, clone = _make_upstream(tmp_path)
    _push_change(seed, "data/release/characters.json", '[{"canonical":"B","target":"乙"}]')
    git_sync.clear_upstream_cache(clone)

    from cf_translate import mcp_extract

    _seed_source(clone)
    task_id = mcp_extract.init_extract_task(
        source_files=["a.md"], root=str(clone)
    )["task_id"]
    # 上游检查在 on_call_tool 层（写锁之外）执行，handler 本身不查。
    result = _next_result(mcp_extract, task_id, clone)
    assert result["upstream"]["behind"] == 1
    assert result["upstream"]["affects_glossary"] is True
    assert "上游词库有更新" in result["upstream_reminder"]


def test_mcp_translate_next_carries_upstream_reminder(tmp_path: Path) -> None:
    """翻译 MCP 的列表返回同样带上游提醒。"""
    seed, clone = _make_upstream(tmp_path)
    _push_change(seed, "data/release/characters.json", '[{"canonical":"C","target":"丙"}]')
    git_sync.clear_upstream_cache(clone)

    from cf_translate import mcp_translate

    _seed_source(clone)
    task_id = mcp_translate.init_translate_task(
        source_files=["a.md"], root=str(clone)
    )["task_id"]
    result = mcp_translate.next_translate_step(task_id, root=str(clone))
    assert result["upstream"]["behind"] == 1
    assert "上游词库有更新" in result["upstream_reminder"]


def test_mcp_payload_unchanged_when_no_update(tmp_path: Path) -> None:
    """无更新时不插入任何 upstream 字段，保持返回结构稳定。"""
    _seed, clone = _make_upstream(tmp_path)
    git_sync.clear_upstream_cache(clone)

    from cf_translate import mcp_extract

    _seed_source(clone)
    task_id = mcp_extract.init_extract_task(
        source_files=["a.md"], root=str(clone)
    )["task_id"]
    result = _next_result(mcp_extract, task_id, clone)
    assert "upstream" not in result
    assert "upstream_reminder" not in result



def test_fetch_timeout_is_short() -> None:
    """上游检查的 fetch 超时必须远小于常规提交超时。

    断网时 git 会一直等到系统 TCP 超时（实测 120 秒），而 MCP 每次调用都会
    检查一次，累加后表现为「工具卡住几分钟」。
    """
    assert git_sync._FETCH_TIMEOUT <= 10
    assert git_sync._FETCH_TIMEOUT < git_sync._COMMIT_TIMEOUT


def test_run_returns_result_on_timeout(tmp_path: Path, monkeypatch) -> None:
    """超时要返回失败结果而不是抛异常，上层才能继续。"""
    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="git", timeout=kwargs.get("timeout", 0))

    monkeypatch.setattr(subprocess, "run", fake_run)
    out = git_sync._run(tmp_path, ["status"], timeout=2)
    assert out.returncode == 124
    assert "超时" in out.stderr


def test_check_upstream_survives_unreachable_remote(tmp_path: Path) -> None:
    """远端不可达时检查要正常返回，不抛异常。"""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", ".")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "README.md").write_text("hi\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    _git(root, "remote", "add", "origin", "https://10.255.255.1/x.git")

    git_sync.clear_upstream_cache(root)
    result = git_sync.check_upstream(root, cache_seconds=0)
    assert result["ok"] is True
    assert result["has_update"] is False


def test_failed_fetch_is_remembered() -> None:
    """网络失败后短时间内不再重试，避免每次调用都白等超时。"""
    key = "/fake/repo"
    git_sync._fetch_failed_at[key] = 1000.0
    assert git_sync._network_recently_failed(key, 1001.0) is True
    assert git_sync._network_recently_failed(key, 1000.0 + 301) is False
    assert git_sync._network_recently_failed("/other", 1001.0) is False
    git_sync._fetch_failed_at.pop(key, None)


def test_git_run_detaches_stdin(tmp_path: Path, monkeypatch) -> None:
    """git 子进程必须断开 stdin。

    MCP 服务的 stdin 是 JSON-RPC 管道；git 继承后 ``communicate()`` 会一直等
    管道写入端关闭，表现为工具永久卡住（实测 py-spy 栈停在 subprocess.run）。
    """
    captured: dict[str, object] = {}
    original = subprocess.run

    def spy(*args, **kwargs):
        captured.update(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    git_sync._run(tmp_path, ["--version"])
    assert captured.get("stdin") is subprocess.DEVNULL


def test_write_lock_timeout_is_short() -> None:
    """写锁超时要短于网络命令超时：正常写操作几百毫秒就完成。"""
    from cf_translate import locks

    assert locks._DEFAULT_TIMEOUT_SECONDS <= 30
