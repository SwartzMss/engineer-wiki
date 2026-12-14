from __future__ import annotations

import sqlite3
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from engineer_wiki_web.authorization import AuthorizationStore, Principal
from engineer_wiki_web.local_auth import LocalAuthStore
from engineer_wiki_web.main import app
from engineer_wiki_web.run_store import RunStore


def _login(username: str, password: str) -> TestClient:
    client = TestClient(app, base_url="https://testserver")
    response = client.post(
        "/api/v1/auth/login",
        headers={"Origin": "https://testserver"},
        json={"username": username, "password": password},
    )
    assert response.status_code == 200
    client.headers.update({
        "Origin": "https://testserver",
        "X-CSRF-Token": client.cookies.get("__Host-ewauth-csrf"),
    })
    return client


def _workspace(tmp_path, monkeypatch):
    import engineer_wiki_web.settings as settings_module

    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    wiki = tmp_path / "knowledge/wiki"
    wiki.mkdir(parents=True)
    (wiki / "index.md").write_text("# Shared Wiki\n\nVisible to both readers.", encoding="utf-8")
    raw = tmp_path / "raw/private"
    raw.mkdir(parents=True)
    (raw / "design.c").write_text("int private_design(void) { return 1; }\n", encoding="utf-8")
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({
        "schema_version": 1,
        "workspace_root": ".",
        "knowledge_bases": [{
            "knowledge_base_id": "demo",
            "display_name": "Demo",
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
    admin_user = auth.create_initial_admin("wiki.admin", "correct horse battery staple")
    reader_user = auth.create_user("wiki.reader", "another correct horse battery staple")
    admin = Principal.from_user(admin_user)
    reader = Principal.from_user(reader_user)
    acl = AuthorizationStore(store)
    acl.grant_role(admin, admin_user["user_id"], "demo", "reader", "Shared Wiki access")
    acl.grant_role(admin, reader_user["user_id"], "demo", "reader", "Shared Wiki access")
    acl.grant_raw_read(
        admin, admin_user["user_id"], "demo", "private-source", "Approved Raw access",
    )
    return store, admin_user, reader_user


def test_two_accounts_share_wiki_but_only_one_can_discover_or_run_raw(
    tmp_path, monkeypatch,
):
    import engineer_wiki_web.deepquery as deepquery_module

    store, admin_user, reader_user = _workspace(tmp_path, monkeypatch)
    monkeypatch.setattr(
        deepquery_module,
        "discover_skills",
        lambda: {"skills": [{"name": "wiki-deepquery", "status": "available"}]},
    )
    admin = _login("wiki.admin", "correct horse battery staple")
    reader = _login("wiki.reader", "another correct horse battery staple")
    base = "/api/v1/knowledge-bases/demo"

    admin_catalog = admin.get("/api/v1/knowledge-bases")
    reader_catalog = reader.get("/api/v1/knowledge-bases")
    assert admin_catalog.status_code == reader_catalog.status_code == 200
    assert len(admin_catalog.json()["knowledge_bases"]) == 1
    assert len(reader_catalog.json()["knowledge_bases"]) == 1
    assert admin.get(base + "/snapshot").status_code == 200
    assert reader.get(base + "/snapshot").status_code == 200

    admin_kb = admin.get(base).json()["knowledge_base"]
    reader_kb = reader.get(base).json()["knowledge_base"]
    assert [item["id"] for item in admin_kb["raw_sources"]] == ["private-source"]
    assert reader_kb["raw_sources"] == []

    admin_status = admin.get(base + "/deepquery-status").json()
    reader_status = reader.get(base + "/deepquery-status").json()
    assert [item["id"] for item in admin_status["raw_sources"]] == ["private-source"]
    assert reader_status["raw_sources"] == []
    assert "raw/private" not in str(reader_status)

    snapshot_id = admin.get(base + "/snapshot").json()["snapshot_id"]
    payload = {
        "contract_version": "1",
        "idempotency_key": "private-deepquery",
        "knowledge_base_id": "demo",
        "operation": "deepquery",
        "input": {"question": "分析私有设计", "snapshot_id": snapshot_id},
    }
    created = admin.post("/api/v1/runs", json=payload)
    assert created.status_code == 202
    run_id = created.json()["run_id"]
    denied = reader.post("/api/v1/runs", json={**payload, "idempotency_key": "reader-denied"})
    assert denied.status_code == 403
    assert denied.json()["detail"]["permission"] == "raw.read"

    assert admin.get("/api/v1/runs/" + run_id).status_code == 200
    assert reader.get("/api/v1/runs/" + run_id).status_code == 404
    assert reader.get("/api/v1/runs/" + run_id + "/evidence/" + "a" * 64).status_code == 404

    with sqlite3.connect(store.database_path) as connection:
        row = connection.execute(
            "SELECT owner_id,config_snapshot_json FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
    assert row[0] == admin_user["user_id"]
    import json
    auth_snapshot = json.loads(row[1])["_authorization"]
    assert auth_snapshot == {
        "principal_id": "principal_" + admin_user["user_id"].removeprefix("user_"),
        "raw_source_ids": ["private-source"],
    }
    assert reader_user["user_id"] not in row[1]


def test_admin_user_lifecycle_and_last_admin_protection(tmp_path, monkeypatch):
    import engineer_wiki_web.settings as settings_module

    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings_module, "DEFAULT_WORKSPACE_ROOT", Path("."))
    store = RunStore.for_workspace(tmp_path)
    auth = LocalAuthStore(store)
    auth.create_initial_admin("wiki.admin", "correct horse battery staple")
    admin = _login("wiki.admin", "correct horse battery staple")

    created = admin.post("/api/v1/admin/users", json={
        "username": "new.reader",
        "password": "initial password for user",
        "display_name": "New Reader",
    })
    assert created.status_code == 201
    user_id = created.json()["user"]["user_id"]
    assert created.json()["user"]["is_admin"] is False
    assert admin.get("/api/v1/admin/users").status_code == 200

    reader = _login("new.reader", "initial password for user")
    reset = admin.post(
        f"/api/v1/admin/users/{user_id}/password",
        json={"password": "replacement password"},
    )
    assert reset.status_code == 200
    assert reader.get("/api/v1/auth/principal").status_code == 401

    new_reader = _login("new.reader", "replacement password")
    disabled = admin.patch(
        f"/api/v1/admin/users/{user_id}", json={"enabled": False},
    )
    assert disabled.status_code == 200
    assert new_reader.get("/api/v1/auth/principal").status_code == 401

    last_admin = admin.patch(
        f"/api/v1/admin/users/{admin.get('/api/v1/auth/session').json()['user']['user_id']}",
        json={"enabled": False},
    )
    assert last_admin.status_code == 409


def test_completed_deepquery_and_evidence_are_hidden_after_raw_grant_revocation(
    tmp_path, monkeypatch,
):
    import json
    import engineer_wiki_web.deepquery as deepquery_module

    monkeypatch.setattr(
        deepquery_module,
        "discover_skills",
        lambda: {"skills": [{"name": "wiki-deepquery", "status": "available"}]},
    )
    store, admin_user, _reader_user = _workspace(tmp_path, monkeypatch)
    admin = _login("wiki.admin", "correct horse battery staple")
    snapshot_id = admin.get("/api/v1/knowledge-bases/demo/snapshot").json()["snapshot_id"]
    created = admin.post("/api/v1/runs", json={
        "contract_version": "1",
        "idempotency_key": "completed-private-result",
        "knowledge_base_id": "demo",
        "operation": "deepquery",
        "input": {"question": "private source question", "snapshot_id": snapshot_id},
    })
    assert created.status_code == 202
    run_id = created.json()["run_id"]
    evidence_id = "e" * 64
    query_result = {
        "answer": "private answer",
        "wiki_snapshot_id": snapshot_id,
        "raw_sources": [{"source_id": "private-source"}],
        "citations": [{
            "evidence_id": evidence_id,
            "source_id": "private-source",
            "verified": True,
            "preview_start": 1,
            "preview_lines": ["private excerpt"],
        }],
    }
    with sqlite3.connect(store.database_path) as connection:
        connection.execute(
            """UPDATE runs SET execution_status='completed',outcome='PASS',
               query_result_json=? WHERE run_id=?""",
            (json.dumps(query_result), run_id),
        )

    acl = AuthorizationStore(store)
    principal = Principal.from_user(admin_user)
    assert acl.revoke_raw_read(
        principal, admin_user["user_id"], "demo", "private-source",
        "Access revoked after result completion",
    )
    run_response = admin.get(f"/api/v1/runs/{run_id}")
    evidence_response = admin.get(f"/api/v1/runs/{run_id}/evidence/{evidence_id}")
    assert run_response.status_code == 403
    assert run_response.json()["detail"]["permission"] == "raw.read"
    assert evidence_response.status_code == 403
    assert evidence_response.json()["detail"]["permission"] == "raw.read"
