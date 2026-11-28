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
