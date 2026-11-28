from __future__ import annotations

import multiprocessing
import time
from pathlib import Path

import pytest

from cf_translate.locks import mcp_write_lock


def _hold_lock(root: str, ready, release) -> None:
    with mcp_write_lock(root):
        ready.set()
        release.wait(10)


def test_mcp_write_lock_blocks_other_process(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    release = ctx.Event()
    process = ctx.Process(target=_hold_lock, args=(str(tmp_path), ready, release))
    process.start()
    try:
        assert ready.wait(10), "子进程未能获取写锁"
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            with mcp_write_lock(tmp_path, timeout=0.2):
                pass
        assert time.monotonic() - started >= 0.15
    finally:
        release.set()
        process.join(10)
        if process.is_alive():
            process.terminate()
            process.join(5)
    assert process.exitcode == 0


def test_mcp_write_lock_is_released_after_context(tmp_path: Path) -> None:
    with mcp_write_lock(tmp_path, timeout=1):
        pass
    with mcp_write_lock(tmp_path, timeout=1):
        pass
