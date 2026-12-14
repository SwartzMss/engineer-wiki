from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from engineer_wiki_web.main import app
from engineer_wiki_web.models import KnowledgeBase, KnowledgeBaseConfig
from engineer_wiki_web.reader import ReaderError, load_snapshot_data, read_page
from engineer_wiki_web.validation import validate_knowledge_base
from engineer_wiki_web.authorization import AuthorizationStore, Principal
from engineer_wiki_web.local_auth import LocalAuthStore
from engineer_wiki_web.run_store import RunStore


def _kb():
    return KnowledgeBase(knowledge_base_id="demo", display_name="Demo Wiki", path="knowledge/demo")


def _write(root: Path, relative: str, text: str):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _client(tmp_path, monkeypatch):
    import engineer_wiki_web.settings as settings_module

    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    _write(tmp_path, "config.yaml", yaml.safe_dump({
        "schema_version": 1,
        "workspace_root": ".",
        "knowledge_bases": [_kb().model_dump()],
    }))
    store = RunStore.for_workspace(tmp_path)
    user = LocalAuthStore(store).create_initial_admin(
        "wiki.admin", "correct horse battery staple",
    )
    client = TestClient(app, base_url="https://testserver")
    login = client.post(
        "/api/v1/auth/login",
        headers={"Origin": "https://testserver"},
        json={"username": "wiki.admin", "password": "correct horse battery staple"},
    )
    assert login.status_code == 200
    client.headers.update({
        "Origin": "https://testserver",
        "X-CSRF-Token": client.cookies.get("__Host-ewauth-csrf"),
    })
    AuthorizationStore(store).grant_role(
        Principal.from_user(user), user["user_id"], "demo", "admin",
        "Directory reader integration tests",
    )
    return client


def test_directory_reader_search_and_page_graph_share_markdown_snapshot(tmp_path, monkeypatch):
    root = tmp_path / _kb().path
    _write(root, "index.md", "# Overview\n\n[Module](modules/core.md)\n")
    _write(root, "modules/core.md", "# Core\n\n启动流程 startup\n")
    client = _client(tmp_path, monkeypatch)
    catalog = client.get("/api/v1/knowledge-bases").json()
    assert catalog["config_status"] == "loaded"
    assert catalog["knowledge_bases"][0]["validation"]["status"] == "ready"
    base = "/api/v1/knowledge-bases/demo"

    snapshot_response = client.get(base + "/snapshot")
    assert snapshot_response.status_code == 200
    snapshot = snapshot_response.json()
    assert snapshot["page_count"] == 2
    assert "knowledge_summary" not in snapshot
    assert "page_details" not in snapshot
    index, core = snapshot["pages"]
    assert set(index) == {"page_id", "title", "path"}
    assert index["path"] == "index.md"
    assert core["path"] == "modules/core.md"

    page = client.get(base + "/pages/" + core["page_id"]).json()
    assert "启动流程 startup" in page["markdown"]
    assert page["snapshot_id"] == snapshot["snapshot_id"]

    result = client.get(base + "/search", params={
        "q": "startup", "snapshot_id": snapshot["snapshot_id"],
    })
    assert result.status_code == 200
    assert result.json()["results"][0]["page_id"] == core["page_id"]
    assert result.json()["results"][0]["matched_fields"] == ["body"]

    graph = client.get(base + "/graph", params={
        "page_id": index["page_id"], "snapshot_id": snapshot["snapshot_id"],
    })
    assert graph.status_code == 200
    assert graph.json()["edges"][0]["target_page_id"] == core["page_id"]
    assert set(graph.json()["nodes"][0]) == {"page_id", "title", "path"}

    assert not (root / ".git").exists()
    assert not (tmp_path / "runtime/workspaces").exists()
    _write(root, "modules/core.md", "# Core\n\nnew content")
    newer = client.get(base + "/snapshot").json()
    assert newer["snapshot_id"] != snapshot["snapshot_id"]
    assert newer["pages"][1]["page_id"] == core["page_id"]
    assert client.get(base + "/search", params={
        "q": "startup", "snapshot_id": snapshot["snapshot_id"],
    }).status_code == 409


def test_reader_uses_markdown_without_frontmatter_and_skips_internal_paths(tmp_path):
    root = tmp_path / _kb().path
    _write(root, "index.md", "# Wiki Home\n")
    _write(root, "modules/core.md", "# Core Module\n\nBody")
    _write(root, "_meta/old-claims.md", "# Old metadata")
    _write(root, ".private/hidden.md", "# Hidden")
    _write(root, "AGENTS.md", "# Instructions")
    _write(root, "log.md", "# Producer log")
    snapshot = load_snapshot_data(_kb(), tmp_path)

    assert snapshot["page_count"] == 2
    assert [page["path"] for page in snapshot["pages"]] == ["index.md", "modules/core.md"]
    assert snapshot["pages"][0]["title"] == "Wiki Home"
    assert snapshot["pages"][1]["title"] == "Core Module"
    assert "knowledge_summary" not in snapshot


def test_page_id_is_stable_for_same_path_and_changes_when_page_moves(tmp_path):
    root = tmp_path / _kb().path
    path = _write(root, "index.md", "# Original")
    first = load_snapshot_data(_kb(), tmp_path)
    page_id = first["pages"][0]["page_id"]
    path.write_text("# Updated", encoding="utf-8")
    second = load_snapshot_data(_kb(), tmp_path)
    assert second["pages"][0]["page_id"] == page_id
    path.rename(root / "renamed.md")
    third = load_snapshot_data(_kb(), tmp_path)
    assert third["pages"][0]["page_id"] != page_id


def test_symlink_files_and_directories_are_not_read(tmp_path):
    root = tmp_path / _kb().path
    _write(root, "index.md", "# Visible")
    outside = _write(tmp_path, "outside/private.md", "private")
    try:
        (root / "link.md").symlink_to(outside)
        (root / "linked").symlink_to(outside.parent, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink unavailable on host")
    snapshot = load_snapshot_data(_kb(), tmp_path)
    assert [page["path"] for page in snapshot["pages"]] == ["index.md"]
    assert snapshot["warning_count"] == 2


def test_directory_config_rejects_legacy_fields_and_bad_paths(tmp_path):
    assert validate_knowledge_base(_kb(), tmp_path).status == "attention"
    for invalid in ("../outside", "/etc", "C:\\outside"):
        with pytest.raises(ValidationError):
            KnowledgeBase(knowledge_base_id="demo", display_name="Demo", path=invalid)
    with pytest.raises(ValidationError):
        KnowledgeBaseConfig.model_validate({
            "schema_version": 1,
            "knowledge_bases": [{**_kb().model_dump(), "sources": []}],
        })


def test_directory_query_accepts_acp_run(tmp_path, monkeypatch):
    _write(tmp_path / _kb().path, "index.md", "# Wiki")
    client = _client(tmp_path, monkeypatch)
    base = "/api/v1/knowledge-bases/demo"
    snapshot_id = client.get(base + "/snapshot").json()["snapshot_id"]
    chat = client.post(base + "/chats", json={"snapshot_id": snapshot_id}).json()
    response = client.post("/api/v1/runs", json={
        "contract_version": "1",
        "idempotency_key": "directory-test",
        "knowledge_base_id": "demo",
        "operation": "query",
        "input": {"question": "test", "snapshot_id": snapshot_id, "chat_id": chat["chat_id"]},
    })
    assert response.status_code == 202
    assert response.json()["execution_status"] == "queued"
    assert response.json()["query_result"] is None
    assert (tmp_path / "runtime/state/runs.sqlite3").exists()
    assert not (tmp_path / "runtime/workspaces").exists()


def test_cache_reuses_unchanged_files_and_invalidates_changed_files(tmp_path, monkeypatch):
    import engineer_wiki_web.reader as reader

    root = tmp_path / _kb().path
    first = _write(root, "index.md", "# Overview")
    second = _write(root, "modules/core.md", "# Core")
    calls = []
    real_read = reader._read_page

    def counted(root, path, info):
        calls.append(path)
        return real_read(root, path, info)

    monkeypatch.setattr(reader, "_read_page", counted)
    monkeypatch.setattr(reader, "_PAGE_CACHE", reader._PageCache())
    a = reader.load_snapshot_data(_kb(), tmp_path)
    assert set(calls) == {first, second}
    calls.clear()
    b = reader.load_snapshot_data(_kb(), tmp_path)
    assert a == b
    assert not calls
    reader.read_page(_kb(), tmp_path, a["pages"][0]["page_id"])
    assert not calls
    second.write_text("# Changed core", encoding="utf-8")
    c = reader.load_snapshot_data(_kb(), tmp_path)
    assert calls == [second]
    assert c["snapshot_id"] != a["snapshot_id"]
    calls.clear()
    third = _write(root, "other.md", "# Other")
    first.unlink()
    d = reader.load_snapshot_data(_kb(), tmp_path)
    assert calls == [third]
    assert d["snapshot_id"] != c["snapshot_id"]
    assert {page["path"] for page in d["pages"]} == {"modules/core.md", "other.md"}


def test_cache_results_are_isolated_and_force_read_bypasses_cache(tmp_path, monkeypatch):
    import engineer_wiki_web.reader as reader

    root = tmp_path / _kb().path
    path = _write(root, "index.md", "# Original")
    snapshot = reader.load_snapshot_data(_kb(), tmp_path)
    page_id = snapshot["pages"][0]["page_id"]
    snapshot["page_details"][page_id]["markdown"] = "modified by caller"
    assert reader.load_snapshot_data(_kb(), tmp_path)["page_details"][page_id]["markdown"] == "# Original"

    calls = []
    real_read = reader._read_page

    def counted(root, path, info):
        calls.append(path)
        return real_read(root, path, info)

    monkeypatch.setattr(reader, "_read_page", counted)
    fresh = reader.load_snapshot_data(_kb(), tmp_path, use_cache=False)
    assert calls == [path]
    assert fresh["snapshot_id"] == snapshot["snapshot_id"]


def test_invalid_utf8_is_hidden_and_warned_without_breaking_other_pages(tmp_path):
    root = tmp_path / _kb().path
    _write(root, "index.md", "# Visible")
    bad = root / "invalid.md"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(b"\xff\xfe")
    snapshot = load_snapshot_data(_kb(), tmp_path)
    assert snapshot["page_count"] == 1
    assert snapshot["hidden_page_count"] == 1
    assert snapshot["warning_count"] == 1


def test_cache_does_not_follow_replaced_symlink(tmp_path):
    root = tmp_path / _kb().path
    page = _write(root, "index.md", "# Visible")
    load_snapshot_data(_kb(), tmp_path)
    outside = _write(tmp_path, "private.md", "# Secret")
    page.unlink()
    try:
        page.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlink unavailable")
    snapshot = load_snapshot_data(_kb(), tmp_path)
    assert snapshot["page_count"] == 0
    assert snapshot["warning_count"] == 1
