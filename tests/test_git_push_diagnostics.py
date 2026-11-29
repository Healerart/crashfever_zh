"""推送失败要分类并给出可执行的下一步，而不是丢一段 Git 英文原文。"""

from __future__ import annotations

import pytest

from cf_translate.git_sync import _PUSH_REASON_HINTS, _classify_push_failure


@pytest.mark.parametrize(
    "output,expected",
    [
        ("! [rejected] main -> main (fetch first)", "upstream_ahead"),
        ("Updates were rejected because the remote contains work", "upstream_ahead"),
        ("error: Non-fast-forward", "upstream_ahead"),
        ("CONFLICT (content): Merge conflict in data/x.json", "conflict"),
        ("fatal: Authentication failed for 'https://x'", "auth"),
        ("remote: Permission denied", "auth"),
        ("fatal: The current branch main has no upstream branch", "no_upstream"),
        ("fatal: Could not resolve host: github.com", "network"),
        ("fatal: Connection refused", "network"),
        ("some unexpected failure", "unknown"),
    ],
)
def test_classify_push_failure(output: str, expected: str) -> None:
    assert _classify_push_failure(output) == expected


def test_every_reason_has_a_hint() -> None:
    """每个分类都要有中文提示，不能漏。"""
    for reason in ("upstream_ahead", "conflict", "auth", "no_upstream", "network", "rejected", "unknown"):
        assert reason in _PUSH_REASON_HINTS
        assert _PUSH_REASON_HINTS[reason].strip()


def test_suggest_message_reflects_changed_scopes() -> None:
    """建议提交说明要按实际改动分类，而不是一句固定文案。"""
    from cf_translate.git_sync import suggest_message

    assert suggest_message(["data/release/terms.json"]) == "更新词库（1 个文件）"
    assert (
        suggest_message(
            ["data/release/terms.json", "src/cf_translate/store.py"]
        )
        == "更新词库、代码（2 个文件）"
    )
    # 词库永远排在最前，业务结果优先。
    assert suggest_message(
        ["src/cf_translate/store.py", "data/release/terms.json"]
    ).startswith("更新词库")


def test_suggest_message_dedupes_scopes() -> None:
    """同类文件只出现一次标签。"""
    from cf_translate.git_sync import suggest_message

    text = suggest_message(
        [
            "src/cf_translate/store.py",
            "src/cf_translate/matcher.py",
            "src/cf_translate/git_sync.py",
        ]
    )
    assert text == "更新代码（3 个文件）"


def test_suggest_message_falls_back_when_unknown() -> None:
    """没有可归类文件时退回带时间戳的兜底文案，不留空。"""
    from cf_translate.git_sync import suggest_message

    assert suggest_message([]).startswith("同步共享词库与代码")
    assert suggest_message(["input/whatever.md"]).startswith("同步共享词库与代码")


def test_status_exposes_suggested_message(tmp_path) -> None:
    """git_status 要把建议值带给前端，前端才能直接显示。"""
    import subprocess

    from cf_translate import git_sync

    root = tmp_path / "repo"
    root.mkdir()
    run = lambda *args: subprocess.run(args, cwd=root, capture_output=True, text=True)
    run("git", "init")
    run("git", "config", "user.email", "t@example.com")
    run("git", "config", "user.name", "t")
    (root / "README.md").write_text("hi\n", encoding="utf-8")
    run("git", "add", "README.md")
    run("git", "commit", "-m", "init")

    (root / "README.md").write_text("hi again\n", encoding="utf-8")
    data = git_sync.git_status(root)
    assert data["is_repo"] is True
    assert data["suggested_message"] == "更新文档（1 个文件）"
