"""管理台只读状态投影：数据修订哈希。

``compute_data_revision`` 只对真正参与业务的数据文件做内容哈希，用来给前端
一个「有没有变」的廉价信号。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from .paths import get_project_root


_DATA_PATTERNS = (
    "data/release/*.json",
    "data/staging/*.json",
    "data/staging/batches/*.json",
    # 工作区稿件按源目录分层，必须递归统计，否则改稿不会触发修订号变化
    "data/runtime/translations/**/*.json",
    "output/translations/**/*.json",
    "rules/*.txt",
    "rules/*.md",
)

# 内容哈希缓存：相对路径 → ((mtime_ns, size), 摘要)。
# 前端每 2.5 秒轮询一次修订号，没有这层缓存就要反复读完全部草稿批次。
_HASH_CACHE: dict[str, tuple[tuple[int, int], str]] = {}


def _file_fingerprint(path: Path, root: Path) -> str:
    try:
        stat = path.stat()
    except OSError:
        return f"{path.relative_to(root).as_posix()}:0:missing"
    rel = path.relative_to(root).as_posix()
    stamp = (stat.st_mtime_ns, stat.st_size)
    hit = _HASH_CACHE.get(rel)
    if hit is not None and hit[0] == stamp:
        return f"{rel}:{stat.st_size}:{hit[1]}"
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        digest = "missing"
    _HASH_CACHE[rel] = (stamp, digest)
    return f"{rel}:{stat.st_size}:{digest}"


def compute_data_revision(root: str | Path | None = None) -> str:
    """数据修订哈希：任何数据文件内容变化都会得到新值。"""

    base = get_project_root(root)
    entries: list[str] = []
    for pattern in _DATA_PATTERNS:
        for path in sorted(base.glob(pattern)):
            if path.is_file():
                entries.append(_file_fingerprint(path, base))
    payload = "\n".join(entries).encode("utf-8")
    return f"rev-{hashlib.sha256(payload).hexdigest()[:16]}"
