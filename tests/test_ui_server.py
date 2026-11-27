from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from cf_translate.state_view import compute_data_revision
from cf_translate.store import append_candidates, list_staging
from cf_translate.ui_server import create_server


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


def _get(base: str, path: str) -> tuple[int, bytes, str]:
    with urllib.request.urlopen(base + path, timeout=10) as response:
        return response.status, response.read(), response.headers.get("Content-Type", "")


def _post(base: str, path: str, payload: dict) -> dict:
    request = urllib.request.Request(
        base + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def test_health_revision_and_state(running_server, project_root: Path) -> None:
    _, base = running_server
    status, body, _ = _get(base, "/api/health")
    assert status == 200
    assert json.loads(body)["ok"] is True
    status, body, _ = _get(base, "/api/revision")
    revision = json.loads(body)["data_revision"]
    assert revision == compute_data_revision(project_root)
    status, body, _ = _get(base, "/api/state")
    state = json.loads(body)
    assert set(state) >= {"staging", "release", "translations", "data_revision"}
    assert state["data_revision"] == revision


def test_root_serves_unified_workspace(running_server) -> None:
    _, base = running_server
    status, body, content_type = _get(base, "/")
    assert status == 200
    assert "text/html" in content_type
    html = body.decode("utf-8")
    assert "CrashFever" in html
    for tab in ("progress", "staging", "release", "translations", "prompts"):
        assert f'data-tab="{tab}"' in html
    assert 'id="termImportModal"' in html
    assert 'id="inboxModal"' in html
    assert "http://" not in html and "https://" not in html


def test_save_and_publish_endpoints(running_server, project_root: Path) -> None:
    server, base = running_server
    append_candidates(
        [{"kind": "character", "src": "新角色", "target": "新角色译名"}],
        root=project_root,
    )
    candidate = list_staging(root=project_root)["items"][0]
    saved = _post(
        base,
        "/api/staging/save",
        {"updates": [{"id": candidate["id"], "status": "approved", "target": "定稿译名"}]},
    )
    assert saved["ok"] is True
    assert saved["updated"] == 1
    published = _post(base, "/api/staging/publish", {"bump": "patch"})
    assert published["ok"] is True
    assert published["added_characters"] == 1
    _, body, _ = _get(base, "/api/state")
    state = json.loads(body)
    assert any(item["canonical"] == "新角色" for item in state["release"]["characters"])
    assert state["staging"]["candidates"] == []


def test_translation_save_endpoint(running_server, project_root: Path) -> None:
    _, base = running_server
    result = _post(
        base,
        "/api/translation/save",
        {
            "doc_name": "ui_doc",
            "scene": "story",
            "source_file": "ui_doc.txt",
            "mode": "append",
            "units": [
                {"unit_id": "u1", "source": "ボム", "translation": "炸弹"},
            ],
        },
    )
    assert result["ok"] is True
    assert result["unit_count"] == 1
    assert result["qa_summary"]["qa_pass_rate"] == 100.0
    _, body, _ = _get(base, "/api/state")
    state = json.loads(body)
    assert state["translations"]["documents"][0]["doc_name"] == "ui_doc"
    assert (project_root / "output" / "translations" / "ui_doc.json").is_file()


def test_bad_endpoint_returns_json_404(running_server) -> None:
    _, base = running_server
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(base, "/api/nope")
    assert exc.value.code == 404
    assert json.loads(exc.value.read())["ok"] is False