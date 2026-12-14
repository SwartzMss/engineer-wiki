import base64

import pytest
import yaml
from fastapi.testclient import TestClient

from engineer_wiki_web.main import app
import engineer_wiki_web.reader as reader_module
from engineer_wiki_web.authorization import AuthorizationStore, Principal
from engineer_wiki_web.local_auth import LocalAuthStore
from engineer_wiki_web.run_store import RunStore


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADUlEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)


def _write(root, relative, content):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _client(tmp_path, monkeypatch):
    import engineer_wiki_web.settings as settings_module

    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    _write(tmp_path, "config.yaml", yaml.safe_dump({
        "schema_version": 1,
        "workspace_root": ".",
        "knowledge_bases": [{
            "knowledge_base_id": "demo",
            "display_name": "Demo Wiki",
            "path": "knowledge/demo",
        }],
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
        Principal.from_user(user), user["user_id"], "demo", "reader",
        "Asset reader integration tests",
    )
    return client


def _page(client):
    base = "/api/v1/knowledge-bases/demo"
    snapshot = client.get(base + "/snapshot").json()
    page = next(item for item in snapshot["pages"] if item["path"] == "docs/index.md")
    return base, snapshot, page


def test_asset_endpoint_serves_only_a_local_raster_asset_for_the_current_page_snapshot(tmp_path, monkeypatch):
    wiki = tmp_path / "knowledge/demo"
    _write(wiki, "docs/index.md", "# Guide\n\n![Diagram](../assets/diagram.png)")
    _write(wiki, "assets/diagram.png", PNG)
    client = _client(tmp_path, monkeypatch)
    base, snapshot, page = _page(client)

    response = client.get(base + "/assets", params={
        "page_id": page["page_id"],
        "path": "../assets/diagram.png",
        "snapshot_id": snapshot["snapshot_id"],
    })

    assert response.status_code == 200
    assert response.content == PNG
    assert response.headers["content-type"] == "image/png"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["cross-origin-resource-policy"] == "same-origin"


def test_asset_endpoint_supports_wiki_root_relative_paths(tmp_path, monkeypatch):
    wiki = tmp_path / "knowledge/demo"
    _write(wiki, "docs/index.md", "# Guide")
    _write(wiki, "assets/logo.png", PNG)
    client = _client(tmp_path, monkeypatch)
    base, snapshot, page = _page(client)

    response = client.get(base + "/assets", params={
        "page_id": page["page_id"], "path": "assets/logo.png",
        "root_relative": "true", "snapshot_id": snapshot["snapshot_id"],
    })
    assert response.status_code == 200
    assert response.content == PNG


def test_asset_endpoint_rejects_stale_snapshot_and_path_traversal(tmp_path, monkeypatch):
    wiki = tmp_path / "knowledge/demo"
    _write(wiki, "docs/index.md", "# Guide")
    _write(wiki, "private.png", PNG)
    client = _client(tmp_path, monkeypatch)
    base, snapshot, page = _page(client)

    stale = client.get(base + "/assets", params={
        "page_id": page["page_id"], "path": "../private.png", "snapshot_id": "old-snapshot",
    })
    traversal = client.get(base + "/assets", params={
        "page_id": page["page_id"], "path": "../../private.png",
        "snapshot_id": snapshot["snapshot_id"],
    })

    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "snapshot_changed"
    assert traversal.status_code == 422
    assert traversal.json()["detail"]["code"] == "invalid_asset_path"


def test_asset_endpoint_rejects_svg_hidden_paths_and_unknown_pages(tmp_path, monkeypatch):
    wiki = tmp_path / "knowledge/demo"
    _write(wiki, "index.md", "# Guide")
    _write(wiki, "assets/.private/secret.png", PNG)
    client = _client(tmp_path, monkeypatch)
    base = "/api/v1/knowledge-bases/demo"
    snapshot = client.get(base + "/snapshot").json()
    page = snapshot["pages"][0]

    svg = client.get(base + "/assets", params={
        "page_id": page["page_id"], "path": "diagram.svg", "snapshot_id": snapshot["snapshot_id"],
    })
    hidden = client.get(base + "/assets", params={
        "page_id": page["page_id"], "path": "assets/.private/secret.png",
        "snapshot_id": snapshot["snapshot_id"],
    })
    unknown = client.get(base + "/assets", params={
        "page_id": "page-" + "0" * 64, "path": "diagram.png",
        "snapshot_id": snapshot["snapshot_id"],
    })

    assert svg.status_code == 415
    assert svg.json()["detail"]["code"] == "unsupported_asset_type"
    assert hidden.status_code == 422
    assert hidden.json()["detail"]["code"] == "invalid_asset_path"
    assert unknown.status_code == 404


def test_asset_endpoint_rejects_symlinks_and_oversized_files(tmp_path, monkeypatch):
    wiki = tmp_path / "knowledge/demo"
    _write(wiki, "docs/index.md", "# Guide")
    outside = _write(tmp_path, "outside.png", PNG)
    link = wiki / "linked.png"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlink unavailable on host")
    client = _client(tmp_path, monkeypatch)
    base, snapshot, page = _page(client)

    linked = client.get(base + "/assets", params={
        "page_id": page["page_id"], "path": "../linked.png", "snapshot_id": snapshot["snapshot_id"],
    })
    assert linked.status_code == 404

    _write(wiki, "large.png", b"x" * 9)
    monkeypatch.setattr(reader_module, "MAX_ASSET_BYTES", 8)
    large = client.get(base + "/assets", params={
        "page_id": page["page_id"], "path": "../large.png", "snapshot_id": snapshot["snapshot_id"],
    })
    assert large.status_code == 413
    assert large.json()["detail"]["code"] == "asset_too_large"
