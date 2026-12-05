"""本地管理台 HTTP 服务：纯标准库，127.0.0.1，默认 8765（冲突自动递增）。

前端只消费 JSON API；所有写操作都经过 store / importer / tasks 的原子写入。
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from . import contexts, importer, git_sync, store, tasks
from .grouping import GROUP_MAX_CHARS, GROUP_TARGET_CHARS, GROUP_TARGET_UNITS
from .locks import mcp_write_lock
from .paths import (
    ensure_project_layout,
    get_project_root,
    web_index_path,
)
from .prompt_registry import (
    list_prompts,
    load_last_injections,
    save_prompt,
    validate_prompt,
)
from .revision import current_revision
from .state_view import compute_data_revision

DEFAULT_PORT = 8765
DEFAULT_HOST = "127.0.0.1"


def _content_disposition(filename: str) -> str:
    """中文文件名不能直接进响应头（HTTP 头按 latin-1 编码）。

    同时给出 ASCII 兜底名与 RFC 5987 的 ``filename*``，浏览器优先用后者。
    """
    import urllib.parse as _urlparse

    fallback = "".join(
        ch if 32 <= ord(ch) < 127 and ch not in '"\\' else "_" for ch in filename
    ) or "export"
    quoted = _urlparse.quote(filename, safe="")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quoted}"


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on", "是"}


# 语境匹配是长任务（全量扫描上万原稿，约 30 秒）。这里用一个模块级进度槽，
# 前端轮询 /api/review/match-contexts/progress 显示进度，避免按钮只转圈不说话。
_MATCH_PROGRESS: dict[str, Any] = {
    "running": False,
    "scanned": 0,
    "total": 0,
    "terms": 0,
    "started_at": "",
    "finished_at": "",
    "result": None,
}
_MATCH_LOCK = threading.Lock()

# 通用后台任务：git、词库导入、任务初始化都可能耗时数秒到数分钟。
# POST 只登记任务并立即返回 job_id，前端轮询 /api/jobs/<id> 取结果。
_JOBS: dict[str, dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()
_JOBS_KEEP = 50
_BACKGROUND_POST_PATHS = {
    "/api/review/match-contexts",
    "/api/git/pull",
    "/api/git/push",
    "/api/import/terms",
    "/api/tasks/extract/init",
    "/api/tasks/translate/init",
}


def _start_job(kind: str, root: Path, func: Any) -> dict[str, Any]:
    job_id = "job-" + os.urandom(6).hex()
    state: dict[str, Any] = {
        "ok": True,
        "id": job_id,
        "kind": kind,
        "running": True,
        "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "finished_at": "",
        "result": None,
        "error": "",
    }
    with _JOBS_LOCK:
        _JOBS[job_id] = state
        finished = [key for key, value in _JOBS.items() if not value.get("running")]
        for key in finished[: max(0, len(_JOBS) - _JOBS_KEEP)]:
            _JOBS.pop(key, None)

    def _run() -> None:
        try:
            with mcp_write_lock(root):
                payload = func()
        except Exception as error:  # noqa: BLE001
            payload = {"ok": False, "error": str(error)}
        with _JOBS_LOCK:
            state.update(
                {
                    "running": False,
                    "finished_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "result": payload,
                    "error": "" if payload.get("ok", True) else str(payload.get("error") or ""),
                }
            )

    threading.Thread(target=_run, name=f"cf-job-{kind}", daemon=True).start()
    return {"ok": True, "running": True, "job_id": job_id, "kind": kind}


def _run_match_job(root: Path, rows: list[dict[str, Any]], refresh: bool) -> None:
    """后台执行语境匹配：扫描读原稿，仅在写回阶段持跨进程写锁。"""
    def _report(scanned: int, total: int, terms_count: int) -> None:
        with _MATCH_LOCK:
            _MATCH_PROGRESS.update(
                {"scanned": scanned, "total": total, "terms": terms_count}
            )

    payload: dict[str, Any] = {"ok": False, "error": "语境匹配异常终止"}
    try:
        matched = contexts.match_contexts_for_terms(
            rows,
            root=root,
            refresh=refresh,
            progress=_report,
            vocabulary=store.glossary_names(root),
        )
        staging_updates: list[dict[str, Any]] = []
        release_updates: list[dict[str, Any]] = []
        # 草稿按 id 定位（id 是草稿唯一身份），历史行按 row_id 定位。
        by_id = {
            str(row.get("id") or ""): row
            for row in rows
            if row.get("id")
        }
        by_row_id = {
            str(row.get("row_id") or ""): row
            for row in rows
            if row.get("row_id")
        }
        for entry in matched.get("items") or []:
            row = by_id.get(str(entry.get("id") or "")) or by_row_id.get(
                str(entry.get("row_id") or "")
            ) or {}
            origin = str(row.get("origin") or "")
            if origin == "staging":
                staging_updates.append(
                    {
                        "id": str(row.get("id") or ""),
                        "contexts": entry["contexts"],
                        "context_sources": entry.get("context_sources") or {},
                    }
                )
            elif origin == "history":
                release_updates.append(
                    {
                        "src": entry["src"],
                        "category": entry.get("category") or "",
                        "contexts": entry["contexts"],
                        "context_sources": entry.get("context_sources") or {},
                    }
                )

        updated = 0
        applied: dict[str, Any] = {}
        # 回写失败的原因要带回前端：旧逻辑只报 matched_terms，写回 0 条也照样
        # 提示「已刷新」，页面停在旧语境，看起来像没刷新。
        errors: list[str] = []
        if staging_updates or release_updates:
            with mcp_write_lock(root):
                if staging_updates:
                    result = store.update_candidates(staging_updates, root=root)
                    # update_candidates 的计数键是 updated，不是 changed。
                    updated += int(result.get("updated") or 0)
                    errors.extend(str(item) for item in (result.get("errors") or []))
                if release_updates:
                    applied = store.apply_contexts(release_updates, root=root)
                    updated += int(applied.get("updated") or 0)

        payload = {
            "ok": True,
            "scanned_terms": len(rows),
            "matched_terms": matched.get("matched_terms", 0),
            "total_contexts": matched.get("total_contexts", 0),
            "scanned_files": matched.get("scanned_files", 0),
            "skipped_full": matched.get("skipped_full", 0),
            "pending": applied.get("pending", 0),
            "updated": updated,
            "errors": errors[:20],
            "refresh": refresh,
            "revision": current_revision(root),
        }
    except Exception as error:  # noqa: BLE001
        payload = {"ok": False, "error": str(error)}
    finally:
        with _MATCH_LOCK:
            _MATCH_PROGRESS.update(
                {
                    "running": False,
                    "finished_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "result": payload,
                }
            )


class ApiHandler(BaseHTTPRequestHandler):
    server_version = "CFTranslateUI/1.0"
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------ 基础工具
    @property
    def root(self) -> Path:
        return self.server.project_root  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        if getattr(self.server, "quiet", False):
            return
        super().log_message(format, *args)

    def _json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        # 任务列表这类大响应（上万条、9MB+）在本地也值得压缩：
        # 浏览器会自动解压，前端无需改动。
        accept = self.headers.get("Accept-Encoding", "") if self.headers else ""
        encoded = False
        if len(body) > 200_000 and "gzip" in accept.lower():
            body = gzip.compress(body, compresslevel=5)
            encoded = True
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if encoded:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # 浏览器切页 / 刷新会主动断开轮询请求，属正常现象，不该刷 500 日志。
            pass

    def _html(self, body: bytes, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "Content-Length 非法")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ApiError(400, f"请求体必须是合法 JSON：{error}")
        if not isinstance(payload, dict):
            raise ApiError(400, "请求体必须是 JSON 对象")
        return payload

    def _query(self) -> dict[str, str]:
        values = parse_qs(urlparse(self.path).query)
        return {key: items[-1] for key, items in values.items() if items}

    def _error_status(self, error: Exception) -> int:
        if isinstance(error, ApiError):
            return error.status
        # 工作区已清理但成品还在 → 409 Conflict，不是 404：
        # 资源并非不存在，只是形态变了（只剩成品），客户端应给出不同提示。
        if isinstance(error, store.WorkspaceClearedError):
            return 409
        if isinstance(error, FileNotFoundError):
            return 404
        if isinstance(error, KeyError):
            return 404
        if isinstance(error, PermissionError):
            return 403
        if isinstance(error, (ValueError, TypeError)):
            return 400
        return 500

    # ------------------------------------------------------------ 路由
    def do_GET(self) -> None:  # noqa: N802
        try:
            self._route_get(urlparse(self.path).path)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception as error:  # noqa: BLE001
            status = self._error_status(error)
            self._json({"ok": False, "error": str(error), "status": status}, status)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path in _BACKGROUND_POST_PATHS:
                # 这些接口只登记后台任务并立即返回；写操作在任务线程里取锁。
                self._route_post(path)
            else:
                with mcp_write_lock(self.root):
                    self._route_post(path)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception as error:  # noqa: BLE001
            status = self._error_status(error)
            self._json({"ok": False, "error": str(error), "status": status}, status)

    def _route_get(self, path: str) -> None:
        if path in {"/", "/index.html", "/app.html"}:
            index = web_index_path()
            if not index.is_file():
                raise ApiError(404, "缺少 web/app.html")
            self._html(index.read_bytes())
            return
        if path == "/api/health":
            self._json(
                {
                    "ok": True,
                    "service": "cf-translate-ui",
                    "host": self.server.server_address[0],
                    "port": self.server.server_address[1],
                    "root": str(self.root),
                    "revision": current_revision(self.root),
                    "data_revision": compute_data_revision(self.root),
                    "time": datetime.now().astimezone().isoformat(timespec="seconds"),
                }
            )
            return
        if path == "/api/review/match-contexts/progress":
            with _MATCH_LOCK:
                payload = dict(_MATCH_PROGRESS)
            self._json(payload)
            return
        if path.startswith("/api/jobs/"):
            job_id = unquote(path[len("/api/jobs/") :].strip("/"))
            with _JOBS_LOCK:
                state = dict(_JOBS.get(job_id) or {})
            if not state:
                raise ApiError(404, f"任务不存在或已过期：{job_id}")
            self._json(state)
            return
        if path == "/api/revision":
            self._json(
                {
                    "ok": True,
                    "revision": current_revision(self.root),
                    "data_revision": compute_data_revision(self.root),
                }
            )
            return
        if path == "/api/counts":
            self._json(store.data_counts(self.root))
            return
        if path == "/api/formats":
            # 导入格式的唯一事实来源：前端据此渲染提示，避免与后端校验脱节。
            self._json(
                {
                    "ok": True,
                    "inbox_suffixes": list(importer.UPLOAD_SUFFIXES),
                    "term_suffixes": list(importer.TERM_IMPORT_SUFFIXES),
                    "inbox_hint": " / ".join(
                        s.lstrip(".").upper() for s in importer.UPLOAD_SUFFIXES
                    ),
                    "term_hint": " / ".join(
                        s.lstrip(".").upper() for s in importer.TERM_IMPORT_SUFFIXES
                    ),
                }
            )
            return
        if path == "/api/inbox":
            self._json(importer.list_inbox_files(self.root))
            return
        if path == "/api/inbox/tree":
            query = self._query()
            self._json(
                importer.list_inbox_tree(
                    target=query.get("target", ""),
                    subdir=query.get("subdir", ""),
                    keyword=query.get("keyword", ""),
                    limit=int(query.get("limit", "80") or 80),
                    root=self.root,
                )
            )
            return
        if path == "/api/git/status":
            self._json(git_sync.git_status(self.root))
            return
        if path == "/api/review":
            query = self._query()
            self._json(
                store.list_review_items(
                    status=query.get("status", ""),
                    category=query.get("category", ""),
                    keyword=query.get("keyword", ""),
                    origin=query.get("origin", ""),
                    sort=query.get("sort", "length"),
                    desc=str(query.get("desc", "")).lower() in {"1", "true", "yes"},
                    page=int(query.get("page", "1") or 1),
                    page_size=int(query.get("page_size", "100") or 100),
                    diff=query.get("diff", "all") or "all",
                    no_context=str(query.get("no_context", "")).lower() in {"1", "true", "yes"},
                    has_related=str(query.get("has_related", "")).lower() in {"1", "true", "yes"},
                    has_referenced=str(query.get("has_referenced", "")).lower() in {"1", "true", "yes"},
                    has_missing=str(query.get("has_missing", "")).lower() in {"1", "true", "yes"},
                    ambiguous=str(query.get("ambiguous", "")).lower() in {"1", "true", "yes"},
                    conflict_only=str(query.get("conflict", "")).lower() in {"1", "true", "yes"},
                    has_note=str(query.get("has_note", "")).lower() in {"1", "true", "yes"},
                    content_only=str(query.get("content_only", "")).lower() in {"1", "true", "yes"},
                    search_fields=query.get("search_fields", ""),
                    root=self.root,
                )
            )
            return
        if path == "/api/staging":
            query = self._query()
            self._json(
                store.list_staging(
                    status=query.get("status", ""),
                    category=query.get("category", ""),
                    keyword=query.get("keyword", ""),
                    content_only=str(query.get("content_only", "")).lower() in {"1", "true", "yes"},
                    search_fields=query.get("search_fields", ""),
                    root=self.root,
                )
            )
            return
        if path == "/api/release/summary":
            self._json(store.release_summary(self.root))
            return
        if path == "/api/release/items":
            query = self._query()
            self._json(
                store.list_release_items(
                    category=query.get("category", ""),
                    keyword=query.get("keyword", ""),
                    page=int(query.get("page", "1") or 1),
                    page_size=int(query.get("page_size", "100") or 100),
                    sort=str(query.get("sort") or "literal"),
                    desc=str(query.get("desc", "")).lower() in {"1", "true", "yes"},
                    status=str(query.get("status") or ""),
                    has_related=str(query.get("has_related", "")).lower() in {"1", "true", "yes"},
                    has_referenced=str(query.get("has_referenced", "")).lower() in {"1", "true", "yes"},
                    has_missing=str(query.get("has_missing", "")).lower() in {"1", "true", "yes"},
                    ambiguous=str(query.get("ambiguous", "")).lower() in {"1", "true", "yes"},
                    has_note=str(query.get("has_note", "")).lower() in {"1", "true", "yes"},
                    content_only=str(query.get("content_only", "")).lower() in {"1", "true", "yes"},
                    search_fields=query.get("search_fields", ""),
                    root=self.root,
                )
            )
            return
        if path == "/api/release/lookup":
            srcs = [
                value.strip()
                for value in str(self._query().get("srcs", "")).split(",")
                if value.strip()
            ]
            self._json(store.lookup_release_targets(srcs, self.root))
            return
        if path == "/api/tasks":
            extract = tasks.list_extract_tasks(self.root)
            translate = tasks.list_translate_tasks(self.root)
            rows = [{**row, "kind": "extract"} for row in extract["tasks"]]
            rows += [{**row, "kind": "translate"} for row in translate["tasks"]]
            rows.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
            self._json(
                {
                    "ok": True,
                    "tasks": rows,
                    "count": len(rows),
                    "extract": extract,
                    "translate": translate,
                }
            )
            return
        if path.startswith("/api/tasks/") and path.endswith("/open-folder"):
            task_id = unquote(path[len("/api/tasks/") : -len("/open-folder")].strip("/"))
            if not task_id:
                raise ApiError(404, "缺少 task_id")
            self._json(tasks.open_report_folder(task_id, self.root))
            return
        if path.startswith("/api/tasks/") and path.endswith("/report"):
            task_id = unquote(path[len("/api/tasks/") : -len("/report")].strip("/"))
            if not task_id:
                raise ApiError(404, "缺少 task_id")
            query = self._query()
            fmt = str(query.get("format") or query.get("fmt") or "json").lower()
            result = tasks.get_task_report(task_id, fmt=fmt, root=self.root)
            if _as_bool(query.get("download")):
                content = str(result.get("content") or json.dumps(
                    result.get("report") or {}, ensure_ascii=False, indent=2
                )).encode("utf-8")
                mime = (
                    "text/markdown; charset=utf-8"
                    if fmt in {"md", "markdown"}
                    else "application/json; charset=utf-8"
                )
                suffix = "md" if fmt in {"md", "markdown"} else "json"
                filename = f"{task_id}.{suffix}"
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(content)))
                self.send_header(
                    "Content-Disposition", f'attachment; filename="{filename}"'
                )
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(content)
                return
            self._json(result)
            return
        if path.startswith("/api/tasks/"):
            task_id = unquote(path[len("/api/tasks/") :].strip("/"))
            if not task_id:
                raise ApiError(404, "缺少 task_id")
            self._json(tasks.get_task(task_id, self.root))
            return
        if path == "/api/translations":
            self._json(store.list_translations(self.root))
            return
        if path.startswith("/api/translations/") and path.endswith("/open-folder"):
            doc_name = unquote(
                path[len("/api/translations/") : -len("/open-folder")].strip("/")
            )
            if not doc_name:
                raise ApiError(404, "缺少 doc_name")
            self._json(tasks.open_export_folder(doc_name, self.root))
            return
        if path.startswith("/api/translations/") and path.endswith("/export"):
            doc_name = unquote(
                path[len("/api/translations/") : -len("/export")].strip("/")
            )
            if not doc_name:
                raise ApiError(404, "缺少 doc_name")
            query = self._query()
            fmt = str(query.get("format") or query.get("fmt") or "txt").lower()
            exported = store.export_translation(doc_name, fmt=fmt, root=self.root)
            content = str(exported.get("content") or "").encode("utf-8")
            mime = {
                "html": "text/html; charset=utf-8",
                "json": "application/json; charset=utf-8",
                "md": "text/markdown; charset=utf-8",
            }.get(fmt, "text/plain; charset=utf-8")
            filename = str(exported.get("filename") or f"{doc_name}.{fmt}")
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Content-Disposition", _content_disposition(filename))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)
            return
        if path.startswith("/api/translations/"):
            doc_name = unquote(path[len("/api/translations/") :].strip("/"))
            if not doc_name:
                raise ApiError(404, "缺少 doc_name")
            self._json(store.load_translation_view(doc_name, self.root))
            return
        if path == "/api/prompts":
            payload = list_prompts(self.root)
            payload["last_injections"] = load_last_injections(self.root)
            self._json(payload)
            return
        raise ApiError(404, f"未知接口：{path}")

    def _route_post(self, path: str) -> None:
        if path == "/api/review/match-contexts":
            # 语境匹配放到后台线程：扫描上万原稿要几十秒到几分钟，
            # 同步等待会让页面像卡死，也会长期占住跨进程写锁。
            # 这里只做参数校验与任务登记，进度和结果由 /progress 轮询。
            body = self._body()
            refresh = _as_bool(body.get("refresh"), False)
            # 单条刷新：卡片上的「刷新语境」只重建这一条的语境。
            # 定位口径分开：草稿的身份是 id（load_staging 按 id 去重），
            # 历史词库行才有 row_id（分类::原文）；两者都收，谁能命中用谁。
            target_id = str(body.get("id") or "").strip()
            target_row_id = str(body.get("row_id") or "").strip()
            rows = store.all_review_rows(self.root)
            if target_id or target_row_id:
                wanted = target_id or target_row_id
                rows = [
                    row
                    for row in rows
                    if (
                        target_id
                        and str(row.get("id") or "") == target_id
                    )
                    or (
                        target_row_id
                        and (
                            str(row.get("row_id") or "") == target_row_id
                            # 老前端只发 分类::原文，草稿行没有 row_id，按同式比对。
                            or f"{row.get('category') or ''}::"
                            f"{row.get('src') or row.get('canonical') or ''}"
                            == target_row_id
                        )
                    )
                ]
                refresh = True
                if not rows:
                    raise ApiError(404, f"找不到条目：{wanted}")
            elif not refresh:
                # 已满 10 条的条目直接排除，不再参与扫描与统计。
                rows = [
                    row
                    for row in rows
                    if len(row.get("contexts") or []) < contexts.MAX_CONTEXTS_PER_TERM
                ]
            with _MATCH_LOCK:
                if _MATCH_PROGRESS["running"]:
                    raise ApiError(409, "已有语境匹配在运行，请等它结束再试")
                _MATCH_PROGRESS.update(
                    {
                        "running": True,
                        "scanned": 0,
                        "total": 0,
                        "terms": len(rows),
                        "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                        "finished_at": "",
                        "result": None,
                        "error": "",
                    }
                )
            threading.Thread(
                target=_run_match_job,
                args=(self.root, rows, refresh),
                name="cf-match-contexts",
                daemon=True,
            ).start()
            self._json(
                {
                    "ok": True,
                    "running": True,
                    "scanned_terms": len(rows),
                    "refresh": refresh,
                }
            )
            return
        if path == "/api/tasks/extract/init":
            body = self._body()
            source_files = body.get("source_files")
            if source_files is None:
                source_files = body.get("source_file") or body.get("files")
            root = self.root
            args = {
                "source_files": source_files,
                "max_chunk_chars": int(body.get("max_chunk_chars") or 3000),
                "recursive": _as_bool(body.get("recursive"), True),
                "task_name": str(body.get("task_name") or ""),
                "output_report": _as_bool(body.get("output_report"), True),
            }
            self._json(
                _start_job(
                    "extract-init",
                    root,
                    lambda: tasks.init_extract_task(**args, root=root),
                )
            )
            return
        if path == "/api/tasks/translate/init":
            body = self._body()
            source_files = body.get("source_files")
            if source_files is None:
                source_files = body.get("source_file") or body.get("files")
            root = self.root
            args = {
                "source_files": source_files,
                "target_units": int(body.get("target_units") or GROUP_TARGET_UNITS),
                "target_chars": int(body.get("target_chars") or GROUP_TARGET_CHARS),
                "max_chars": int(body.get("max_chars") or GROUP_MAX_CHARS),
                "task_name": str(body.get("task_name") or ""),
                "output_report": _as_bool(body.get("output_report"), True),
            }
            self._json(
                _start_job(
                    "translate-init",
                    root,
                    lambda: tasks.init_translate_task(**args, root=root),
                )
            )
            return
        if path == "/api/git/pull":
            self._body()
            root = self.root
            self._json(_start_job("git-pull", root, lambda: git_sync.git_pull(root)))
            return
        if path == "/api/git/push":
            body = self._body()
            paths = body.get("paths")
            root = self.root
            message = str(body.get("message") or "")
            picked = paths if isinstance(paths, list) else None
            self._json(
                _start_job(
                    "git-push",
                    root,
                    lambda: git_sync.git_push(message=message, paths=picked, root=root),
                )
            )
            return
        if path == "/api/git/abort":
            self._body()
            self._json(git_sync.git_abort(self.root))
            return
        if path == "/api/inbox/upload":
            body = self._body()
            self._json(
                importer.upload_inbox_files(
                    target=str(body.get("target") or ""),
                    files=body.get("files") or [],
                    overwrite=_as_bool(body.get("overwrite")),
                    root=self.root,
                )
            )
            return
        if path == "/api/import/terms":
            body = self._body()
            payload = body.get("payload")
            if payload is None:
                payload = body.get("content")
            if payload is None:
                payload = body.get("text")
            if payload is None and isinstance(body.get("files"), list):
                chunks: list[str] = []
                for entry in body["files"]:
                    if isinstance(entry, dict):
                        chunks.append(str(entry.get("content") or ""))
                    elif isinstance(entry, str):
                        chunks.append(entry)
                payload = "\n".join(chunks)
            if payload is None:
                raise ApiError(400, "缺少 payload")
            root = self.root
            args = {
                "target_store": str(body.get("target_store") or "staging"),
                "conflict_mode": str(body.get("conflict_mode") or "skip"),
                "default_category": str(body.get("default_category") or "专名"),
                "dry_run": _as_bool(body.get("dry_run")),
                "doc_name": str(body.get("doc_name") or ""),
            }
            self._json(
                _start_job(
                    "import-terms",
                    root,
                    lambda: importer.import_terms(payload, root=root, **args),
                )
            )
            return
        if path == "/api/review/save":
            body = self._body()
            item = body.get("item") if isinstance(body.get("item"), dict) else body
            self._json(store.save_review_item(item, self.root))
            return
        if path == "/api/review/batch-delete":
            body = self._body()
            items = body.get("items")
            if not isinstance(items, list):
                category = str(body.get("category") or "").strip()
                srcs = body.get("srcs") or []
                items = [
                    {"category": category, "src": str(src).strip()}
                    for src in (srcs if isinstance(srcs, list) else [])
                ]
            self._json(store.delete_history_items(items, self.root))
            return
        if path == "/api/review/delete":
            body = self._body()
            item = body.get("item") if isinstance(body.get("item"), dict) else body
            self._json(store.delete_review_item(item, self.root))
            return
        if path == "/api/review/discard-edit":
            # 撤销对历史条目的本地改动（含删除），回到词库原样。
            body = self._body()
            item = body.get("item") if isinstance(body.get("item"), dict) else body
            self._json(
                store.discard_edit(
                    category=str(item.get("category") or ""),
                    src=str(item.get("src") or item.get("canonical") or ""),
                    root=self.root,
                )
            )
            return
        if path == "/api/staging/add":
            body = self._body()
            items = body.get("items")
            if isinstance(items, list):
                self._json(
                    store.append_candidates(
                        items,
                        doc_name=str(body.get("doc_name") or ""),
                        apply_noise=_as_bool(body.get("apply_noise"), False),
                        root=self.root,
                    )
                )
                return
            self._json(store.add_candidate(body, root=self.root))
            return
        if path == "/api/staging/save":
            body = self._body()
            updates = body.get("updates") if isinstance(body.get("updates"), list) else None
            if updates is None:
                if not body.get("id"):
                    raise ApiError(400, "缺少 updates 或 id")
                updates = [body]
            self._json(store.update_candidates(updates, self.root))
            return
        if path == "/api/staging/delete":
            body = self._body()
            ids = body.get("ids") or body.get("id")
            self._json(store.delete_candidate(ids, self.root))
            return
        if path == "/api/staging/publish":
            body = self._body()
            self._json(
                store.publish_release(
                    bump=str(body.get("bump") or "patch"),
                    root=self.root,
                    include_pending=_as_bool(body.get("include_pending"), False),
                )
            )
            return
        if path == "/api/staging/merge":
            body = self._body()
            self._json(
                store.merge_staging_into_release(
                    root=self.root,
                    include_pending=_as_bool(body.get("include_pending"), False),
                )
            )
            return
        if path == "/api/staging/merge-preview":
            # 并入前的差异预览：只算不改，供二次确认。
            body = self._body()
            self._json(
                store.preview_merge(
                    root=self.root,
                    include_pending=_as_bool(body.get("include_pending"), False),
                )
            )
            return
        if path == "/api/release/version":
            body = self._body()
            self._json(
                store.bump_release_version(
                    bump=str(body.get("bump") or "patch"),
                    notes=str(body.get("notes") or ""),
                    root=self.root,
                )
            )
            return
        if path == "/api/release/save":
            body = self._body()
            item = body.get("item") if isinstance(body.get("item"), dict) else body
            self._json(store.save_release_item(item, self.root))
            return
        if path == "/api/release/delete":
            body = self._body()
            self._json(
                store.delete_release_item(
                    kind=str(body.get("kind") or body.get("category") or ""),
                    src=str(body.get("src") or ""),
                    canonical=str(body.get("canonical") or ""),
                    root=self.root,
                )
            )
            return
        if path == "/api/tasks/batch-delete":
            # 必须放在 /api/tasks/<id>/delete 之前，否则会被前缀规则吃掉。
            body = self._body()
            ids = body.get("task_ids") or body.get("ids") or []
            if not isinstance(ids, list) or not ids:
                raise ApiError(400, "task_ids 不能为空")
            self._json(tasks.batch_delete_tasks([str(i) for i in ids], self.root))
            return
        if path.startswith("/api/tasks/") and path.endswith("/delete"):
            task_id = unquote(path[len("/api/tasks/") : -len("/delete")].strip("/"))
            if not task_id:
                raise ApiError(404, "缺少 task_id")
            self._json(tasks.delete_task(task_id, self.root))
            return
        if path == "/api/translation/save":
            body = self._body()
            doc_name = str(body.get("doc_name") or "").strip()
            if not doc_name:
                raise ApiError(400, "缺少 doc_name")
            self._json(
                store.save_translation(
                    doc_name,
                    body.get("units") or [],
                    source_file=str(body.get("source_file") or ""),
                    mode=str(body.get("mode") or "append"),
                    task_id=str(body.get("task_id") or ""),
                    document_profile=body.get("document_profile")
                    if isinstance(body.get("document_profile"), dict)
                    else None,
                    groups=body.get("groups") if isinstance(body.get("groups"), list) else None,
                    root=self.root,
                )
            )
            return
        if path.startswith("/api/translations/") and path.endswith("/save"):
            doc_name = unquote(
                path[len("/api/translations/") : -len("/save")].strip("/")
            )
            if not doc_name:
                raise ApiError(404, "缺少 doc_name")
            body = self._body()
            results: dict[str, Any] = {"ok": True, "doc_name": doc_name}
            if isinstance(body.get("units"), list):
                results["save"] = store.save_translation(
                    doc_name,
                    body["units"],
                    source_file=str(body.get("source_file") or ""),
                    mode=str(body.get("mode") or "append"),
                    task_id=str(body.get("task_id") or ""),
                    document_profile=body.get("document_profile")
                    if isinstance(body.get("document_profile"), dict)
                    else None,
                    groups=body.get("groups") if isinstance(body.get("groups"), list) else None,
                    root=self.root,
                )
            if isinstance(body.get("updates"), list) or body.get("confirm_scope") or body.get("group_id"):
                results["edits"] = store.save_translation_edits(
                    doc_name,
                    body.get("updates") or [],
                    confirm_scope=str(body.get("confirm_scope") or ""),
                    confirm_unit_ids=body.get("confirm_unit_ids") or [],
                    group_id=str(body.get("group_id") or ""),
                    root=self.root,
                )
            if "save" not in results and "edits" not in results:
                raise ApiError(400, "缺少 units / updates / confirm_scope")
            self._json(results)
            return
        if path.startswith("/api/translations/") and path.endswith("/export"):
            doc_name = unquote(
                path[len("/api/translations/") : -len("/export")].strip("/")
            )
            body = self._body()
            fmt = str(body.get("fmt") or body.get("format") or "txt")
            self._json(store.export_translation(doc_name, fmt=fmt, root=self.root))
            return
        if path == "/api/prompts/save":
            body = self._body()
            key = str(body.get("key") or "")
            text = body.get("text")
            if not key or not isinstance(text, str):
                raise ApiError(400, "缺少 key 或 text")
            self._json(save_prompt(key, text, self.root))
            return
        if path == "/api/prompts/validate":
            body = self._body()
            key = str(body.get("key") or "")
            if not key:
                raise ApiError(400, "缺少 key")
            self._json(validate_prompt(key, body.get("text"), self.root))
            return
        raise ApiError(404, f"未知接口：{path}")


def create_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    root: str | Path | None = None,
    attempts: int = 50,
    quiet: bool = False,
) -> ThreadingHTTPServer:
    """创建本地服务器；端口占用时自动 +1（显式传 0 则使用临时端口）。

    ``quiet=True`` 时静默 HTTP 访问日志，供测试与脚本使用。
    """
    base = get_project_root(root)
    ensure_project_layout(base)
    last_error: OSError | None = None
    candidate_port = int(port)
    for _ in range(max(1, attempts)):
        try:
            server = ThreadingHTTPServer((host, candidate_port), ApiHandler)
            server.daemon_threads = True
            server.project_root = base  # type: ignore[attr-defined]
            server.quiet = bool(quiet)  # type: ignore[attr-defined]
            return server
        except OSError as error:
            last_error = error
            if candidate_port == 0:
                raise
            candidate_port += 1
    raise OSError(f"无法在 {host} 上绑定端口：{last_error}")


def serve(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    root: str | Path | None = None,
    quiet: bool = False,
    open_browser: bool = True,
) -> None:
    import webbrowser

    server = create_server(host, port, root, quiet=quiet)
    address, actual_port = server.server_address[:2]
    url = f"http://{address}:{actual_port}/"
    print(f"cf-translate UI: {url}")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="CrashFever 专项翻译本地管理台")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--root", default="")
    parser.add_argument("--quiet", action="store_true", help="静默 HTTP 访问日志")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    args = parser.parse_args(argv)
    serve(
        host=args.host,
        port=args.port,
        root=args.root or None,
        quiet=args.quiet,
        open_browser=not args.no_browser,
    )


if __name__ == "__main__":
    main()