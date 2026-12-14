import pytest
from pathlib import Path
from fastapi.testclient import TestClient

from engineer_wiki_web.main import app


def _use_test_workspace(tmp_path, monkeypatch):
    import engineer_wiki_web.settings as settings_module

    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings_module, "DEFAULT_WORKSPACE_ROOT", Path("."))


def _csrf_headers(client):
    return {
        "Origin": "https://testserver",
        "X-CSRF-Token": client.cookies.get("__Host-ewauth-csrf"),
    }


def _authenticated_client(tmp_path, monkeypatch, *, raw_source_ids=()):
    from engineer_wiki_web.authorization import AuthorizationStore, Principal
    from engineer_wiki_web.local_auth import LocalAuthStore
    from engineer_wiki_web.run_store import RunStore

    _use_test_workspace(tmp_path, monkeypatch)
    store = RunStore.for_workspace(tmp_path)
    auth = LocalAuthStore(store)
    user = auth.create_initial_admin("wiki.admin", "correct horse battery staple")
    client = TestClient(app, base_url="https://testserver")
    login = client.post(
        "/api/v1/auth/login",
        headers={"Origin": "https://testserver"},
        json={"username": "wiki.admin", "password": "correct horse battery staple"},
    )
    assert login.status_code == 200
    client.headers.update(_csrf_headers(client))
    principal = Principal.from_user(user)
    acl = AuthorizationStore(store)
    acl.grant_role(
        principal, user["user_id"], "demo", "admin", "Automated API test setup",
    )
    for source_id in raw_source_ids:
        acl.grant_raw_read(
            principal, user["user_id"], "demo", source_id,
            "Automated API test Raw access",
        )
    return client


def test_health_endpoint():
    client = TestClient(app)
    response = client.get("/api/v1/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_skill_status_endpoint_reports_discovery_without_claiming_loaded(monkeypatch):
    import engineer_wiki_web.main as main_module

    expected = {
        "runtime": "trae-acp",
        "agent_load_state": "unknown",
        "skills": [{
            "name": "wiki-query",
            "status": "available",
            "installed": True,
            "scopes": ["trae-cn-global"],
            "fingerprint": "a" * 64,
            "description": "只在 Wiki 中查询",
            "message": "已发现有效 Skill 文件；Agent 是否已加载需在 ACP 执行时确认",
        }],
        "note": "仅检查文件。",
    }
    monkeypatch.setattr(main_module, "discover_skills", lambda: expected)

    response = TestClient(app).get("/api/v1/skills")

    assert response.status_code == 200
    assert response.json() == expected
    assert response.json()["agent_load_state"] == "unknown"


def test_missing_config_does_not_crash(tmp_path, monkeypatch):
    client = _authenticated_client(tmp_path, monkeypatch)

    response = client.get("/api/v1/knowledge-bases")
    body = response.json()

    assert response.status_code == 200
    assert body["config_status"] == "missing"
    assert body["knowledge_bases"] == []
    assert "config.yaml" in body["config_file"]


def test_invalid_config_is_reported_without_crashing(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text("schema_version: 99\nworkspace_root: .\nknowledge_bases: []\n", encoding="utf-8")
    client = _authenticated_client(tmp_path, monkeypatch)

    response = client.get("/api/v1/knowledge-bases")
    body = response.json()

    assert response.status_code == 200
    assert body["config_status"] == "invalid"
    assert body["knowledge_bases"] == []
    assert body["errors"]


def _write_search_config(tmp_path, monkeypatch):
    import yaml

    _use_test_workspace(tmp_path, monkeypatch)

    config_path = tmp_path / "config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "workspace_root": ".",
                "knowledge_bases": [
                    {
                        "knowledge_base_id": "demo",
                        "display_name": "Demo Wiki",
                        "path": "knowledge/wiki",
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )


def test_search_endpoint_returns_results_from_reader_snapshot(tmp_path, monkeypatch):
    import engineer_wiki_web.main as main_module

    _write_search_config(tmp_path, monkeypatch)
    monkeypatch.setattr(
        main_module,
        "load_snapshot_data",
        lambda knowledge_base, workspace_root: {
            "knowledge_base_id": "demo",
            "snapshot_id": "snapshot-current",
            "page_details": {
                "runtime.startup": {
                    "page_id": "runtime.startup",
                    "title": "系统启动时序",
                    "path": "wiki/processes/startup.md",
                    "markdown": "The startup sequence begins here.",
                }
            },
        },
    )

    response = _authenticated_client(tmp_path, monkeypatch).get(
        "/api/v1/knowledge-bases/demo/search",
        params={"q": "startup"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["snapshot_id"] == "snapshot-current"
    assert body["total"] == 1
    assert body["results"][0]["page_id"] == "runtime.startup"
    assert body["results"][0]["matched_fields"] == ["body"]


def test_search_endpoint_rejects_a_changed_snapshot(tmp_path, monkeypatch):
    import engineer_wiki_web.main as main_module

    _write_search_config(tmp_path, monkeypatch)
    monkeypatch.setattr(
        main_module,
        "load_snapshot_data",
        lambda knowledge_base, workspace_root: {
            "knowledge_base_id": "demo",
            "snapshot_id": "snapshot-current",
            "page_details": {},
        },
    )

    response = _authenticated_client(tmp_path, monkeypatch).get(
        "/api/v1/knowledge-bases/demo/search",
        params={"q": "startup", "snapshot_id": "snapshot-old"},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "snapshot_changed"


def test_search_endpoint_rejects_blank_queries(tmp_path, monkeypatch):
    import engineer_wiki_web.main as main_module

    _write_search_config(tmp_path, monkeypatch)
    monkeypatch.setattr(
        main_module,
        "load_snapshot_data",
        lambda knowledge_base, workspace_root: {
            "knowledge_base_id": "demo",
            "snapshot_id": "snapshot-current",
            "page_details": {},
        },
    )

    response = _authenticated_client(tmp_path, monkeypatch).get(
        "/api/v1/knowledge-bases/demo/search",
        params={"q": "   "},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_query"



def _graph_snapshot():
    return {
        "knowledge_base_id": "demo",
        "snapshot_id": "snapshot-current",
        "page_details": {
            "runtime.startup": {
                "page_id": "runtime.startup",
                "title": "系统启动时序",
                "path": "wiki/processes/startup.md",
                "markdown": "[电源管理](../power/power.md#startup)",
            },
            "runtime.power": {
                "page_id": "runtime.power",
                "title": "电源管理",
                "path": "wiki/power/power.md",
                "markdown": "[启动流程](../processes/startup.md)",
            },
        },
    }


def _prepare_graph_endpoint(tmp_path, monkeypatch):
    import engineer_wiki_web.main as main_module

    _write_search_config(tmp_path, monkeypatch)
    monkeypatch.setattr(
        main_module,
        "load_snapshot_data",
        lambda knowledge_base, workspace_root: _graph_snapshot(),
    )
    return _authenticated_client(tmp_path, monkeypatch)


def test_graph_endpoint_returns_reader_snapshot_relationships(tmp_path, monkeypatch):
    client = _prepare_graph_endpoint(tmp_path, monkeypatch)

    response = client.get(
        "/api/v1/knowledge-bases/demo/graph",
        params={
            "page_id": "runtime.startup",
            "direction": "outgoing",
            "depth": 1,
            "snapshot_id": "snapshot-current",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["snapshot_id"] == "snapshot-current"
    assert body["total_pages"] == 2
    assert body["indexed_edge_count"] == 2
    assert body["truncation_reasons"] == []
    assert [node["page_id"] for node in body["nodes"]] == [
        "runtime.power",
        "runtime.startup",
    ]
    assert body["edges"] == [
        {
            "source_page_id": "runtime.startup",
            "target_page_id": "runtime.power",
            "link_text": "电源管理",
            "target_path": "../power/power.md",
            "anchor": "startup",
        }
    ]
    assert body["truncated"] is False


def test_graph_endpoint_rejects_a_changed_snapshot(tmp_path, monkeypatch):
    client = _prepare_graph_endpoint(tmp_path, monkeypatch)

    response = client.get(
        "/api/v1/knowledge-bases/demo/graph",
        params={"snapshot_id": "snapshot-old"},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "snapshot_changed"


def test_graph_endpoint_validates_direction_depth_and_page_id(tmp_path, monkeypatch):
    client = _prepare_graph_endpoint(tmp_path, monkeypatch)

    invalid_direction = client.get(
        "/api/v1/knowledge-bases/demo/graph",
        params={"direction": "sideways"},
    )
    invalid_depth = client.get(
        "/api/v1/knowledge-bases/demo/graph",
        params={"depth": 3},
    )
    missing_page = client.get(
        "/api/v1/knowledge-bases/demo/graph",
        params={"page_id": "not-visible"},
    )
    invalid_page_id = client.get(
        "/api/v1/knowledge-bases/demo/graph",
        params={"page_id": "../startup"},
    )

    assert invalid_direction.status_code == 422
    assert invalid_depth.status_code == 422
    assert missing_page.status_code == 404
    assert missing_page.json()["detail"]["code"] == "page_not_found"
    assert invalid_page_id.status_code == 422


def test_graph_endpoint_returns_404_for_unknown_knowledge_base(tmp_path, monkeypatch):
    client = _prepare_graph_endpoint(tmp_path, monkeypatch)

    response = client.get("/api/v1/knowledge-bases/missing/graph")

    assert response.status_code == 404


def _prepare_run_api(tmp_path, monkeypatch):
    _write_search_config(tmp_path, monkeypatch)
    wiki = tmp_path / "knowledge/wiki"
    wiki.mkdir(parents=True)
    (wiki / "index.md").write_text("# Wiki", encoding="utf-8")
    return _authenticated_client(tmp_path, monkeypatch)


def _query_run_payload(client, idempotency_key="run-request-001"):
    base = "/api/v1/knowledge-bases/demo"
    snap = client.get(base + "/snapshot").json()["snapshot_id"]
    chat = client.post(base + "/chats", json={"snapshot_id": snap}).json()
    return {
        "contract_version": "1",
        "idempotency_key": idempotency_key,
        "knowledge_base_id": "demo",
        "operation": "query",
        "input": {"question": "梳理启动主流程", "snapshot_id": snap, "chat_id": chat["chat_id"]},
    }


def test_create_query_persists_a_read_only_run(tmp_path, monkeypatch):
    client = _prepare_run_api(tmp_path, monkeypatch)
    response = client.post("/api/v1/runs", json=_query_run_payload(client))

    assert response.status_code == 202
    body = response.json()
    assert body["operation"] == "query"
    assert body["execution_status"] == "queued"
    assert body["stage"] == "awaiting_runner"
    assert body["runner_available"] is False
    assert "Query Worker" in body["message"]
    assert body["query_result"] is None
    assert "agent_host" not in body
    assert "review" not in body
    assert (tmp_path / "runtime/state/runs.sqlite3").is_file()

    loaded = client.get(f"/api/v1/runs/{body['run_id']}")
    assert loaded.status_code == 200
    assert loaded.json()["run_id"] == body["run_id"]
    assert loaded.json()["request"]["input"]["question"] == "梳理启动主流程"


def test_create_query_is_idempotent_and_detects_conflicting_payloads(tmp_path, monkeypatch):
    client = _prepare_run_api(tmp_path, monkeypatch)
    payload = _query_run_payload(client)
    first = client.post("/api/v1/runs", json=payload)
    repeated = client.post("/api/v1/runs", json=payload)
    changed = {**payload, "input": dict(payload["input"])}
    changed["input"]["question"] = "另一个问题"
    conflict = client.post("/api/v1/runs", json=changed)

    assert first.status_code == 202
    assert repeated.status_code == 202
    assert repeated.json()["created"] is False
    assert repeated.json()["run_id"] == first.json()["run_id"]
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "IDEMPOTENCY_CONFLICT"


@pytest.mark.parametrize("operation", ["init", "ingest", "update", "lint"])
def test_web_rejects_knowledge_production_runs(tmp_path, monkeypatch, operation):
    client = _prepare_run_api(tmp_path, monkeypatch)
    payload = _query_run_payload(client)
    payload["operation"] = operation
    response = client.post("/api/v1/runs", json=payload)
    assert response.status_code == 422


def test_run_events_are_cursor_based_and_cancel_is_idempotent(tmp_path, monkeypatch):
    client = _prepare_run_api(tmp_path, monkeypatch)
    created = client.post("/api/v1/runs", json=_query_run_payload(client)).json()

    first_page = client.get(
        f"/api/v1/runs/{created['run_id']}/events",
        params={"cursor": 0, "limit": 1},
    )
    cancelled = client.post(f"/api/v1/runs/{created['run_id']}/cancel")
    repeated = client.post(f"/api/v1/runs/{created['run_id']}/cancel")
    second_page = client.get(
        f"/api/v1/runs/{created['run_id']}/events",
        params={"cursor": first_page.json()["next_cursor"], "limit": 1},
    )

    assert first_page.status_code == 200
    assert first_page.json()["events"][0]["cursor"] == 1
    assert cancelled.json()["execution_status"] == "cancelled"
    assert repeated.json()["execution_status"] == "cancelled"
    assert second_page.json()["events"][0]["cursor"] == 2


def test_run_endpoints_return_not_found_for_unknown_run(tmp_path, monkeypatch):
    client = _prepare_run_api(tmp_path, monkeypatch)
    response = client.get("/api/v1/runs/run_missing")
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "RUN_NOT_FOUND"


def test_query_creation_rejects_unbounded_or_unknown_input(tmp_path, monkeypatch):
    client = _prepare_run_api(tmp_path, monkeypatch)
    payload = _query_run_payload(client)
    payload["input"]["question"] = "x" * 4001
    assert client.post("/api/v1/runs", json=payload).status_code == 422

    payload = _query_run_payload(client)
    payload["input"]["goal"] = "修改知识"
    assert client.post("/api/v1/runs", json=payload).status_code == 422


def test_idempotent_retry_uses_original_run_after_kb_config_changes(tmp_path, monkeypatch):
    import yaml

    client = _prepare_run_api(tmp_path, monkeypatch)
    payload = _query_run_payload(client)
    first = client.post("/api/v1/runs", json=payload)
    config_path = tmp_path / "config.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["knowledge_bases"][0]["display_name"] = "Renamed Wiki"
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    repeated = client.post("/api/v1/runs", json=payload)
    assert first.status_code == 202
    assert repeated.status_code == 202
    assert repeated.json()["created"] is False
    assert repeated.json()["run_id"] == first.json()["run_id"]


def test_query_worker_heartbeat_controls_query_availability(tmp_path, monkeypatch):
    from engineer_wiki_web.run_store import RunStore

    client = _prepare_run_api(tmp_path, monkeypatch)
    store = RunStore.for_workspace(tmp_path)
    query = client.post("/api/v1/runs", json=_query_run_payload(client)).json()
    assert query["runner_available"] is False
    assert query["execution_status"] == "queued"
    assert query["query_result"] is None

    store.announce_query_worker("test-worker")
    assert client.get(f"/api/v1/runs/{query['run_id']}").json()["runner_available"] is True
    store.withdraw_query_worker("test-worker")
    assert client.get(f"/api/v1/runs/{query['run_id']}").json()["runner_available"] is False





def test_deepquery_status_endpoint_reports_explicit_source_authorization(tmp_path, monkeypatch):
    import yaml
    import engineer_wiki_web.deepquery as deepquery_module

    _use_test_workspace(tmp_path, monkeypatch)
    (tmp_path / "knowledge/wiki").mkdir(parents=True)
    (tmp_path / "design").mkdir()
    config = {
        "schema_version": 1,
        "workspace_root": ".",
        "knowledge_bases": [{
            "knowledge_base_id": "demo",
            "display_name": "Demo Wiki",
            "path": "knowledge/wiki",
            "raw_sources": [{
                "id": "design-docs",
                "adapter": "filesystem",
                "location": "design",
            }],
        }],
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    monkeypatch.setattr(
        deepquery_module,
        "discover_skills",
        lambda: {"skills": [{"name": "wiki-deepquery", "status": "available"}]},
    )

    response = _authenticated_client(tmp_path, monkeypatch, raw_source_ids=("design-docs",)).get("/api/v1/knowledge-bases/demo/deepquery-status")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["ready"] is True
    assert body["raw_sources"][0]["id"] == "design-docs"
    assert body["revision_state"] == "not_pinned"


def test_deepquery_status_endpoint_rejects_unknown_knowledge_base(tmp_path, monkeypatch):
    _use_test_workspace(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_text(
        "schema_version: 1\nworkspace_root: .\nknowledge_bases: []\n",
        encoding="utf-8",
    )

    response = _authenticated_client(tmp_path, monkeypatch).get("/api/v1/knowledge-bases/missing/deepquery-status")

    assert response.status_code == 404


def test_create_deepquery_run_requires_explicit_authorization_and_worker_isolation(tmp_path, monkeypatch):
    import yaml
    import engineer_wiki_web.deepquery as deepquery_module
    from engineer_wiki_web.run_store import RunStore

    _use_test_workspace(tmp_path, monkeypatch)
    (tmp_path / "knowledge/wiki").mkdir(parents=True)
    (tmp_path / "source-code").mkdir()
    config = {
        "schema_version": 1,
        "workspace_root": ".",
        "knowledge_bases": [{
            "knowledge_base_id": "demo",
            "display_name": "Demo",
            "path": "knowledge/wiki",
            "raw_sources": [{
                "id": "source-code",
                "adapter": "filesystem",
                "location": "source-code",
            }],
        }],
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    monkeypatch.setattr(
        deepquery_module,
        "discover_skills",
        lambda: {"skills": [{"name": "wiki-deepquery", "status": "available"}]},
    )
    client = _authenticated_client(tmp_path, monkeypatch, raw_source_ids=("source-code", "design-docs"))
    payload = {
        "contract_version": "1",
        "idempotency_key": "deepquery-api-001",
        "knowledge_base_id": "demo",
        "operation": "deepquery",
        "input": {"question": "分析启动流程", "snapshot_id": client.get("/api/v1/knowledge-bases/demo/snapshot").json()["snapshot_id"]},
    }

    response = client.post("/api/v1/runs", json=payload)

    assert response.status_code == 202
    body = response.json()
    assert body["operation"] == "deepquery"
    assert body["execution_status"] == "queued"
    assert body["runner_available"] is False
    assert "DeepQuery Worker" in body["message"]
    assert body["request"]["input"]["question"] == "分析启动流程"
    assert len(body["request"]["input"]["snapshot_id"]) == 64
    store = RunStore.for_workspace(tmp_path)
    assert store.claim_next_run("query-worker", operation="query") is None
    assert store.claim_next_run("deepquery-worker", operation="deepquery")["run_id"] == body["run_id"]


def test_create_deepquery_run_fails_closed_without_raw_source_authorization(tmp_path, monkeypatch):
    import yaml
    import engineer_wiki_web.deepquery as deepquery_module

    _use_test_workspace(tmp_path, monkeypatch)
    (tmp_path / "knowledge/wiki").mkdir(parents=True)
    (tmp_path / "source-code").mkdir()
    (tmp_path / "design-docs").mkdir()
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({
        "schema_version": 1,
        "workspace_root": ".",
        "knowledge_bases": [{
            "knowledge_base_id": "demo",
            "display_name": "Demo",
            "path": "knowledge/wiki",
            "raw_sources": [
                {"id": "source-code", "adapter": "filesystem", "location": "source-code"},
                {"id": "design-docs", "adapter": "filesystem", "location": "design-docs"},
            ],
        }],
    }), encoding="utf-8")
    monkeypatch.setattr(
        deepquery_module,
        "discover_skills",
        lambda: {"skills": [{"name": "wiki-deepquery", "status": "available"}]},
    )
    client = _authenticated_client(tmp_path, monkeypatch)
    response = client.post("/api/v1/runs", json={
        "contract_version": "1",
        "idempotency_key": "deepquery-api-002",
        "knowledge_base_id": "demo",
        "operation": "deepquery",
        "input": {"question": "分析启动流程", "snapshot_id": client.get("/api/v1/knowledge-bases/demo/snapshot").json()["snapshot_id"]},
    })

    assert response.status_code == 403
    assert response.json()["detail"]["permission"] == "raw.read"


def _prepare_evidence_test_client(tmp_path, monkeypatch):
    import yaml
    import engineer_wiki_web.main as main_module
    from engineer_wiki_web.authorization import AuthorizationStore
    from engineer_wiki_web.local_auth import LocalAuthStore
    from engineer_wiki_web.run_store import RunStore

    _use_test_workspace(tmp_path, monkeypatch)
    (tmp_path / "knowledge/wiki").mkdir(parents=True)
    (tmp_path / "source-code").mkdir()
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({
        "schema_version": 1,
        "workspace_root": ".",
        "knowledge_bases": [{
            "knowledge_base_id": "demo",
            "display_name": "Demo",
            "path": "knowledge/wiki",
            "raw_sources": [{
                "id": "source-code", "adapter": "filesystem", "location": "source-code",
            }],
        }],
    }), encoding="utf-8")
    client = _authenticated_client(tmp_path, monkeypatch, raw_source_ids=("source-code",))
    user = client.get("/api/v1/auth/session").json()["user"]
    principal_id = user["user_id"]
    real_store = RunStore.for_workspace(tmp_path)
    monkeypatch.setattr(main_module, "_auth_store", lambda: LocalAuthStore(real_store))
    monkeypatch.setattr(main_module, "_authorization_store", lambda: AuthorizationStore(real_store))
    return client, principal_id


def test_deepquery_evidence_preview_returns_only_verified_stored_excerpt(tmp_path, monkeypatch):
    import engineer_wiki_web.main as main_module

    client, principal_id = _prepare_evidence_test_client(tmp_path, monkeypatch)
    evidence_id = "e" * 64
    run = {
        "run_id": "run_deepquery_001",
        "knowledge_base_id": "demo",
        "operation": "deepquery",
        "execution_status": "completed",
        "query_result": {
            "raw_sources": [{"source_id": "source-code"}],
            "citations": [{
                "evidence_id": evidence_id,
                "source_id": "source-code",
                "revision": "a" * 40,
                "path": "src/startup.c",
                "line_start": 10,
                "line_end": 11,
                "file_sha256": "b" * 64,
                "verified": True,
                "preview_start": 7,
                "preview_end": 14,
                "preview_lines": ["line 7", "line 8", "line 9", "line 10",
                                  "line 11", "line 12", "line 13", "line 14"],
                "preview_truncated": False,
            }],
        },
    }

    class Store:
        def get_run(self, run_id, *, owner_id):
            assert owner_id == principal_id
            assert run_id == run["run_id"]
            return run

    import engineer_wiki_web.main as main_module
    monkeypatch.setattr(main_module, "_load_run_store", lambda settings: Store())

    response = client.get(f"/api/v1/runs/{run['run_id']}/evidence/{evidence_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["verified"] is True
    assert body["source_id"] == "source-code"
    assert body["revision"] == "a" * 40
    assert body["path"] == "src/startup.c"
    assert body["preview_start"] == 7
    assert body["preview_lines"][3:5] == ["line 10", "line 11"]
    assert body["preview_truncated"] is False


@pytest.mark.parametrize("run,expected", [
    ({"operation": "query", "execution_status": "completed", "query_result": {}}, 404),
    ({"operation": "deepquery", "execution_status": "running", "query_result": None}, 409),
    ({"operation": "deepquery", "execution_status": "completed", "query_result": {"citations": []}}, 404),
])
def test_deepquery_evidence_preview_rejects_unavailable_or_unverified_evidence(
    tmp_path, monkeypatch, run, expected,
):
    import engineer_wiki_web.main as main_module

    client, principal_id = _prepare_evidence_test_client(tmp_path, monkeypatch)

    class Store:
        def get_run(self, run_id, *, owner_id):
            assert owner_id == principal_id
            return {"run_id": run_id, "knowledge_base_id": "demo", **run}

    if run.get("operation") == "deepquery" and isinstance(run.get("query_result"), dict):
        run["query_result"]["raw_sources"] = [{"source_id": "source-code"}]
    monkeypatch.setattr(main_module, "_load_run_store", lambda settings: Store())
    response = client.get(
        f"/api/v1/runs/run_deepquery_002/evidence/{'e' * 64}"
    )

    assert response.status_code == expected




def test_deepquery_evidence_preview_returns_document_locator_metadata(tmp_path, monkeypatch):
    import engineer_wiki_web.main as main_module

    client, principal_id = _prepare_evidence_test_client(tmp_path, monkeypatch)
    evidence_id = "d" * 64
    run = {
        "run_id": "run_deepquery_document",
        "knowledge_base_id": "demo",
        "operation": "deepquery",
        "execution_status": "completed",
        "query_result": {
            "raw_sources": [{"source_id": "source-code"}, {"source_id": "design-docs"}],
            "citations": [{
                "evidence_id": evidence_id,
                "source_id": "design-docs",
                "revision": "a" * 40,
                "path": "design/spec.docx",
                "line_start": None,
                "line_end": None,
                "locator": "table:2/row:3/cell:1",
                "content_type": "document",
                "document_kind": "table_cell",
                "parser_version": "1.0.0",
                "file_sha256": "b" * 64,
                "verified": True,
                "preview_start": 1,
                "preview_end": 1,
                "preview_lines": ["Timeout must be 500 ms."],
                "preview_truncated": False,
            }],
        },
    }

    class Store:
        def get_run(self, run_id, *, owner_id):
            assert owner_id == principal_id
            assert run_id == run["run_id"]
            return run

    monkeypatch.setattr(main_module, "_load_run_store", lambda settings: Store())
    response = client.get(
        f"/api/v1/runs/{run['run_id']}/evidence/{evidence_id}"
    )

    assert response.status_code == 200
    body = response.json()
    assert body["locator"] == "table:2/row:3/cell:1"
    assert body["content_type"] == "document"
    assert body["document_kind"] == "table_cell"
    assert body["parser_version"] == "1.0.0"
    assert body["line_start"] is None and body["line_end"] is None


def test_deepquery_evidence_preview_rejects_invalid_evidence_id(tmp_path, monkeypatch):
    import engineer_wiki_web.main as main_module

    client, _ = _prepare_evidence_test_client(tmp_path, monkeypatch)

    class Store:
        def get_run(self, run_id, *, owner_id):
            raise AssertionError("invalid evidence IDs must be rejected before Run lookup")

    monkeypatch.setattr(main_module, "_load_run_store", lambda settings: Store())
    response = client.get("/api/v1/runs/run_deepquery_003/evidence/not-a-sha")

    assert response.status_code == 404
