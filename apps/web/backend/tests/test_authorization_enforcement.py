from __future__ import annotations

import pytest
import yaml
from fastapi.testclient import TestClient

from engineer_wiki_web.authorization import AuthorizationStore, Principal
from engineer_wiki_web.deepquery_worker import DeepQueryWorker, QueryFailure
from engineer_wiki_web.local_auth import LocalAuthStore
from engineer_wiki_web.main import app
from engineer_wiki_web.run_models import DeepQueryRunCreateRequest
from engineer_wiki_web.run_store import RunStore
from engineer_wiki_web.settings import Settings


def _workspace(tmp_path, monkeypatch):
    import engineer_wiki_web.settings as settings_module

    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    (tmp_path / "knowledge/wiki").mkdir(parents=True)
    (tmp_path / "raw/private").mkdir(parents=True)
    (tmp_path / "knowledge/wiki/index.md").write_text("# Demo Wiki\n", encoding="utf-8")
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({
        "schema_version": 1,
        "workspace_root": ".",
        "knowledge_bases": [{
            "knowledge_base_id": "demo",
            "display_name": "Demo Wiki",
            "path": "knowledge/wiki",
            "raw_sources": [{
                "id": "private-source",
                "adapter": "filesystem",
                "location": "raw/private",
            }],
        }],
    }), encoding="utf-8")
    store = RunStore.for_workspace(tmp_path)
    auth = LocalAuthStore(store)
    admin = auth.create_initial_admin("wiki.admin", "correct horse battery staple")
    admin_principal = Principal.from_user(admin)
    alice = auth.create_user(
        "wiki.alice", "alice password phrase", actor_principal_id=admin_principal.principal_id,
        reason="Create first reader",
    )
    bob = auth.create_user(
        "wiki.bob", "bob password phrase", actor_principal_id=admin_principal.principal_id,
        reason="Create second reader",
    )
    outsider = auth.create_user(
        "wiki.outsider", "outsider password phrase",
        actor_principal_id=admin_principal.principal_id, reason="Create unassigned user",
    )
    acl = AuthorizationStore(store)
    acl.grant_role(admin_principal, alice["user_id"], "demo", "reader", "Read Wiki")
    acl.grant_role(admin_principal, bob["user_id"], "demo", "reader", "Read Wiki")
    acl.grant_raw_read(
        admin_principal, alice["user_id"], "demo", "private-source", "Approved Raw access"
    )
    return store, auth, admin, alice, bob, outsider


def _login(client: TestClient, username: str, password: str):
    response = client.post(
        "/api/v1/auth/login",
        headers={"Origin": "https://testserver"},
        json={"username": username, "password": password},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["authenticated"] is True
    assert body["setup_required"] is False
    return body


def test_kb_read_surfaces_require_role_and_raw_paths_are_redacted(tmp_path, monkeypatch):
    import engineer_wiki_web.main as main_module
    import engineer_wiki_web.deepquery as deepquery_module

    store, _, admin, alice, bob, outsider = _workspace(tmp_path, monkeypatch)
    monkeypatch.setattr(main_module, "read_snapshot", lambda kb, root: {
        "knowledge_base_id": "demo", "display_name": "Demo Wiki",
        "snapshot_id": "a" * 64, "page_count": 1, "hidden_page_count": 0,
        "warning_count": 0, "pages": [], "warnings": [],
    })
    monkeypatch.setattr(main_module, "load_snapshot_data", lambda *args, **kwargs: {
        "knowledge_base_id": "demo", "snapshot_id": "a" * 64,
        "page_details": {"index": {
            "page_id": "index", "title": "Demo Wiki", "path": "index.md",
            "markdown": "# Demo Wiki",
        }},
    })
    monkeypatch.setattr(main_module, "read_page", lambda *args, **kwargs: {
        "knowledge_base_id": "demo", "snapshot_id": "a" * 64,
        "page_id": "index", "title": "Demo Wiki", "path": "index.md",
        "markdown": "# Demo Wiki",
    })
    monkeypatch.setattr(main_module, "search_snapshot", lambda *args, **kwargs: {
        "knowledge_base_id": "demo", "snapshot_id": "a" * 64,
        "query": "demo", "total": 0, "limit": 20, "offset": 0, "results": [],
    })
    monkeypatch.setattr(main_module, "build_graph", lambda *args, **kwargs: {
        "knowledge_base_id": "demo", "snapshot_id": "a" * 64,
        "nodes": [], "edges": [], "warnings": [], "truncated": False,
        "truncation_reasons": [], "total_pages": 0, "indexed_edge_count": 0,
    })
    monkeypatch.setattr(main_module, "read_asset", lambda *args, **kwargs: (b"image", "image/png"))
    monkeypatch.setattr(
        deepquery_module, "discover_skills",
        lambda: {"skills": [{"name": "wiki-deepquery", "status": "available"}]},
    )

    anonymous = TestClient(app, base_url="https://testserver")
    assert anonymous.get("/api/v1/knowledge-bases/demo/snapshot").status_code == 401

    admin_client = TestClient(app, base_url="https://testserver")
    _login(admin_client, "wiki.admin", "correct horse battery staple")
    alice_client = TestClient(app, base_url="https://testserver")
    _login(alice_client, "wiki.alice", "alice password phrase")
    bob_client = TestClient(app, base_url="https://testserver")
    _login(bob_client, "wiki.bob", "bob password phrase")
    outsider_client = TestClient(app, base_url="https://testserver")
    _login(outsider_client, "wiki.outsider", "outsider password phrase")

    alice_catalog = alice_client.get("/api/v1/knowledge-bases").json()
    bob_catalog = bob_client.get("/api/v1/knowledge-bases").json()
    admin_catalog = admin_client.get("/api/v1/knowledge-bases").json()
    outsider_catalog = outsider_client.get("/api/v1/knowledge-bases").json()
    assert [item["knowledge_base_id"] for item in alice_catalog["knowledge_bases"]] == ["demo"]
    assert alice_catalog["knowledge_bases"][0]["raw_sources"][0]["location"] == "raw/private"
    assert bob_catalog["knowledge_bases"][0]["raw_sources"][0]["location"] is None
    assert admin_catalog["knowledge_bases"][0]["raw_sources"][0]["location"] is None
    assert outsider_catalog["knowledge_bases"] == []

    for path in (
        "/snapshot",
        "/search?q=demo",
        "/graph",
        "/pages/index",
        "/assets?page_id=index&path=diagram.png&snapshot_id=" + "a" * 64,
    ):
        assert alice_client.get("/api/v1/knowledge-bases/demo" + path).status_code == 200
        assert bob_client.get("/api/v1/knowledge-bases/demo" + path).status_code == 200
        assert outsider_client.get("/api/v1/knowledge-bases/demo" + path).status_code == 403

    alice_status = alice_client.get("/api/v1/knowledge-bases/demo/deepquery-status").json()
    bob_status = bob_client.get("/api/v1/knowledge-bases/demo/deepquery-status").json()
    assert [source["id"] for source in alice_status["raw_sources"]] == ["private-source"]
    assert bob_status["raw_sources"] == []

    # A KB reader may see the same Wiki but cannot enumerate another account's chats.
    snapshot_id = "a" * 64
    chat = alice_client.post(
        "/api/v1/knowledge-bases/demo/chats", json={"snapshot_id": snapshot_id}
    )
    assert chat.status_code == 201
    assert bob_client.get("/api/v1/chats/" + chat.json()["chat_id"]).status_code == 404


def test_deepquery_requires_raw_grant_and_run_is_bound_to_account_owner(tmp_path, monkeypatch):
    import engineer_wiki_web.main as main_module
    import engineer_wiki_web.deepquery as deepquery_module

    store, _, admin, alice, bob, _ = _workspace(tmp_path, monkeypatch)
    monkeypatch.setattr(main_module, "load_snapshot_data", lambda *args, **kwargs: {
        "knowledge_base_id": "demo", "snapshot_id": "a" * 64,
        "page_details": {"index": {
            "page_id": "index", "title": "Demo Wiki", "path": "index.md",
            "markdown": "# Demo Wiki",
        }},
    })
    monkeypatch.setattr(
        deepquery_module, "discover_skills",
        lambda: {"skills": [{"name": "wiki-deepquery", "status": "available"}]},
    )
    alice_client = TestClient(app, base_url="https://testserver")
    _login(alice_client, "wiki.alice", "alice password phrase")
    bob_client = TestClient(app, base_url="https://testserver")
    _login(bob_client, "wiki.bob", "bob password phrase")

    payload = {
        "contract_version": "1",
        "idempotency_key": "deepquery-account-001",
        "knowledge_base_id": "demo",
        "operation": "deepquery",
        "input": {"question": "Inspect the private source", "snapshot_id": "a" * 64},
    }
    denied = bob_client.post("/api/v1/runs", json=payload)
    assert denied.status_code == 409
    assert denied.json()["detail"]["code"] == "DEEPQUERY_NOT_READY"

    created = alice_client.post("/api/v1/runs", json=payload)
    assert created.status_code == 202
    run_id = created.json()["run_id"]
    assert store.get_run_owner_id(run_id) == alice["user_id"]
    assert bob_client.get("/api/v1/runs/" + run_id).status_code == 404

    acl = AuthorizationStore(store)
    alice_principal = acl.principal_for_user_id(alice["user_id"])
    bob_principal = acl.principal_for_user_id(bob["user_id"])
    kb = main_module._load_reader_knowledge_base("demo")[1]
    assert [source.id for source in acl.authorized_raw_sources(alice_principal, kb)] == ["private-source"]
    assert acl.authorized_raw_sources(bob_principal, kb) == []

    worker = object.__new__(DeepQueryWorker)
    worker.settings = Settings.from_project()
    worker.root = tmp_path
    worker.store = store
    authorized = worker.verify_authorization(kb, run_id)
    assert [source.id for source in authorized.raw_sources] == ["private-source"]

    bob_run_request = DeepQueryRunCreateRequest.model_validate({
        "contract_version": "1", "idempotency_key": "deepquery-bob-worker",
        "knowledge_base_id": "demo", "operation": "deepquery",
        "input": {"question": "Inspect private source", "snapshot_id": "a" * 64},
    })
    bob_owner = store.ensure_account_owner(bob["user_id"])
    bob_run, _ = store.create_deepquery_run(
        bob_run_request, config_snapshot=kb.model_dump(mode="json"), owner_id=bob_owner,
    )
    with pytest.raises(QueryFailure):
        worker.verify_authorization(kb, bob_run["run_id"])

    acl.revoke_raw_read(
        Principal.from_user(admin), alice["user_id"], "demo", "private-source",
        "Grant revoked for test",
    )
    with pytest.raises(QueryFailure):
        worker.require_raw_source_access(kb, run_id, "private-source")


def test_system_admin_user_management_api_creates_and_disables_users(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    admin_client = TestClient(app, base_url="https://testserver")
    session = _login(admin_client, "wiki.admin", "correct horse battery staple")
    csrf = session["csrf_token"]
    headers = {"Origin": "https://testserver", "X-CSRF-Token": csrf}

    created = admin_client.post(
        "/api/v1/admin/users",
        headers=headers,
        json={
            "username": "wiki.new",
            "password": "new user password phrase",
            "display_name": "New User",
            "reason": "Add new engineer",
        },
    )
    assert created.status_code == 201
    user = created.json()["user"]
    assert user["username"] == "wiki.new"
    assert "password_hash" not in user
    listed = admin_client.get("/api/v1/admin/users")
    assert listed.status_code == 200
    assert any(item["user_id"] == user["user_id"] for item in listed.json()["users"])

    disabled = admin_client.patch(
        "/api/v1/admin/users/" + user["user_id"],
        headers=headers,
        json={"enabled": False, "reason": "Access no longer required"},
    )
    assert disabled.status_code == 200
    assert disabled.json()["user"]["enabled"] is False
