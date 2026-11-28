"""阶段 4A 后端升级专项测试：路径 / 收件箱树 / 手动初始化 / 翻译备注 / 批次共享 / Git 同步。"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from cf_translate import git_sync, importer, paths, store, tasks
from cf_translate.matcher import Matcher, format_constraints
from cf_translate.schema import normalize_alias, normalize_candidate, normalize_character, normalize_term
from cf_translate.ui_server import create_server


REPO_ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------ 1. 路径


def test_layout_dirs_and_gitignore(project_root: Path) -> None:
    assert paths.staging_batches_dir(project_root) == project_root / "data" / "staging" / "batches"
    assert paths.checkups_dir(project_root) == project_root / "output" / "checkups"
    paths.ensure_project_layout(project_root)
    assert (project_root / "data" / "staging" / "batches").is_dir()
    assert (project_root / "output" / "checkups").is_dir()

    ignores = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    # 入库边界：只有翻译词库进 Git；草稿批次、原稿、产物、运行时全部本地
    for line in (
        "!data/staging/batches/",
        "!data/staging/batches/.gitkeep",
        "input/**",
        "output/**",
        "data/tasks/*",
        "data/runtime/*",
        "data/profiles/*",
    ):
        assert line in ignores
    # 草稿批次文件不得被放行：草稿含原文语境，只在本机流转。
    assert "!data/staging/batches/*.json" not in ignores
    # 原稿与产物不得有任何放行例外（只允许把目录本身和 .gitkeep 解除忽略）
    for line in ignores.splitlines():
        text = line.strip()
        if not text.startswith("!output/") and not text.startswith("!input/"):
            continue
        assert text.endswith("/") or text.endswith(".gitkeep"), f"产物/原稿被放行：{text}"


# --------------------------------------------------------- 2. 收件箱递归统计


def _write(path: Path, text: str = "ケーターはボムを使った。") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_data_counts_recursive(project_root: Path) -> None:
    folder = project_root / "input" / "to_extract"
    _write(folder / "top.md")
    _write(folder / "01_角色图鉴" / "a.md")
    _write(folder / "01_角色图鉴" / "deep" / "b.json", '{"units": []}')
    _write(folder / ".hidden" / "c.md")
    _write(folder / "01_角色图鉴" / "skip.bin", "x")

    counts = store.data_counts(project_root)
    inbox = counts["inbox"]
    assert inbox["to_extract"] == 3
    assert inbox["to_extract_dirs"] == 1
    assert inbox["to_translate"] == 0


def test_list_inbox_tree(project_root: Path) -> None:
    folder = project_root / "input" / "to_extract"
    _write(folder / "01_角色图鉴" / "00001_ジェリー.md")
    _write(folder / "01_角色图鉴" / "00002_ケーター.md")
    _write(folder / "02_剧情" / "story.md")
    _write(folder / "root_one.md")

    tree = importer.list_inbox_tree(target="to_extract", root=project_root)
    block = tree["to_extract"]
    names = {row["name"]: row for row in block["dirs"]}
    assert set(names) == {"01_角色图鉴", "02_剧情"}
    assert names["01_角色图鉴"]["file_count"] == 2
    assert block["root_file_count"] == 1
    assert block["root_files"][0]["relative"] == "root_one.md"

    scoped = importer.list_inbox_tree(
        target="to_extract", subdir="01_角色图鉴", limit=1, root=project_root
    )
    assert scoped["to_extract"]["total_matched"] == 2
    assert scoped["to_extract"]["truncated"] is True
    assert len(scoped["to_extract"]["files"]) == 1

    keyword = importer.list_inbox_tree(
        target="to_extract", keyword="ケーター", root=project_root
    )
    assert keyword["to_extract"]["total_matched"] == 1


# ------------------------------------------------- 3. 手动初始化 + 命中报告


def test_init_extract_task_by_directory(project_root: Path) -> None:
    folder = project_root / "input" / "to_extract" / "12_界面与引导"
    _write(folder / "a.md", "# 界面\nケーターがボムを使った。\n")
    _write(folder / "b.md", "カグツチがドロップした。\n")

    # 一个文件一个任务：目录展开成 2 个任务，任务名为各自文件名。
    result = tasks.init_extract_task(source_files="12_界面与引导", root=project_root)
    assert result["task_count"] == 2
    assert len(result["task_ids"]) == 2
    names = {item["document_name"] for item in result["tasks"]}
    assert names == {"12_界面与引导/a", "12_界面与引导/b"}

    first = result["tasks"][0]
    assert first["match_summary"]["approved_hits"] >= 1
    assert first["report_files"]["json"] and Path(first["report_files"]["json"]).is_file()
    assert "md" not in first["report_files"]
    assert not list((project_root / "output" / "checkups").glob("*.md"))

    report = tasks.get_task_report(first["task_id"], fmt="json", root=project_root)
    assert report["report"]["kind"] == "extract"
    assert report["report"]["approved_terms"]
    documents = report["report"]["documents"]
    assert documents and any("ケーター" in item["text"] for item in documents)
    assert all(item.get("source_file") for item in documents)
    with pytest.raises(ValueError, match="仅提供 JSON"):
        tasks.get_task_report(first["task_id"], fmt="md", root=project_root)

    listing = tasks.list_extract_tasks(project_root)
    row = next(item for item in listing["tasks"] if item["task_id"] == first["task_id"])
    assert row["task_name"] == first["document_name"]
    assert row["report_files"]["json"]
    assert row["match_summary"]["approved_hits"] >= 1

    detail = tasks.get_extract_task(first["task_id"], project_root)
    assert detail["document_name"] == first["document_name"]
    assert "md" not in detail["report_files"]

    tree = importer.list_inbox_tree(target="to_extract", subdir="12_界面与引导", root=project_root)
    assert all(
        row["existing_task_id"] in set(result["task_ids"])
        for row in tree["to_extract"]["files"]
    )


def test_open_report_folder_opens_checkups_dir(project_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(project_root / "input" / "to_extract" / "open_folder.txt", "ケーターが来た。\n")
    result = tasks.init_extract_task(source_files="open_folder.txt", root=project_root)
    calls: list[tuple[Path, Path | None]] = []
    monkeypatch.setattr(
        tasks, "_launch_folder", lambda folder, select=None: calls.append((folder, select))
    )
    response = tasks.open_report_folder(result["task_id"], root=project_root)
    assert response["ok"] is True
    assert Path(response["path"]) == paths.checkups_dir(project_root)
    assert calls and calls[0][0] == paths.checkups_dir(project_root)
    # 报告存在时应传入选中的文件，让资源管理器高亮它。
    assert calls[0][1] is not None and Path(calls[0][1]).is_file()
    assert response["selected"] == str(Path(calls[0][1]))


def test_release_category_all_returns_every_category(project_root: Path) -> None:
    all_items = store.list_release_items(category="全部", root=project_root)
    character_items = store.list_release_items(category="角色", root=project_root)
    assert all_items["total"] == 4
    assert character_items["total"] == 2
    assert {row["category"] for row in all_items["items"]} == {"角色", "机制"}


def test_init_translate_task_reports_and_skeleton(project_root: Path) -> None:
    store.append_candidates(
        [
            {
                "category": "机制",
                "src": "ボム",
                "target": "草稿里的炸弹",
                "status": "pending",
            }
        ],
        doc_name="草稿",
        root=project_root,
    )
    folder = project_root / "input" / "to_translate" / "章节一"
    _write(folder / "story1.md", "# 章节一\nケーターはボムを使った。\n\nドロップした。\n")

    result = tasks.init_translate_task(source_files="章节一/story1.md", root=project_root)
    assert result["document_name"] == "章节一/story1"
    assert result["approved_hits"] >= 2
    assert Path(result["report_files"]["json"]).is_file()
    skeleton = project_root / "data" / "runtime" / "translations" / "章节一" / "story1_zh.json"
    assert skeleton.is_file()
    document = json.loads(skeleton.read_text(encoding="utf-8"))
    assert document["task_id"] == result["task_id"]
    assert document["units"]
    assert all(unit["translation"] == "" and unit["status"] == "pending" for unit in document["units"])

    report = tasks.get_task_report(result["task_id"], fmt="json", root=project_root)
    # 严格只用已批准词库：草稿不得混入翻译命中报告
    assert report["report"]["staging_terms"] == []
    targets = {row["target"] for row in report["report"]["approved_terms"]}
    assert "炸弹" in targets and "草稿里的炸弹" not in targets
    documents = report["report"]["documents"]
    assert documents and any("ケーター" in item["text"] for item in documents)

    row = tasks.get_translate_task(result["task_id"], project_root)
    assert row["report_files"]["json"]
    assert row["approved_unique"] >= 2
    listed = tasks.list_translate_tasks(project_root)["tasks"]
    assert any(item["task_id"] == result["task_id"] and item["report_files"]["json"] for item in listed)


# --------------------------------------------------------- 4. translation_note


def test_translation_note_schema_and_store(project_root: Path) -> None:
    assert normalize_alias({"src": "a", "translation_note": "别名注"})["translation_note"] == "别名注"
    assert normalize_character({"canonical": "x", "translate_note": "角色注"})["translation_note"] == "角色注"
    assert normalize_term({"src": "y", "trans_note": "术语注"})["translation_note"] == "术语注"
    assert normalize_candidate({"src": "z", "翻译备注": "草稿注"})["translation_note"] == "草稿注"

    store.save_release_term(
        {
            "src": "テスト",
            "target": "测试",
            "domain": "机制",
            "translation_note": "译注ABC",
        },
        root=project_root,
    )
    term = next(
        item for item in store.load_release(project_root)["terms"] if item["src"] == "テスト"
    )
    assert term["translation_note"] == "译注ABC"
    assert "note" not in term

    store.save_release_character(
        {
            "canonical": "テストキャラ",
            "target": "测试角色",
            "translation_note": "角色译注",
        },
        root=project_root,
    )
    character = next(
        item
        for item in store.load_release(project_root)["characters"]
        if item["canonical"] == "テストキャラ"
    )
    assert character["translation_note"] == "角色译注"
    assert "note" not in character


def test_matcher_constraints_use_translation_note_only(project_root: Path) -> None:
    store.save_release_term(
        {
            "src": "テスト",
            "target": "测试",
            "domain": "机制",
            "translation_note": "译注ABC",
        },
        root=project_root,
    )
    matcher = Matcher.load(project_root)
    matches = matcher.match("テストを使う")
    assert matches and matches[0]["translation_note"] == "译注ABC"
    assert "note" not in matches[0]
    text = format_constraints(matches)
    assert "翻译备注：译注ABC" in text


def test_importer_header_translation_note(project_root: Path) -> None:
    result = importer.import_terms(
        "原文\t译名\t分类\t翻译备注\nアルファ\t阿尔法\t机制\t给翻译看的备注\n",
        target_store="staging",
        conflict_mode="merge",
        default_category="机制",
        dry_run=False,
        doc_name="表头导入",
        root=project_root,
    )
    assert result["added"] == 1
    candidate = next(
        item for item in store.load_staging(project_root)["candidates"] if item["src"] == "アルファ"
    )
    assert candidate["translation_note"] == "给翻译看的备注"


# --------------------------------------------------- 5. staging 自增批次共享


def _batch_files(root: Path) -> list[Path]:
    folder = paths.staging_batches_dir(root)
    return sorted(folder.glob("batch_*.json"))


def test_staging_batch_autoincrement_and_inplace(project_root: Path) -> None:
    store.append_candidates(
        [{"category": "机制", "src": "アルファ", "target": "阿尔法"}],
        doc_name="docA",
        root=project_root,
    )
    batches = _batch_files(project_root)
    assert len(batches) == 1
    assert re.match(r"^batch_0001_\d{8}_docA\.json$", batches[0].name)

    store.append_candidates(
        [{"category": "机制", "src": "ベータ", "target": "贝塔"}],
        doc_name="docB",
        root=project_root,
    )
    batches = _batch_files(project_root)
    assert len(batches) == 2
    indexes = sorted(int(re.match(r"^batch_(\d+)_", path.name).group(1)) for path in batches)
    assert indexes == [1, 2]

    loaded = store.load_staging(project_root)["candidates"]
    assert {row["src"] for row in loaded} == {"アルファ", "ベータ"}
    alpha = next(row for row in loaded if row["src"] == "アルファ")
    assert alpha["_batch_file"] == "batch_0001_" + batches[0].name[len("batch_0001_") :]

    store.update_candidates([{"id": alpha["id"], "target": "阿尔法2"}], project_root)
    assert len(_batch_files(project_root)) == 2
    updated = next(
        row for row in store.load_staging(project_root)["candidates"] if row["src"] == "アルファ"
    )
    assert updated["target"] == "阿尔法2"
    raw = json.loads(
        (paths.staging_batches_dir(project_root) / updated["_batch_file"]).read_text(encoding="utf-8")
    )
    assert raw["candidates"][0]["target"] == "阿尔法2"
    assert "_batch_file" not in raw["candidates"][0]

    store.delete_candidate([updated["id"]], project_root)
    remaining = _batch_files(project_root)
    assert len(remaining) == 1
    assert "docB" in remaining[0].name


def test_staging_merges_multiple_batches(project_root: Path) -> None:
    """多个批次文件按文件名升序合并；草稿只认 batches 目录。"""
    store.append_candidates(
        [{"category": "机制", "src": "アルファ", "target": "阿尔法"}],
        doc_name="docC",
        root=project_root,
    )
    store.append_candidates(
        [{"category": "机制", "src": "ベータ", "target": "贝塔"}],
        doc_name="docD",
        root=project_root,
    )
    rows = store.load_staging(project_root)["candidates"]
    assert {row["src"] for row in rows} == {"アルファ", "ベータ"}
    assert all(row["_batch_file"].startswith("batch_") for row in rows)


def test_publish_and_merge_alias_clear_batches(project_root: Path) -> None:
    store.append_candidates(
        [
            {"category": "机制", "src": "アルファ", "target": "阿尔法", "status": "approved"},
            {
                "category": "角色",
                "src": "ケータ",
                "target": "小凯",
                "related": ["ケーター"],
                "status": "approved",
            },
        ],
        doc_name="docPub",
        root=project_root,
    )
    result = store.publish_release(root=project_root)
    assert result["ok"] is True
    assert store.load_staging(project_root)["candidates"] == []
    assert _batch_files(project_root) == []


# ------------------------------------------------------------- 6. Git 同步


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=True,
    )


def _make_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Tester")
    _write(repo / "data" / "release" / "terms.json", '{"terms": []}')
    _write(repo / "input" / "secret.json", '{"secret": 1}')
    _write(repo / "src" / "module.py", "VALUE = 1\n")
    _write(repo / "README.md", "hello\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    return repo, bare


def test_git_allowlist_predicate() -> None:
    assert git_sync.is_allowed("data/release/terms.json")
    # 草稿批次不入库：含原文语境摘录，只在本地流转。
    assert not git_sync.is_allowed("data/staging/batches/batch_0001_20260101_a.json")
    assert git_sync.is_allowed("README.md")
    assert git_sync.is_allowed("src/cf_translate/store.py")
    assert not git_sync.is_allowed("input/to_extract/a.md")
    assert not git_sync.is_allowed("output/translations/a.json")
    assert not git_sync.is_allowed("data/tasks/ext-1.json")
    assert not git_sync.is_allowed("data/runtime/translations/a.json")


def test_git_status_push_only_allowlist(tmp_path: Path) -> None:
    repo, bare = _make_repo(tmp_path)
    _write(repo / "data" / "release" / "terms.json", '{"terms": [1]}')
    _write(repo / "src" / "module.py", "VALUE = 2\n")
    _write(repo / "input" / "secret.json", '{"secret": 999}')

    status = git_sync.git_status(repo)
    allowed = {row["path"] for row in status["allowed"]}
    blocked = {row["path"] for row in status["blocked"]}
    assert "data/release/terms.json" in allowed
    assert "src/module.py" in allowed
    assert "input/secret.json" in blocked
    assert status["dirty"] is True

    pushed = git_sync.git_push(repo, message="只同步白名单")
    assert pushed["ok"] is True and pushed["pushed"] is True
    assert "input/secret.json" not in pushed["staged"]
    assert set(pushed["staged"]) == {"data/release/terms.json", "src/module.py"}

    remote_secret = _git(bare, "show", "HEAD:input/secret.json").stdout.strip()
    assert remote_secret == '{"secret": 1}'
    remote_terms = _git(bare, "show", "HEAD:data/release/terms.json").stdout.strip()
    assert remote_terms == '{"terms": [1]}'


def test_git_pull_and_abort(tmp_path: Path) -> None:
    repo, bare = _make_repo(tmp_path)
    other = tmp_path / "other"
    _git(tmp_path, "clone", str(bare), str(other))
    _git(other, "config", "user.email", "b@example.com")
    _git(other, "config", "user.name", "Other")
    _write(other / "data" / "release" / "terms.json", '{"terms": [2]}')
    _git(other, "add", "-A")
    _git(other, "commit", "-m", "远端更新")
    _git(other, "push", "origin", "main")

    before = (repo / "data" / "runtime" / "revision.txt").read_text(encoding="utf-8") if (repo / "data" / "runtime" / "revision.txt").is_file() else ""
    pulled = git_sync.git_pull(repo)
    assert pulled["ok"] is True
    assert pulled["conflict"] is False
    assert (repo / "data" / "release" / "terms.json").read_text(encoding="utf-8") == '{"terms": [2]}'
    after = (repo / "data" / "runtime" / "revision.txt").read_text(encoding="utf-8")
    assert after != before

    abort = git_sync.git_abort(repo)
    assert abort["ok"] is False and abort["aborted"] is False

    status = git_sync.git_status(tmp_path / "not_a_repo_missing")
    assert status["is_repo"] is False


# --------------------------------------------------------------- 7. HTTP 路由


@pytest.fixture
def running_server(project_root: Path):
    server = create_server(host="127.0.0.1", port=0, root=project_root, quiet=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _get(base: str, path: str) -> dict:
    with urllib.request.urlopen(base + path, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def _post(base: str, path: str, payload: dict) -> dict:
    request = urllib.request.Request(
        base + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def test_http_routes_stage4(running_server, project_root: Path) -> None:
    _, base = running_server
    folder = project_root / "input" / "to_translate" / "界面"
    _write(folder / "ui1.md", "ケーターはボムを使った。\n")
    _write(project_root / "input" / "to_extract" / "界面" / "ex1.md", "ケーターはボムを使った。\n")

    tree = _get(base, "/api/inbox/tree?target=to_translate")
    assert tree["ok"] is True
    assert tree["to_translate"]["dirs"][0]["name"] == "界面"

    created = _post(base, "/api/tasks/translate/init", {"source_files": "界面/ui1.md"})
    task_id = created["task_id"]
    assert created["report_files"]["json"]

    report = _get(base, f"/api/tasks/{task_id}/report?format=json")
    assert report["ok"] is True
    assert report["report"]["kind"] == "translate"

    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(
            base + f"/api/tasks/{task_id}/report?format=md&download=1", timeout=10
        )
    assert exc.value.code == 400

    git_state = _get(base, "/api/git/status")
    assert git_state["ok"] is True
    assert git_state["is_repo"] is False

    extract = _post(base, "/api/tasks/extract/init", {"source_files": "界面"})
    # 一个文件一个任务：目录下的文件各建任务，取首个任务的名称。
    assert extract["task_count"] >= 1
    assert extract["tasks"][0]["document_name"].startswith("界面/")


def test_app_html_stage4b_features() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    html = (repo_root / "src" / "cf_translate" / "web" / "app.html").read_text(encoding="utf-8")
    for tab in ("progress", "staging", "release", "translations", "prompts", "sync"):
        assert f'data-tab="{tab}"' in html
        assert f'id="view-{tab}"' in html
    assert 'id="reportModal"' in html
    assert "autoSizeTextarea" in html
    assert "overflow:hidden" in html.replace(" ", "")
    assert "translation_note" in html
    assert 'data-rel-cat="全部"' in html
    assert "task-open-folder" in html
    assert "⬇ JSON" not in html
    assert "/api/inbox/tree" in html
    assert "/api/tasks/extract/init" in html
    assert "/api/tasks/translate/init" in html
    assert "/api/git/status" in html
    assert "/api/git/pull" in html
    assert "/api/git/push" in html
    assert "http://" not in html and "https://" not in html

def test_untranslated_and_kana_residual_detected() -> None:
    """原文照抄与假名残留必须被拦下；纯专名原样保留只给软告警。"""
    from cf_translate.matcher import Matcher
    from cf_translate.qa import check_translation

    matcher = Matcher.load()

    copy = check_translation("あの日のことを思い出す", "あの日のことを思い出す", matcher)
    assert copy["passed"] is False
    assert {w["code"] for w in copy["errors"]} >= {"untranslated", "kana_residual"}

    partial = check_translation("あの日のことを思い出す", "あの日的事情回忆起来", matcher)
    assert partial["passed"] is False
    assert "kana_residual" in {w["code"] for w in partial["errors"]}

    particle = check_translation("スターマインを放つ", "释放スターマインを", matcher)
    assert particle["passed"] is False

    # 未收录专名按文风允许保留原文，不能判成硬伤
    proper = check_translation("スターマインを放つ", "释放スターマイン", matcher)
    assert proper["passed"] is True
    assert "kana_kept" in {w["code"] for w in proper["warnings"]}

    bare = check_translation("スターマイン", "スターマイン", matcher)
    assert bare["passed"] is True

    ok = check_translation("あの日のことを思い出す", "回想起那一天的事", matcher)
    assert ok["passed"] is True and not ok["warnings"]



def test_unit_id_is_sequential_number(tmp_path: Path) -> None:
    """unit_id 就是文档内序号：模型只需回填数字，避免抄错 16 位摘要。"""
    from cf_translate.parser import parse_document

    path = tmp_path / "seq.json"
    path.write_text(
        '[{"a": "ジェリーが来た"}, {"a": "赤パネルを破壊"}]', encoding="utf-8"
    )
    units = parse_document(path)
    assert [unit["unit_id"] for unit in units] == ["1", "2"]

    text_path = tmp_path / "seq.txt"
    text_path.write_text("ジェリーが来た\n赤パネルを破壊\n", encoding="utf-8")
    text_units = parse_document(text_path)
    assert [unit["unit_id"] for unit in text_units] == ["1", "2"]


def test_formats_endpoint_lists_supported_suffixes() -> None:
    """导入格式接口要如实反映后端校验白名单。"""
    from cf_translate import importer

    assert importer.UPLOAD_SUFFIXES == (".json", ".md", ".txt")
    assert importer.TERM_IMPORT_SUFFIXES == (".json", ".csv", ".tsv", ".txt")
    # 两边都支持 JSON / TXT；词库导入额外支持 CSV / TSV 表格，原稿额外支持 Markdown。
    assert {".json", ".txt"} <= set(importer.TERM_IMPORT_SUFFIXES)
    assert ".csv" in importer.TERM_IMPORT_SUFFIXES
    assert ".tsv" in importer.TERM_IMPORT_SUFFIXES


def test_inbox_rejects_unsupported_suffix_with_explicit_hint() -> None:
    """不支持的后缀要报错，且错误信息里写明支持哪些格式。"""
    import pytest as _pytest

    from cf_translate import importer

    with _pytest.raises(ValueError) as exc:
        importer.safe_upload_name("story.docx")
    message = str(exc.value)
    assert ".json" in message and ".md" in message and ".txt" in message
