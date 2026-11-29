"""手动导入（词库 / 原稿）接口与数据不变量测试。"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from cf_translate.importer import import_terms as import_terms_core
from cf_translate.ui_server import create_server


REPO_ROOT = Path(__file__).resolve().parents[1]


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


def get_json(base: str, path: str) -> dict:
    with urllib.request.urlopen(base + path, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def post_json(base: str, path: str, payload: dict) -> tuple[int, dict]:
    request = urllib.request.Request(
        base + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status, json.loads(response.read().decode("utf-8"))


def import_terms(base: str, content, **extra) -> dict:
    payload = {
        "content": content,
        "target_store": extra.pop("target_store", "staging"),
        "conflict_mode": extra.pop("conflict_mode", "merge"),
        "default_category": extra.pop("default_category", "机制"),
        "dry_run": extra.pop("dry_run", True),
    }
    payload.update(extra)
    status, data = post_json(base, "/api/import/terms", payload)
    assert status == 200
    return data


# ---------------------------------------------------------------- 词库导入


def test_import_json_full_package(running_server, project_root: Path) -> None:
    _, base = running_server
    package = {
        "characters": [
            {
                "canonical": "ギル",
                "target": "吉尔",
                "aliases": [{"src": "ギル", "target": "吉尔", "kind": "简称"}],
            }
        ],
        "terms": [
            {"src": "オーバードライブ", "target": "超载", "domain": "机制"},
            {"src": "カラーゲイン", "target": "色珠恢复", "domain": "专名"},
        ],
    }
    preview = import_terms(base, package)
    assert preview["ok"] is True and preview["dry_run"] is True
    assert preview["format"].startswith("json")
    assert preview["total"] == 3
    assert preview["counts"] == {"角色": 1, "机制": 1, "专名": 1}
    assert preview["added"] == 3
    assert not list((project_root / "data" / "staging" / "batches").glob("batch_*.json"))

    applied = import_terms(base, package, dry_run=False)
    assert applied["added"] == 3
    staging = get_json(base, "/api/staging?status=")
    sources = {item["src"] for item in staging["items"]}
    assert {"ギル", "オーバードライブ", "カラーゲイン"} <= sources
    gil = next(item for item in staging["items"] if item["src"] == "ギル")
    assert gil["category"] == "角色"
    assert gil["status"] == "pending"


def test_import_json_terms_array_keeps_ambiguous_fields(running_server) -> None:
    _, base = running_server
    data = import_terms(
        base,
        [
            {"src": "ブレイク", "target": "破坏", "domain": "机制"},
            {"src": "ラー", "target": "拉", "domain": "机制", "ambiguous": True, "ambiguous_reason": "神名 / 拉面"},
        ],
        dry_run=False,
    )
    assert data["added"] == 2
    items = get_json(base, "/api/staging?status=")["items"]
    plain = next(item for item in items if item["src"] == "ブレイク")
    ambiguous = next(item for item in items if item["src"] == "ラー")
    assert plain["ambiguous"] is False and plain["ambiguous_reason"] == ""
    assert "note" not in plain
    assert ambiguous["ambiguous"] is True
    assert ambiguous["ambiguous_reason"] == "神名 / 拉面"


def test_import_csv_with_chinese_headers(running_server) -> None:
    _, base = running_server
    text = "原文,译文,分类,翻译备注,多义,消歧指引,关联角色\n\"ボム,爆弾\",炸弹,机制,连携用,否,,,\nギル,吉尔,角色,团长,否,,ギルガメッシュ\n"
    data = import_terms(base, text, dry_run=False)
    assert data["format"] in {"csv", "tsv"}
    assert data["added"] + data["aliases_added"] == 2
    items = get_json(base, "/api/staging?status=")["items"]
    bom = next(item for item in items if "ボム" in item["src"])
    assert bom["src"] == "ボム,爆弾"
    assert bom["translation_note"] == "连携用"
    assert "note" not in bom
    character = next(item for item in items if item["src"] == "ギル")
    assert character["category"] == "角色"
    assert "ギルガメッシュ" in (character.get("related") or [character.get("related_character", "")])


def test_import_tsv_with_english_headers(running_server) -> None:
    _, base = running_server
    text = "source\ttarget\tcategory\ttranslation_note\nドロップ\t掉落\t机制\t道具\nヌルポン\t努尔蓬\t专名\t\n"
    data = import_terms(base, text, dry_run=False)
    assert data["format"] == "tsv"
    assert data["added"] == 2
    assert data["counts"] == {"角色": 0, "机制": 1, "专名": 1}
    items = get_json(base, "/api/staging?status=")["items"]
    assert {item["src"] for item in items} == {"ドロップ", "ヌルポン"}


def test_import_pasted_headerless_tsv_and_csv(running_server) -> None:
    _, base = running_server
    pasted = "ハートパネル\t心之面板\t机制\t面板\nマルチチェイン\t多重连锁\t机制\t连击\n"
    data = import_terms(base, pasted, dry_run=False)
    assert data["format"] in {"tsv", "pasted_tsv"}
    assert data["total"] == 2
    assert data["added"] == 2
    items = get_json(base, "/api/staging?status=")["items"]
    assert {item["target"] for item in items} == {"心之面板", "多重连锁"}

    pasted_comma = "フィーバータイム,狂热时间\n"
    comma = import_terms(base, pasted_comma, dry_run=False)
    assert comma["format"] in {"csv", "pasted_csv"}
    assert comma["added"] == 1


def test_import_dry_run_preview_does_not_write(running_server, project_root: Path) -> None:
    _, base = running_server
    batch_dir = project_root / "data" / "staging" / "batches"

    def snapshot() -> dict[str, str]:
        return {
            path.name: path.read_text(encoding="utf-8")
            for path in sorted(batch_dir.glob("batch_*.json"))
        }

    before = snapshot()
    rows = "\n".join(f"語{i}\t译{i}\t机制\t" for i in range(20))
    data = import_terms(base, rows, dry_run=True)
    assert data["total"] == 20
    assert len(data["preview"]) == 15
    assert data["preview_total"] == 20
    assert data["preview"][0]["action"] == "added"
    assert snapshot() == before


def test_import_rejects_release_target(running_server, project_root: Path) -> None:
    """导入不能直写 release：release 只能由「并入词库」在人工审定后写入。

    允许直接导入会绕过审定、跳过批次记录，等于取消 staging 这层物理隔离。
    """
    _, base = running_server
    before = (project_root / "data" / "release" / "terms.json").read_text(encoding="utf-8")

    # 函数层：直接调用应抛 ValueError
    with pytest.raises(ValueError, match="不能直写翻译词库"):
        import_terms_core(
            [{"src": "プロテクトブレイク", "target": "护盾破坏", "domain": "机制"}],
            target_store="release",
            root=project_root,
            dry_run=False,
        )
    # 词库未被改动
    assert (project_root / "data" / "release" / "terms.json").read_text(encoding="utf-8") == before

    # HTTP 层：同样被拒（400），不会静默写入
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        import_terms(
            base,
            [{"src": "プロテクトブレイク", "target": "护盾破坏", "domain": "机制"}],
            target_store="release",
            dry_run=False,
        )
    assert excinfo.value.code == 400
    assert (project_root / "data" / "release" / "terms.json").read_text(encoding="utf-8") == before

    # 同样的内容导入 staging 则正常进入草稿
    staged = import_terms(
        base,
        [{"src": "プロテクトブレイク", "target": "护盾破坏", "domain": "机制", "translation_note": "护盾"}],
        target_store="staging",
        dry_run=False,
    )
    assert staged["target_store"] == "staging"
    assert staged["added"] == 1


def test_conflict_modes_skip_merge_overwrite(running_server, project_root: Path) -> None:
    """冲突策略在草稿区同样生效：skip 跳过、merge 补空、overwrite 覆盖。

    导入只能写 staging（release 由「并入词库」写入），所以这里全部在草稿上验证。
    """
    _, base = running_server
    original = {"src": "ボム", "target": "炸弹", "domain": "机制", "translation_note": "旧译注"}
    import_terms(base, [original], target_store="staging", conflict_mode="merge", dry_run=False)

    def current() -> dict:
        items = get_json(base, "/api/staging?status=")["items"]
        return next(item for item in items if item["src"] == "ボム")

    skipped = import_terms(
        base,
        [{"src": "ボム", "target": "爆弾", "domain": "机制", "translation_note": "新译注"}],
        target_store="staging",
        conflict_mode="skip",
        dry_run=False,
    )
    assert skipped["added"] == 0 and skipped["skipped"] == 1
    assert current()["target"] == "炸弹"

    merged = import_terms(
        base,
        [{"src": "ボム", "target": "爆弾", "domain": "机制", "translation_note": ""}],
        target_store="staging",
        conflict_mode="merge",
        dry_run=False,
    )
    # 已有译名与备注时 merge 不覆盖
    assert merged["updated"] == 0 and merged["skipped"] == 1
    assert current()["target"] == "炸弹"
    assert current()["translation_note"] == "旧译注"

    overwritten = import_terms(
        base,
        [{"src": "ボム", "target": "爆弾", "domain": "机制", "translation_note": "覆盖"}],
        target_store="staging",
        conflict_mode="overwrite",
        dry_run=False,
    )
    assert overwritten["updated"] == 1
    assert current()["target"] == "爆弾"
    assert current()["translation_note"] == "覆盖"


def test_import_rejects_bad_parameters(running_server) -> None:
    _, base = running_server
    with pytest.raises(urllib.error.HTTPError) as exc:
        post_json(base, "/api/import/terms", {"content": "x", "target_store": "nowhere"})
    assert exc.value.code == 400
    assert json.loads(exc.value.read())["ok"] is False
    with pytest.raises(urllib.error.HTTPError) as exc2:
        post_json(base, "/api/import/terms", {"target_store": "release"})
    assert exc2.value.code == 400


# ---------------------------------------------------------------- 原稿收件箱


def test_inbox_upload_listing_and_rename(running_server, project_root: Path) -> None:
    _, base = running_server
    status, data = post_json(
        base,
        "/api/inbox/upload",
        {"target": "to_extract", "files": [{"name": "story.md", "content": "# 第一章\n"}]},
    )
    assert status == 200 and data["ok"] is True
    assert data["count"] == 1
    assert (project_root / "input" / "to_extract" / "story.md").is_file()

    _, second = post_json(
        base,
        "/api/inbox/upload",
        {"target": "to_extract", "files": [{"name": "story.md", "content": "# 第二章\n"}]},
    )
    assert second["uploaded"][0]["name"] == "story (1).md"
    assert (project_root / "input" / "to_extract" / "story (1).md").is_file()

    _, overwritten = post_json(
        base,
        "/api/inbox/upload",
        {"target": "to_extract", "overwrite": True, "files": [{"name": "story.md", "content": "# 覆盖\n"}]},
    )
    assert overwritten["uploaded"][0]["overwritten"] is True
    assert "覆盖" in (project_root / "input" / "to_extract" / "story.md").read_text(encoding="utf-8")

    inbox = get_json(base, "/api/inbox")
    assert inbox["ok"] is True
    assert inbox["folders"]["to_extract"]["count"] == 2
    assert inbox["folders"]["to_translate"]["count"] == 0
    names = {item["name"] for item in inbox["folders"]["to_extract"]["files"]}
    assert names == {"story.md", "story (1).md"}


def test_inbox_upload_rejects_illegal_names(running_server, project_root: Path) -> None:
    _, base = running_server
    for bad in ("../evil.txt", "sub/dir.md", "..\\evil.txt"):
        with pytest.raises(urllib.error.HTTPError) as exc:
            post_json(base, "/api/inbox/upload", {"target": "to_extract", "files": [{"name": bad, "content": "x"}]})
        assert exc.value.code == 400
        payload = json.loads(exc.value.read())
        assert payload["ok"] is False
        assert "路径穿越" in payload["error"] or "非法" in payload["error"]
    for bad in ("evil.exe", "evil.js", "evil"):
        with pytest.raises(urllib.error.HTTPError) as exc:
            post_json(base, "/api/inbox/upload", {"target": "to_translate", "files": [{"name": bad, "content": "x"}]})
        assert exc.value.code == 400
    assert not (project_root / "input" / "to_extract" / "evil.txt").exists()
    assert not (project_root / "input" / "to_translate").joinpath("evil.exe").exists()


def test_inbox_upload_rejects_bad_target_and_empty(running_server) -> None:
    _, base = running_server
    with pytest.raises(urllib.error.HTTPError) as exc:
        post_json(base, "/api/inbox/upload", {"target": "elsewhere", "files": [{"name": "a.md", "content": "x"}]})
    assert exc.value.code == 400
    with pytest.raises(urllib.error.HTTPError) as exc2:
        post_json(base, "/api/inbox/upload", {"target": "to_extract", "files": []})
    assert exc2.value.code == 400


# ---------------------------------------------------------------- 数据不变量


def test_release_terms_never_fill_ambiguous_reason_when_not_ambiguous() -> None:
    terms_path = REPO_ROOT / "data" / "release" / "terms.json"
    assert terms_path.is_file(), "翻译词库 terms.json 必须存在"
    terms = json.loads(terms_path.read_text(encoding="utf-8"))
    assert terms, "翻译词库不应为空"
    bad = [item["src"] for item in terms if item.get("ambiguous") is False and str(item.get("ambiguous_reason") or "")]
    assert bad == [], f"非多义术语仍带消歧说明：{bad[:5]}"
    ambiguous = [item for item in terms if item.get("ambiguous") is True]
    assert ambiguous, "多义术语应保留其消歧说明"


def test_release_terms_keep_src_target_domain_without_note() -> None:
    terms = json.loads((REPO_ROOT / "data" / "release" / "terms.json").read_text(encoding="utf-8"))
    for item in terms:
        assert item.get("src"), f"缺 src：{item}"
        assert item.get("target") is not None
        assert "note" not in item
        assert item.get("domain") in {"机制", "专名", None, ""}


# ---------------------------------------------------------------- 前端页面


def test_app_html_has_five_tabs_and_import_modals() -> None:
    html = (REPO_ROOT / "src" / "cf_translate" / "web" / "app.html").read_text(encoding="utf-8")
    for tab in ("progress", "staging", "release", "translations", "prompts"):
        assert f'data-tab="{tab}"' in html
        assert f'id="view-{tab}"' in html
    assert 'id="termImportModal"' in html
    assert 'id="inboxModal"' in html
    assert "手动导入词库" in html
    assert "导入原稿" in html
    assert 'id="termDrop"' in html and 'id="inboxDrop"' in html
    assert "term-preview" not in html or "termPreview" in html
    assert "__APP_JS__" not in html


def test_app_html_is_offline_and_styled() -> None:
    html = (REPO_ROOT / "src" / "cf_translate" / "web" / "app.html").read_text(encoding="utf-8")
    assert "http://" not in html and "https://" not in html
    assert "<script src" not in html and "<link rel=\"stylesheet\"" not in html
    assert "@import" not in html
    assert "--bg:#0d1119" in html.replace(" ", "")
    assert "repeat(3,minmax(0,1fr))" in html.replace(" ", "")
    assert "⚖️ 多义" in html
    assert "● 已确认·参与正文" in html
    assert "⏳ 待确认·不参与正文" in html