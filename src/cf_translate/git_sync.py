"""安全 Git 同步：只同步白名单内的共享数据与代码。

设计要点
========

* 只用标准库 ``subprocess.run``，环境变量强制 ``GIT_TERMINAL_PROMPT=0``，
  避免任何交互式密码输入把后台进程挂死；
* 共享白名单 ``SYNC_ALLOWLIST`` 之外的改动（``input/``、``output/``、
  ``data/tasks/``、``data/runtime/`` 等）永不暂存、永不推送；
* ``git_pull`` 成功即 ``bump_revision``，冲突返回 ``conflict=True`` 与冲突文件列表；
* 所有函数都返回结构化 dict，不抛异常给 UI 层。
"""

from __future__ import annotations

import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .paths import get_project_root
from .revision import bump_revision, current_revision

SYNC_ALLOWLIST = (
    "data/release/",
    "data/staging/batches/",
    "rules/",
    "docs/",
    "README.md",
    "src/",
    "tests/",
    "pyproject.toml",
    "uv.lock",
    "启动管理台.bat",
    ".gitignore",
)

_FORBIDDEN_PREFIXES = (
    "input/",
    "output/",
    "data/tasks/",
    "data/runtime/",
)

_COMMIT_TIMEOUT = 120


def _env() -> dict[str, str]:
    import os

    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_ASKPASS", "echo")
    env["LC_ALL"] = env.get("LC_ALL") or "C.UTF-8"
    return env


def _run(root: Path, args: Iterable[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(root),
        env=_env(),
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=_COMMIT_TIMEOUT,
        check=False,
    )


def normalize_rel(path: Any) -> str:
    text = str(path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def is_allowed(path: Any) -> bool:
    """路径是否在共享白名单内（且不在显式禁止清单里）。"""
    rel = normalize_rel(path)
    if not rel:
        return False
    if any(rel == item or rel.startswith(item) for item in _FORBIDDEN_PREFIXES):
        return False
    for item in SYNC_ALLOWLIST:
        if item.endswith("/"):
            if rel.startswith(item):
                return True
        elif rel == item:
            return True
    return False


def _is_repo(root: Path) -> bool:
    if not (root / ".git").exists():
        return False
    result = _run(root, ["rev-parse", "--is-inside-work-tree"])
    return result.returncode == 0 and result.stdout.strip() == "true"


def _changed_paths(root: Path) -> list[dict[str, str]]:
    result = _run(root, ["status", "--porcelain=v1", "-z"])
    if result.returncode != 0:
        return []
    rows: list[dict[str, str]] = []
    raw = result.stdout.split("\x00")
    index = 0
    while index < len(raw):
        entry = raw[index]
        index += 1
        if len(entry) < 4:
            continue
        code = entry[:2].strip() or entry[:2]
        path = normalize_rel(entry[3:])
        if code.startswith("R") and index < len(raw):
            # 重命名：porcelain -z 会紧跟一个旧路径
            index += 1
        rows.append({"path": path, "status": code})
    return rows


def _ahead_behind(root: Path) -> tuple[int, int, str]:
    upstream = _run(root, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"])
    if upstream.returncode != 0:
        return 0, 0, ""
    name = upstream.stdout.strip()
    counts = _run(root, ["rev-list", "--left-right", "--count", "HEAD...@{upstream}"])
    if counts.returncode != 0:
        return 0, 0, name
    parts = counts.stdout.split()
    if len(parts) != 2:
        return 0, 0, name
    try:
        ahead, behind = int(parts[0]), int(parts[1])
    except ValueError:
        ahead, behind = 0, 0
    return ahead, behind, name


def git_status(root: str | Path | None = None) -> dict[str, Any]:
    base = get_project_root(root)
    if not _is_repo(base):
        return {
            "ok": True,
            "is_repo": False,
            "changed": [],
            "allowed": [],
            "blocked": [],
            "dirty": False,
            "message": "当前目录不是 Git 仓库",
            "revision": current_revision(base),
        }
    branch = _run(base, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    remote_url = _run(base, ["remote", "get-url", "origin"]).stdout.strip()
    changed = _changed_paths(base)
    allowed = [row for row in changed if is_allowed(row["path"])]
    blocked = [row for row in changed if not is_allowed(row["path"])]
    ahead, behind, upstream = _ahead_behind(base)
    conflicts = [
        normalize_rel(item)
        for item in _run(base, ["diff", "--name-only", "--diff-filter=U"]).stdout.split()
        if item.strip()
    ]
    in_conflict = bool(conflicts) or (base / ".git" / "MERGE_HEAD").exists() or (
        base / ".git" / "rebase-merge"
    ).exists() or (base / ".git" / "rebase-apply").exists()
    return {
        "ok": True,
        "is_repo": True,
        "branch": branch,
        "remote_url": remote_url,
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
        "conflict": in_conflict,
        "conflicts": conflicts,
        "changed": changed,
        "allowed": allowed,
        "blocked": blocked,
        "dirty": bool(changed),
        "allowlist": list(SYNC_ALLOWLIST),
        "revision": current_revision(base),
    }


def git_pull(root: str | Path | None = None) -> dict[str, Any]:
    base = get_project_root(root)
    if not _is_repo(base):
        return {"ok": False, "is_repo": False, "message": "当前目录不是 Git 仓库"}
    result = _run(base, ["pull", "--no-rebase", "--no-edit"])
    output = (result.stdout + result.stderr).strip()
    if result.returncode != 0:
        conflicts = _run(
            base, ["diff", "--name-only", "--diff-filter=U"]
        ).stdout.split()
        conflict = bool(conflicts) or "CONFLICT" in output or "conflict" in output
        return {
            "ok": False,
            "is_repo": True,
            "conflict": conflict,
            "conflicts": [normalize_rel(item) for item in conflicts],
            "output": output,
            "message": "拉取失败，存在冲突需要处理" if conflict else "拉取失败",
            "revision": current_revision(base),
        }
    revision = bump_revision(base)
    clear_upstream_cache(base)
    return {
        "ok": True,
        "is_repo": True,
        "conflict": False,
        "conflicts": [],
        "output": output,
        "message": "已拉取远端更新",
        "revision": revision,
    }


def _default_message() -> str:
    return f"同步共享词库与代码 {datetime.now().strftime('%Y-%m-%d %H:%M')}"


# ---------------------------------------------------------------------------
# 上游变更检测（供 MCP 工具在调用前提醒）
# ---------------------------------------------------------------------------

# 词库/规则/提示词这些「会直接影响提炼与翻译结果」的路径，变更才值得提醒。
_UPSTREAM_CRITICAL_PREFIXES = (
    "data/release/",
    "rules/",
    "docs/",
    "src/cf_translate/",
)

_CHECK_CACHE_TTL_SECONDS = 120
_check_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def _critical_files_in(rev_range: str, root: Path) -> list[str]:
    """列出指定提交区间内改动过的关键文件（去重、限量）。"""
    result = _run(root, ["diff", "--name-only", rev_range])
    if result.returncode != 0:
        return []
    seen: list[str] = []
    for line in result.stdout.splitlines():
        path = normalize_rel(line)
        if not path or path in seen:
            continue
        if any(path.startswith(prefix) for prefix in _UPSTREAM_CRITICAL_PREFIXES):
            seen.append(path)
    return seen[:20]


def check_upstream(
    root: str | Path | None = None,
    fetch: bool = True,
    cache_seconds: int = _CHECK_CACHE_TTL_SECONDS,
) -> dict[str, Any]:
    """检测上游是否有更新（不修改工作区）。

    只做 ``git fetch``，不做 merge/rebase，因此可以安全地在每次 MCP 调用前执行。
    结果按 ``cache_seconds`` 缓存，避免高频调用反复打网络。

    返回字段：
      - ``has_update``：上游是否有本地尚未包含的提交
      - ``behind`` / ``ahead``：落后 / 领先提交数
      - ``critical_files``：改动了词库、规则或引擎代码的文件列表
      - ``affects_glossary``：是否改动了 ``data/release/``（词表本身变了）
      - ``reminder``：给模型/用户看的一句话提醒，无更新时为空串
    """
    import time

    base = get_project_root(root)
    cache_key = str(base)
    now = time.time()
    cached = _check_cache.get(cache_key)
    if cached and cache_seconds > 0 and now - cached[0] < cache_seconds:
        return cached[1]

    def _empty(message: str) -> dict[str, Any]:
        return {
            "ok": True,
            "is_repo": False,
            "has_update": False,
            "behind": 0,
            "ahead": 0,
            "critical_files": [],
            "affects_glossary": False,
            "reminder": "",
            "message": message,
        }

    if not _is_repo(base):
        result = _empty("当前目录不是 Git 仓库，跳过上游检查")
        _check_cache[cache_key] = (now, result)
        return result

    fetch_note = ""
    if fetch:
        fetched = _run(base, ["fetch", "--quiet", "--prune"])
        if fetched.returncode != 0:
            # 网络不可用不阻塞主流程，退化为「只比较已有远端引用」。
            fetch_note = "（离线，仅比较本地已知的远端状态）"

    ahead, behind, upstream = _ahead_behind(base)
    if not upstream:
        result = _empty("当前分支没有配置上游，跳过上游检查")
        _check_cache[cache_key] = (now, result)
        return result

    critical: list[str] = []
    if behind > 0:
        critical = _critical_files_in(f"HEAD..{upstream}", base)

    affects_glossary = any(path.startswith("data/release/") for path in critical)
    if behind <= 0:
        reminder = ""
    elif affects_glossary:
        reminder = (
            f"⚠️ 上游词库有更新（落后 {behind} 个提交）："
            f"{'、'.join(critical[:3])} 等 {len(critical)} 个文件已变更。"
            "建议先在管理台「同步与状态」页拉取，再继续提炼或翻译，"
            "否则会基于过期词库产出结果。"
        )
    elif critical:
        reminder = (
            f"⚠️ 上游有更新（落后 {behind} 个提交），涉及 "
            f"{'、'.join(critical[:3])} 等 {len(critical)} 个关键文件，建议先拉取。"
        )
    else:
        reminder = f"ℹ️ 上游有 {behind} 个新提交（不涉及词库/规则/引擎），可按需拉取。"

    result = {
        "ok": True,
        "is_repo": True,
        "upstream": upstream,
        "has_update": behind > 0,
        "behind": behind,
        "ahead": ahead,
        "critical_files": critical,
        "affects_glossary": affects_glossary,
        "reminder": reminder + fetch_note if reminder else "",
        "message": "上游有更新" if behind > 0 else "已是最新",
    }
    _check_cache[cache_key] = (now, result)
    return result


def clear_upstream_cache(root: str | Path | None = None) -> None:
    """清空检测缓存（拉取/推送后调用，避免读到旧结论）。"""
    base = str(get_project_root(root))
    _check_cache.pop(base, None)

def git_push(
    root: str | Path | None = None,
    message: str = "",
    paths: Iterable[str] | None = None,
) -> dict[str, Any]:
    base = get_project_root(root)
    if not _is_repo(base):
        return {"ok": False, "is_repo": False, "message": "当前目录不是 Git 仓库"}
    requested: list[str] | None = None
    if paths:
        requested = [normalize_rel(item) for item in paths if normalize_rel(item)]
    changed = _changed_paths(base)
    staged_candidates = [
        row["path"]
        for row in changed
        if is_allowed(row["path"])
        and (requested is None or row["path"] in requested)
    ]
    ahead, _behind, _upstream = _ahead_behind(base)
    if not staged_candidates:
        if ahead > 0 and requested is None:
            push = _run(base, ["push"])
            pushed = push.returncode == 0
            return {
                "ok": pushed,
                "is_repo": True,
                "committed": False,
                "pushed": pushed,
                "staged": [],
                "blocked": [row["path"] for row in changed if not is_allowed(row["path"])],
                "message": (push.stdout + push.stderr).strip()
                or ("已推送未同步提交" if pushed else "推送失败"),
                "output": (push.stdout + push.stderr).strip(),
                "revision": current_revision(base),
            }
        return {
            "ok": True,
            "is_repo": True,
            "committed": False,
            "pushed": False,
            "staged": [],
            "blocked": [row["path"] for row in changed if not is_allowed(row["path"])],
            "message": "白名单内没有需要同步的变更",
            "revision": current_revision(base),
        }
    add = _run(base, ["add", "--", *staged_candidates])
    if add.returncode != 0:
        return {
            "ok": False,
            "is_repo": True,
            "message": "暂存失败",
            "output": (add.stdout + add.stderr).strip(),
            "revision": current_revision(base),
        }
    commit_message = (message or "").strip() or _default_message()
    commit = _run(base, ["commit", "-m", commit_message])
    committed = commit.returncode == 0
    commit_output = (commit.stdout + commit.stderr).strip()
    if not committed and "nothing to commit" not in commit_output.lower():
        return {
            "ok": False,
            "is_repo": True,
            "committed": False,
            "pushed": False,
            "staged": staged_candidates,
            "message": "提交失败",
            "output": commit_output,
            "revision": current_revision(base),
        }
    push = _run(base, ["push"])
    pushed = push.returncode == 0
    return {
        "ok": pushed,
        "is_repo": True,
        "committed": committed,
        "pushed": pushed,
        "staged": staged_candidates,
        "message": (push.stdout + push.stderr).strip()
        or ("已推送" if pushed else "推送失败"),
        "commit_message": commit_message,
        "output": (push.stdout + push.stderr).strip(),
        "revision": current_revision(base),
    }


def git_abort(root: str | Path | None = None) -> dict[str, Any]:
    base = get_project_root(root)
    if not _is_repo(base):
        return {"ok": False, "is_repo": False, "message": "当前目录不是 Git 仓库"}
    outputs: list[str] = []
    aborted = False
    for args in (["merge", "--abort"], ["rebase", "--abort"], ["cherry-pick", "--abort"]):
        result = _run(base, args)
        outputs.append((result.stdout + result.stderr).strip())
        if result.returncode == 0:
            aborted = True
            break
    return {
        "ok": aborted,
        "is_repo": True,
        "aborted": aborted,
        "message": "已放弃当前合并/变基" if aborted else "没有可放弃的合并或变基",
        "output": "\n".join(item for item in outputs if item),
        "revision": current_revision(base),
    }
