import hashlib
import sqlite3

from fastapi.testclient import TestClient

from engineer_wiki_web.main import app
from engineer_wiki_web.run_store import RunStore
from test_api import _prepare_run_api, _query_run_payload
from test_auth_helpers import authenticated_client


def _other(workspace):
    return authenticated_client(workspace, username="wiki.reader2", raw_access=False)


def test_identity_and_query_isolation(tmp_path, monkeypatch):
    a = _prepare_run_api(tmp_path, monkeypatch)
    b = _other(tmp_path)
    base = "/api/v1/knowledge-bases/demo"
    assert a._test_principal.principal_id != b._test_principal.principal_id

    # The legacy browser identity is retained but is not an authorization Principal.
    token_response = a.get("/api/v1/session")
    token_a = a.cookies.get("__Host-ewid")
    cookie = token_response.headers["set-cookie"].lower()
    assert token_a and "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie
    assert a.get("/api/v1/session").status_code == 200

    payload = _query_run_payload(a, "same-key")
    run = a.post("/api/v1/runs", json=payload).json()
    rid = run["run_id"]
    cid = payload["input"]["chat_id"]
    assert a.get(base + "/chats").json()["chats"][0]["chat_id"] == cid
    assert b.get(base + "/chats").json()["chats"] == []
    assert b.get("/api/v1/chats/" + cid).status_code == 404
    assert b.get("/api/v1/runs/" + rid).status_code == 404
    assert b.get("/api/v1/runs/" + rid + "/events").status_code == 404
    assert b.get("/api/v1/runs/" + rid + "/evidence/" + "a" * 64).status_code == 404
    assert b.post("/api/v1/runs/" + rid + "/cancel").status_code == 404
    assert b.post("/api/v1/runs", json=payload).status_code == 404

    other = b.post("/api/v1/runs", json=_query_run_payload(b, "same-key"))
    assert other.status_code == 202 and other.json()["run_id"] != rid
    assert a.post("/api/v1/runs", json=payload).json()["run_id"] == rid
    assert a.get("/api/v1/runs/" + rid).json()["execution_status"] == "queued"
    assert a.post(
        "/api/v1/runs/" + rid + "/cancel",
        headers={"Origin": "https://evil.example"},
    ).status_code == 403
    assert a.post("/api/v1/runs/" + rid + "/cancel").status_code == 200

    # No raw credential in SQLite; the old browser identity is not used as Run owner.
    db = RunStore.for_workspace(tmp_path).database_path
    with sqlite3.connect(db) as conn:
        hashes = {row[0] for row in conn.execute("SELECT token_hash FROM browser_identities")}
        run_owner = conn.execute("SELECT owner_id FROM runs WHERE run_id=?", (rid,)).fetchone()[0]
    assert token_a not in hashes
    assert hashlib.sha256(token_a.encode()).hexdigest() in hashes
    assert run_owner == a._test_principal.principal_id

    anonymous = TestClient(app, base_url="https://testserver")
    assert anonymous.get("/api/v1/session").status_code == 401
    assert anonymous.get("/api/v1/knowledge-bases").status_code == 401
    assert anonymous.get(base + "/chats").status_code == 401
    anonymous.cookies.set("__Host-ewid", "x" * 43)
    assert anonymous.get(base + "/chats").status_code == 401


def test_deepquery_owner_chain_and_legacy_invisibility(tmp_path, monkeypatch):
    from engineer_wiki_web.run_models import DeepQueryRunCreateRequest
    from engineer_wiki_web.run_store import RunNotFound
    import engineer_wiki_web.main as main_module
    import pytest
    import yaml

    a = _prepare_run_api(tmp_path, monkeypatch)
    b = _other(tmp_path)
    base = "/api/v1/knowledge-bases/demo"
    store = RunStore.for_workspace(tmp_path)
    principal_a = a._test_principal.principal_id
    principal_b = b._test_principal.principal_id

    # DeepQuery history is only visible when the Run has a real, pinned Raw grant.
    config_path = tmp_path / "config.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    raw_dir = tmp_path / "raw/private"
    raw_dir.mkdir(parents=True, exist_ok=True)
    config["knowledge_bases"][0]["raw_sources"] = [{
        "id": "private-source",
        "adapter": "filesystem",
        "location": "raw/private",
    }]
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    _, kb = main_module._load_reader_knowledge_base("demo")
    raw_sources = [source.model_dump(mode="json") for source in kb.raw_sources]
    a._test_authorization.grant_raw_read(
        a._test_principal, a._test_user["user_id"], "demo",
        "private-source", "DeepQuery owner isolation fixture",
    )
    a._test_authorization.grant_raw_read(
        a._test_principal, b._test_user["user_id"], "demo",
        "private-source", "DeepQuery owner isolation fixture",
    )

    def config_snapshot(principal_id):
        return {
            "raw_sources": raw_sources,
            "_authorization": {
                "principal_id": principal_id,
                "raw_source_ids": ["private-source"],
            },
        }

    snap = a.get(base + "/snapshot").json()["snapshot_id"]

    def req(key, parent=None):
        return DeepQueryRunCreateRequest.model_validate({
            "contract_version": "1", "idempotency_key": key,
            "knowledge_base_id": "demo", "operation": "deepquery",
            "input": {"question": "private investigation", "snapshot_id": snap,
                      **({"parent_run_id": parent} if parent else {})},
        })

    run, _ = store.create_deepquery_run(
        req("same"), config_snapshot(principal_a), owner_id=principal_a
    )
    rid = run["run_id"]
    store.create_deepquery_run(
        req("same"), config_snapshot(principal_b), owner_id=principal_b
    )
    store.create_deepquery_run(req("legacy"), {"raw_sources": raw_sources})
    assert len(a.get(base + "/deepquery-sessions").json()["sessions"]) == 1
    assert len(b.get(base + "/deepquery-sessions").json()["sessions"]) == 1
    assert b.get(base + "/deepquery-sessions/" + rid).status_code == 404
    assert b.get("/api/v1/runs/" + rid + "/events").status_code == 404
    assert a.get(base + "/deepquery-sessions/" + rid).status_code == 200
    with pytest.raises(RunNotFound):
        store.create_deepquery_run(
            req("cross", rid), config_snapshot(principal_b), owner_id=principal_b
        )


def test_browser_token_expiry(tmp_path):
    store = RunStore(tmp_path / "runs.sqlite3")
    token = store.open_browser_identity(None)
    owner = store.browser_owner(token)
    assert owner
    with sqlite3.connect(store.database_path) as conn:
        conn.execute(
            "UPDATE browser_identities SET expires_at='2000-01-01T00:00:00.000Z' WHERE owner_id=?",
            (owner,),
        )
    assert store.browser_owner(token) is None
    replacement = store.open_browser_identity(token)
    assert replacement != token and store.browser_owner(replacement) != owner
