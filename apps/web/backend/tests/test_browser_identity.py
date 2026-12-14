import hashlib
import sqlite3

import pytest
from fastapi.testclient import TestClient

from engineer_wiki_web.authorization import AuthorizationStore, Principal
from engineer_wiki_web.local_auth import LocalAuthStore
from engineer_wiki_web.main import app
from engineer_wiki_web.run_models import DeepQueryRunCreateRequest
from engineer_wiki_web.run_store import RunNotFound, RunStateConflict, RunStore
from test_api import _prepare_run_api, _query_run_payload, _csrf_headers


def _other(tmp_path, admin_client):
    store = RunStore.for_workspace(tmp_path)
    admin_user = admin_client.get("/api/v1/auth/session").json()["user"]
    user = LocalAuthStore(store).create_user(
        "wiki.reader", "another correct horse battery staple",
    )
    AuthorizationStore(store).grant_role(
        Principal.from_user(admin_user), user["user_id"], "demo", "reader",
        "Second account reader access",
    )
    client = TestClient(app, base_url="https://testserver")
    response = client.post(
        "/api/v1/auth/login",
        headers={"Origin": "https://testserver"},
        json={"username": "wiki.reader", "password": "another correct horse battery staple"},
    )
    assert response.status_code == 200
    client.headers.update(_csrf_headers(client))
    return client, user


def test_authenticated_principal_and_query_isolation(tmp_path, monkeypatch):
    a = _prepare_run_api(tmp_path, monkeypatch)
    b, user_b = _other(tmp_path, a)
    base = "/api/v1/knowledge-bases/demo"
    user_a = a.get("/api/v1/auth/session").json()["user"]
    token_a = a.cookies.get("__Host-ewauth")
    token_b = b.cookies.get("__Host-ewauth")
    assert token_a and token_b and token_a != token_b

    cookie = a.cookies.get("__Host-ewauth")
    csrf_cookie = a.cookies.get("__Host-ewauth-csrf")
    assert cookie and csrf_cookie
    set_cookie = a.post(
        "/api/v1/auth/logout",
        headers=_csrf_headers(a),
    ).headers.get("set-cookie", "").lower()
    assert "httponly" in set_cookie and "secure" in set_cookie
    # Re-authenticate after the logout cookie-policy check.
    login = a.post(
        "/api/v1/auth/login",
        headers={"Origin": "https://testserver"},
        json={"username": user_a["username"], "password": "correct horse battery staple"},
    )
    assert login.status_code == 200
    a.headers.update(_csrf_headers(a))

    payload = _query_run_payload(a, "same-key")
    created = a.post("/api/v1/runs", json=payload, headers=_csrf_headers(a))
    assert created.status_code == 202
    run = created.json()
    rid = run["run_id"]
    cid = payload["input"]["chat_id"]

    assert a.get(base + "/chats").json()["chats"][0]["chat_id"] == cid
    assert b.get(base + "/chats").json()["chats"] == []
    assert b.get("/api/v1/chats/" + cid).status_code == 404
    assert b.get("/api/v1/runs/" + rid).status_code == 404
    assert b.get("/api/v1/runs/" + rid + "/events").status_code == 404
    assert b.get("/api/v1/runs/" + rid + "/evidence/" + "a" * 64).status_code == 404
    assert b.post("/api/v1/runs/" + rid + "/cancel", headers=_csrf_headers(b)).status_code == 404
    assert b.post("/api/v1/runs", json=payload, headers=_csrf_headers(b)).status_code == 404

    other_payload = _query_run_payload(b, "same-key")
    other = b.post("/api/v1/runs", json=other_payload, headers=_csrf_headers(b))
    assert other.status_code == 202 and other.json()["run_id"] != rid
    assert a.post("/api/v1/runs", json=payload, headers=_csrf_headers(a)).json()["run_id"] == rid
    assert a.get("/api/v1/runs/" + rid).json()["execution_status"] == "queued"
    assert a.get("/api/v1/runs/" + rid).headers["cache-control"] == "no-store"

    assert a.post(
        "/api/v1/runs/" + rid + "/cancel",
        headers={**_csrf_headers(a), "Origin": "https://evil.example"},
    ).status_code == 403
    assert a.post("/api/v1/runs/" + rid + "/cancel", headers=_csrf_headers(a)).status_code == 200

    db = RunStore.for_workspace(tmp_path).database_path
    with sqlite3.connect(db) as conn:
        hashes = {row[0] for row in conn.execute("SELECT token_hash FROM auth_sessions")}
    assert token_a not in hashes
    assert hashlib.sha256(token_a.encode()).hexdigest() in hashes

    anonymous = TestClient(app, base_url="https://testserver")
    assert anonymous.get(base + "/chats").status_code == 401
    anonymous.cookies.set("__Host-ewid", "x" * 43)
    assert anonymous.get(base + "/chats").status_code == 401
    assert anonymous.get("/api/v1/session").status_code == 200
    assert anonymous.get(base + "/chats").status_code == 401
    assert user_b["user_id"] != user_a["user_id"]


def test_deepquery_owner_chain_and_legacy_invisibility(tmp_path, monkeypatch):
    a = _prepare_run_api(tmp_path, monkeypatch)
    b, _ = _other(tmp_path, a)
    base = "/api/v1/knowledge-bases/demo"
    store = RunStore.for_workspace(tmp_path)
    owner_a = a.get("/api/v1/auth/principal").json()["principal"]["principal_id"]
    owner_b = b.get("/api/v1/auth/principal").json()["principal"]["principal_id"]
    assert owner_a != owner_b

    snap = a.get(base + "/snapshot").json()["snapshot_id"]
    store.create_chat("demo", snap, owner_id=owner_a)
    assert a.get(base + "/chats").json()["chats"]
    assert b.get(base + "/chats").json()["chats"] == []

    def req(key, parent=None):
        return DeepQueryRunCreateRequest.model_validate({
            "contract_version": "1", "idempotency_key": key,
            "knowledge_base_id": "demo", "operation": "deepquery",
            "input": {
                "question": "private investigation", "snapshot_id": snap,
                **({"parent_run_id": parent} if parent else {}),
            },
        })

    run_a, _ = store.create_deepquery_run(req("same"), {}, owner_id=owner_a)
    run_id = run_a["run_id"]
    run_b, _ = store.create_deepquery_run(req("same"), {}, owner_id=owner_b)
    assert run_b["run_id"] != run_id
    store.create_deepquery_run(req("legacy"), {})

    assert len(a.get(base + "/deepquery-sessions").json()["sessions"]) == 1
    assert len(b.get(base + "/deepquery-sessions").json()["sessions"]) == 1
    assert b.get(base + "/deepquery-sessions/" + run_id).status_code == 404
    assert b.get("/api/v1/runs/" + run_id + "/events").status_code == 404
    assert a.get(base + "/deepquery-sessions/" + run_id).status_code == 200

    with pytest.raises(RunNotFound):
        store.create_deepquery_run(req("cross-owner", run_id), {}, owner_id=owner_b)
    with pytest.raises(RunStateConflict, match="已完成"):
        store.get_deepquery_parent_context(
            run_id, "demo", snap, owner_id=owner_a,
        )
    with pytest.raises(RunNotFound):
        store.get_deepquery_parent_context(
            run_id, "demo", snap, owner_id=owner_b,
        )
