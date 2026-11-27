"""项目路径解析。

所有模块都通过 ``get_project_root`` 获取根目录；测试用 ``CF_PROJECT_ROOT``
环境变量或显式 ``root`` 参数把数据隔离到临时目录。
"""

from __future__ import annotations

import os
from pathlib import Path


_DEFAULT_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_DIR = Path(__file__).resolve().parent


def get_project_root(root: str | Path | None = None) -> Path:
    if root is not None:
        return Path(root).expanduser().resolve()
    env_root = os.environ.get("CF_PROJECT_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    return _DEFAULT_ROOT


def release_dir(root: str | Path | None = None) -> Path:
    return get_project_root(root) / "data" / "release"


def staging_dir(root: str | Path | None = None) -> Path:
    return get_project_root(root) / "data" / "staging"


def tasks_dir(root: str | Path | None = None) -> Path:
    return get_project_root(root) / "data" / "tasks"


def runtime_dir(root: str | Path | None = None) -> Path:
    return get_project_root(root) / "data" / "runtime"


def translations_dir(root: str | Path | None = None) -> Path:
    return get_project_root(root) / "output" / "translations"


def input_extract_dir(root: str | Path | None = None) -> Path:
    return get_project_root(root) / "input" / "to_extract"


def input_translate_dir(root: str | Path | None = None) -> Path:
    return get_project_root(root) / "input" / "to_translate"


def rules_dir(root: str | Path | None = None) -> Path:
    return get_project_root(root) / "rules"


def revision_path(root: str | Path | None = None) -> Path:
    """极简 revision 文件（只存一个递增整数）。"""
    return runtime_dir(root) / "revision.txt"


def last_injections_path(root: str | Path | None = None) -> Path:
    """最近实机动态注入快照（供前端左栏展示）。"""
    return runtime_dir(root) / "last_injections.json"


def web_dir() -> Path:
    return PACKAGE_DIR / "web"


def web_index_path() -> Path:
    return web_dir() / "app.html"


def ensure_project_layout(root: str | Path | None = None) -> Path:
    base = get_project_root(root)
    for path in (
        release_dir(base),
        staging_dir(base),
        tasks_dir(base),
        runtime_dir(base),
        translations_dir(base),
        input_extract_dir(base),
        input_translate_dir(base),
        rules_dir(base),
    ):
        path.mkdir(parents=True, exist_ok=True)
    return base