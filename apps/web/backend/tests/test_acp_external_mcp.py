"""Tests for external read-only MCP Server attachment in ACP DeepQuery & Production."""
from __future__ import annotations

import asyncio
import json
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from acp.schema import (
    AllowedOutcome,
    DeniedOutcome,
    HttpMcpServer,
    McpServerStdio,
    PermissionOption,
    SseMcpServer,
    ToolCallUpdate,
)

from engineer_wiki_web.acp_client import AcpFailure, WikiClient, run_turn
from engineer_wiki_web.acp_mcp import (
    McpServerConfigError,
    build_acp_mcp_servers,
    check_mcp_server_readiness,
    collect_allowed_mcp_tools,
    prompt_mcp_summary,
    validate_agent_mcp_capabilities,
)
from engineer_wiki_web.deepquery_worker import DeepQueryWorker, make_deepquery_prompt
from engineer_wiki_web.doctor import run_doctor
from engineer_wiki_web.models import KnowledgeBase, McpServerConfig, RawSource
from engineer_wiki_web.production_models import ProductionJobCreateRequest
from engineer_wiki_web.production_store import ProductionJobStore
from engineer_wiki_web.production_worker import ProductionWorker, make_production_prompt
from engineer_wiki_web.run_models import DeepQueryRunCreateRequest
from engineer_wiki_web.run_store import RunStore
from engineer_wiki_web.settings import Settings
from test_auth_helpers import authenticated_client


def test_mcp_server_config_validates_transports_and_rejects_unsafe_inputs():
    stdio = McpServerConfig(
        name="multi-repo",
        transport="stdio",
        command="python",
        args=["-B", "server.py"],
        env={"MODE": "ro"},
        env_vars=["MULTI_REPO_TOKEN"],
        allowed_tools=["repo_map", "search_symbol"],
        description="跨仓代码导航",
    )
    assert stdio.transport == "stdio"

    http = McpServerConfig(
        name="multi-repo-http",
        transport="http",
        url="https://mcp.example.internal/mcp",
        env_headers={"Authorization": "MULTI_REPO_AUTH"},
        allowed_tools=["repo_map"],
    )
    assert http.transport == "http"

    # stdio cannot carry url/headers
    with pytest.raises(ValueError, match="不支持 url"):
        McpServerConfig(name="bad", transport="stdio", command="python", url="http://127.0.0.1:9000")

    # http cannot embed credentials in URL
    with pytest.raises(ValueError, match="内嵌凭据"):
        McpServerConfig(name="bad", transport="http", url="https://user:secret@mcp.internal/mcp")

    # http cannot overlap headers & env_headers (case-insensitive)
    with pytest.raises(ValueError, match="重复定义"):
        McpServerConfig(
            name="bad",
            transport="http",
            url="https://mcp.internal/mcp",
            headers={"Authorization": "Bearer literal"},
            env_headers={"authorization": "TOKEN_ENV"},
        )

    # duplicate MCP server names within one KB are rejected
    with pytest.raises(ValueError, match="name 不能重复"):
        KnowledgeBase(
            knowledge_base_id="demo",
            display_name="Demo",
            path="wiki",
            mcp_servers=[
                McpServerConfig(name="dup", transport="stdio", command="python"),
                McpServerConfig(name="dup", transport="http", url="https://mcp.internal/mcp"),
            ],
        )


def test_build_acp_mcp_servers_resolves_env_secrets_and_fails_safely():
    stdio = McpServerConfig(
        name="multi-repo",
        transport="stdio",
        command="python",
        args=["server.py"],
        env={"MODE": "ro"},
        env_vars=["SECRET_TOKEN"],
    )
    http = McpServerConfig(
        name="remote-http",
        transport="http",
        url="https://mcp.internal/mcp",
        env_headers={"Authorization": "AUTH_HEADER_ENV"},
    )
    sse = McpServerConfig(
        name="remote-sse",
        transport="sse",
        url="https://mcp.internal/sse",
    )

    built = build_acp_mcp_servers(
        [stdio, http, sse],
        env={"SECRET_TOKEN": "s3cr3t", "AUTH_HEADER_ENV": "Bearer tok"},
    )
    assert isinstance(built[0], McpServerStdio)
    assert {(e.name, e.value) for e in built[0].env} == {("MODE", "ro"), ("SECRET_TOKEN", "s3cr3t")}
    assert isinstance(built[1], HttpMcpServer)
    assert [(h.name, h.value) for h in built[1].headers] == [("Authorization", "Bearer tok")]
    assert isinstance(built[2], SseMcpServer)

    # Missing env var raises McpServerConfigError naming only the var, never secrets.
    with pytest.raises(McpServerConfigError, match="SECRET_TOKEN"):
        build_acp_mcp_servers([stdio], env={})

    # Prompt summary never leaks command, url, env, or headers.
    summary = prompt_mcp_summary([stdio, http])
    dumped = json.dumps(summary, ensure_ascii=False)
    assert "server.py" not in dumped
    assert "https://mcp.internal" not in dumped
    assert "SECRET_TOKEN" not in dumped
    assert "AUTH_HEADER_ENV" not in dumped


def test_wiki_client_request_permission_enforces_strict_readonly_mcp_allowlist():
    servers = [
        McpServerConfig(
            name="multi-repo",
            transport="stdio",
            command="python",
            allowed_tools=["repo_map", "search_symbol"],
        )
    ]
    allowed = collect_allowed_mcp_tools(servers)
    options = [
        PermissionOption(option_id="allow_once_id", name="Allow once", kind="allow_once"),
        PermissionOption(option_id="allow_always_id", name="Allow always", kind="allow_always"),
        PermissionOption(option_id="reject_once_id", name="Reject", kind="reject_once"),
    ]

    # 1. Default client (no allowlist) denies even read-only tool calls.
    default_client = WikiClient()
    res_default = asyncio.run(default_client.request_permission(
        "sess_1",
        ToolCallUpdate(tool_call_id="tc_1", kind="read", name="mcp__multi-repo__repo_map"),
        options,
    ))
    assert isinstance(res_default.outcome, AllowedOutcome)
    assert res_default.outcome.option_id == "reject_once_id"
    assert default_client.permission_denied is True

    # 2. Allowlisted read-only MCP tool (prefixed or bare) gets allow_once only.
    client = WikiClient(allowed_mcp_tools=allowed)
    res_ok = asyncio.run(client.request_permission(
        "sess_1",
        ToolCallUpdate(tool_call_id="tc_2", kind="search", name="mcp__multi-repo__search_symbol"),
        options,
    ))
    assert isinstance(res_ok.outcome, AllowedOutcome)
    assert res_ok.outcome.option_id == "allow_once_id"
    assert client.permission_denied is False

    # 3. Forbidden tool kinds (execute/edit/delete/move/switch_mode) are ALWAYS rejected even if name matches!
    for bad_kind in ("execute", "edit", "delete", "move", "switch_mode"):
        c = WikiClient(allowed_mcp_tools=allowed)
        res_bad = asyncio.run(c.request_permission(
            "sess_1",
            ToolCallUpdate(tool_call_id="tc_bad", kind=bad_kind, name="repo_map"),
            options,
        ))
        assert isinstance(res_bad.outcome, AllowedOutcome)
        assert res_bad.outcome.option_id == "reject_once_id"
        assert c.permission_denied is True

    # 4. Unlisted tool name is rejected.
    c_unlisted = WikiClient(allowed_mcp_tools=allowed)
    res_unlisted = asyncio.run(c_unlisted.request_permission(
        "sess_1",
        ToolCallUpdate(tool_call_id="tc_3", kind="read", name="mcp__multi-repo__write_file"),
        options,
    ))
    assert res_unlisted.outcome.option_id == "reject_once_id"
    assert c_unlisted.permission_denied is True

    # 5. Capability validation rejects HTTP/SSE if agent explicitly disables them.
    http_spec = HttpMcpServer(name="h", url="https://mcp.internal/mcp", headers=[])
    with pytest.raises(McpServerConfigError, match="HTTP MCP"):
        validate_agent_mcp_capabilities({"mcpCapabilities": {"http": False}}, [http_spec])
    validate_agent_mcp_capabilities({"mcpCapabilities": {"http": True}}, [http_spec])


def test_acp_run_turn_transmits_mcp_servers_in_new_and_load_session(tmp_path: Path):
    recorded_path = tmp_path / "recorded.json"
    fake_agent = tmp_path / "fake_acp_agent.py"
    fake_agent.write_text(
        textwrap.dedent(f"""
        import json, sys

        recorded = []
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            msg = json.loads(line)
            method = msg.get("method")
            req_id = msg.get("id")
            if method == "initialize":
                resp = {{
                    "jsonrpc": "2.0", "id": req_id,
                    "result": {{
                        "protocolVersion": 1,
                        "agentCapabilities": {{
                            "loadSession": True,
                            "mcpCapabilities": {{"http": True, "sse": False}},
                        }},
                    }},
                }}
            elif method == "session/new":
                recorded.append({{"method": method, "mcpServers": msg["params"].get("mcpServers")}})
                resp = {{"jsonrpc": "2.0", "id": req_id, "result": {{"sessionId": "sess_mcp_01"}}}}
            elif method == "session/load":
                recorded.append({{"method": method, "mcpServers": msg["params"].get("mcpServers")}})
                resp = {{"jsonrpc": "2.0", "id": req_id, "result": {{}}}}
            elif method == "session/prompt":
                notif = {{
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {{
                        "sessionId": msg["params"]["sessionId"],
                        "update": {{
                            "sessionUpdate": "agent_message_chunk",
                            "content": {{"type": "text", "text": '{{"outcome":"PASS","answer":"ok","citations":[]}}'}},
                        }},
                    }},
                }}
                sys.stdout.write(json.dumps(notif) + "\\n")
                sys.stdout.flush()
                resp = {{"jsonrpc": "2.0", "id": req_id, "result": {{"stopReason": "end_turn"}}}}
            else:
                continue
            sys.stdout.write(json.dumps(resp) + "\\n")
            sys.stdout.flush()

        with open({str(recorded_path)!r}, "a", encoding="utf-8") as fh:
            for item in recorded:
                fh.write(json.dumps(item) + "\\n")
        """),
        encoding="utf-8",
    )

    mcp_specs = build_acp_mcp_servers([
        McpServerConfig(name="multi-repo", transport="stdio", command="python", args=["-B", "m.py"]),
        McpServerConfig(name="multi-http", transport="http", url="https://mcp.internal/mcp"),
    ])

    # Turn 1: session/new receives both MCP servers.
    out1, sid1 = asyncio.run(run_turn(
        [sys.executable, str(fake_agent)],
        workspace=str(tmp_path),
        env={},
        prompt="hello",
        checkpoint=lambda: None,
        timeout=30,
        mcp_servers=mcp_specs,
    ))
    assert sid1 == "sess_mcp_01"
    assert '"PASS"' in out1

    # Turn 2: session/load also receives both MCP servers.
    _, sid2 = asyncio.run(run_turn(
        [sys.executable, str(fake_agent)],
        workspace=str(tmp_path),
        env={},
        prompt="followup",
        checkpoint=lambda: None,
        timeout=30,
        expected_session=sid1,
        mcp_servers=mcp_specs,
    ))
    assert sid2 == "sess_mcp_01"

    calls = [json.loads(line) for line in recorded_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [c["method"] for c in calls] == ["session/new", "session/load"]
    for c in calls:
        names = [item["name"] for item in c["mcpServers"]]
        assert names == ["multi-repo", "multi-http"]

    # SSE MCP fails clearly because fake agent declared mcpCapabilities.sse = False.
    sse_specs = build_acp_mcp_servers([
        McpServerConfig(name="bad-sse", transport="sse", url="https://mcp.internal/sse"),
    ])
    with pytest.raises(AcpFailure, match="SSE MCP"):
        asyncio.run(run_turn(
            [sys.executable, str(fake_agent)],
            workspace=str(tmp_path),
            env={},
            prompt="hello",
            checkpoint=lambda: None,
            timeout=30,
            mcp_servers=sse_specs,
        ))


def test_api_never_leaks_mcp_servers_and_doctor_checks_readiness(tmp_path: Path, monkeypatch):
    import engineer_wiki_web.main as main_module
    import engineer_wiki_web.settings as settings_module

    (tmp_path / "wiki").mkdir()
    (tmp_path / "wiki" / "index.md").write_text("# Demo\n", encoding="utf-8")
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw" / "a.py").write_text("x = 1\n", encoding="utf-8")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump({
            "schema_version": 1,
            "workspace_root": ".",
            "knowledge_bases": [{
                "knowledge_base_id": "demo",
                "display_name": "Demo",
                "path": "wiki",
                "raw_sources": [{
                    "id": "raw-a",
                    "adapter": "filesystem",
                    "location": "raw",
                }],
                "mcp_servers": [{
                    "name": "multi-repo",
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": ["-B", "/secret/internal/server.py"],
                    "env": {"TOP_SECRET": "do-not-leak"},
                    "allowed_tools": ["repo_map"],
                    "description": "跨仓导航",
                }],
            }],
        }),
        encoding="utf-8",
    )

    test_settings = Settings.from_config_path(config_path)
    monkeypatch.setattr(settings_module.Settings, "from_project", classmethod(lambda cls: test_settings))
    monkeypatch.setattr(main_module.Settings, "from_project", classmethod(lambda cls: test_settings))

    client = authenticated_client(tmp_path)
    listing = client.get("/api/v1/knowledge-bases")
    assert listing.status_code == 200
    assert "mcp_servers" not in listing.json()["knowledge_bases"][0]
    assert "do-not-leak" not in listing.text
    assert "/secret/internal/server.py" not in listing.text

    detail = client.get("/api/v1/knowledge-bases/demo")
    assert detail.status_code == 200
    assert "mcp_servers" not in detail.json()["knowledge_base"]
    assert "do-not-leak" not in detail.text

    # Doctor checks MCP server readiness cleanly.
    report = run_doctor(test_settings, project_root=tmp_path)
    mcp_check = next(c for c in report["checks"] if c["key"] == "mcp_servers")
    assert mcp_check["status"] == "ok"
    assert mcp_check["details"]["count"] == 1

    issues = check_mcp_server_readiness(
        McpServerConfig(
            name="missing",
            transport="stdio",
            command="definitely-not-a-real-binary-xyz",
            env_vars=["MISSING_MCP_ENV_XYZ"],
        ),
        env={},
    )
    assert len(issues) == 2


def test_deepquery_and_production_workers_attach_external_mcp_and_keep_review_isolated(
    tmp_path: Path, monkeypatch,
):
    import engineer_wiki_web.deepquery as deepquery_module
    import engineer_wiki_web.deepquery_worker as dq_worker_module
    import engineer_wiki_web.production_worker as prod_worker_module

    (tmp_path / "wiki").mkdir()
    (tmp_path / "wiki" / "index.md").write_text("# Demo\n\nIntro.\n", encoding="utf-8")
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw" / "a.py").write_text("def boot():\n    return 1\n", encoding="utf-8")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump({
            "schema_version": 1,
            "workspace_root": ".",
            "knowledge_bases": [{
                "knowledge_base_id": "demo",
                "display_name": "Demo",
                "path": "wiki",
                "raw_sources": [{
                    "id": "code",
                    "adapter": "filesystem",
                    "location": "raw",
                }],
                "mcp_servers": [{
                    "name": "multi-repo",
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": ["-c", "secret_arg"],
                    "allowed_tools": ["repo_map"],
                    "description": "多仓拓扑导航",
                }],
            }],
        }),
        encoding="utf-8",
    )
    settings = Settings.from_config_path(config_path)

    # 1. Verify prompts embed safe external_mcp_servers metadata without command/args.
    from engineer_wiki_web.config import load_config
    loaded = load_config(settings)
    assert loaded.config is not None
    kb = loaded.config.knowledge_bases[0]
    dq_prompt = make_deepquery_prompt(
        "分析启动流程",
        "sha256:" + "1" * 64,
        {"snapshot_id": "sha256:" + "2" * 64, "knowledge_base_id": "demo", "sources": []},
        mcp_servers=kb.mcp_servers,
    )
    assert "external_mcp_servers" in dq_prompt
    assert "multi-repo" in dq_prompt
    assert "secret_arg" not in dq_prompt

    prod_prompt = make_production_prompt(
        "ingest",
        {"goal": "建档"},
        kb,
        "sha256:" + "1" * 64,
        {"sources": []},
        require_skills=False,
    )
    assert "external_mcp_servers" in prod_prompt
    assert "multi-repo" in prod_prompt
    assert "secret_arg" not in prod_prompt

    # 2. Verify DeepQueryWorker passes built ACP MCP servers & allowed tools to host.execute.
    monkeypatch.setattr(
        deepquery_module,
        "discover_skills",
        lambda: {"skills": [{"name": "wiki-deepquery", "status": "available"}]},
    )
    store = RunStore.for_workspace(tmp_path)
    from engineer_wiki_web.authorization import AuthorizationStore, Principal
    from engineer_wiki_web.local_auth import LocalAuthStore
    from engineer_wiki_web.reader import load_snapshot_data

    auth = LocalAuthStore(store)
    acl = AuthorizationStore(store)
    admin_user = auth.create_initial_admin("wiki.admin", "correct horse battery staple")
    admin = Principal.from_user(admin_user)
    acl.grant_role(admin, admin_user["user_id"], "demo", "reader", "grant reader")
    acl.grant_raw_read(admin, admin_user["user_id"], "demo", "code", "grant raw")

    snap = load_snapshot_data(kb, tmp_path, use_cache=False)
    cfg_snap = kb.model_dump(mode="json")
    cfg_snap["_authorization"] = {
        "principal_id": admin.principal_id,
        "raw_source_ids": ["code"],
    }
    req = DeepQueryRunCreateRequest(
        contract_version="1",
        idempotency_key="dq-mcp-001",
        knowledge_base_id="demo",
        operation="deepquery",
        input={"question": "启动流程", "snapshot_id": snap["snapshot_id"]},
    )
    store.create_deepquery_run(req, config_snapshot=cfg_snap, owner_id=admin.principal_id)

    captured_dq: dict = {}

    class CapturingDqHost:
        require_skills = False

        def execute(self, workspace, prompt, checkpoint, expected_session=None, **kwargs):
            captured_dq["kwargs"] = kwargs
            captured_dq["prompt"] = prompt
            return {"outcome": "PARTIAL", "answer": "已定位。", "citations": []}, "sess_dq_1"

    dq_worker = DeepQueryWorker(tmp_path, store, CapturingDqHost(), "dq-w1", settings=settings)
    result = dq_worker.run_once()
    assert result is not None
    assert result["execution_status"] == "completed"
    assert len(captured_dq["kwargs"]["mcp_servers"]) == 1
    assert isinstance(captured_dq["kwargs"]["mcp_servers"][0], McpServerStdio)
    assert captured_dq["kwargs"]["mcp_servers"][0].name == "multi-repo"
    assert "mcp__multi-repo__repo_map" in captured_dq["kwargs"]["allowed_mcp_tools"]

    # 3. Verify ProductionWorker._execute_agent passes MCP servers to host.execute while
    #    _run_ai_review calls host.review WITHOUT any mcp_servers parameter!
    captured_prod: dict = {}

    class CapturingProdHost:
        require_skills = False
        runtime_id = "claude-acp"

        def execute(self, workspace, prompt, checkpoint, expected_session=None,
                    on_process_started=None, on_process_stopped=None, **kwargs):
            captured_prod["execute_kwargs"] = kwargs
            (Path(workspace) / "index.md").write_text(
                "# Demo\n\nUpdated architecture overview.\n",
                encoding="utf-8",
            )
            return {"status": "complete", "summary": "done", "limitations": []}, "sess_prod_1"

        def review(self, workspace, prompt, checkpoint, on_process_started=None, on_process_stopped=None):
            captured_prod["review_called"] = True
            return {"status": "complete", "outcome": "PASS", "summary": "ok", "findings": []}

    from engineer_wiki_web.deepquery_snapshot import build_raw_catalog, cleanup_raw_snapshot
    from engineer_wiki_web.production_inputs import job_input_revision_set_id
    from engineer_wiki_web.snapshot_service import InitialImportRequest, SnapshotService

    acl.grant_role(admin, admin_user["user_id"], "demo", "producer", "grant producer")
    acl.grant_role(admin, admin_user["user_id"], "demo", "admin", "grant admin")
    SnapshotService(store, tmp_path).import_initial(
        kb, admin,
        InitialImportRequest(
            contract_version="1",
            idempotency_key="init-prod-mcp-001",
            reason="init",
            file_classifications={"index.md": ["code"]},
        ),
    )
    cat = build_raw_catalog(kb, tmp_path, tmp_path / "tmp-cat-mcp")
    rev_set_id = job_input_revision_set_id(kb, cat.manifest, tmp_path)
    cleanup_raw_snapshot(cat.root)

    skill_fp = "a" * 64
    monkeypatch.setattr(
        prod_worker_module,
        "discover_skill",
        lambda name: {"name": name, "status": "available", "fingerprint": skill_fp, "message": "ok"},
    )

    jobs = ProductionJobStore(store)
    head = SnapshotService(store, tmp_path).get_head("demo")
    job, _ = jobs.create_job(
        ProductionJobCreateRequest(
            contract_version="1",
            idempotency_key="job-mcp-001",
            knowledge_base_id="demo",
            operation="ingest",
            expected_base_snapshot_id=head["current_snapshot_id"],
            expected_base_release_sequence=head["release_sequence"],
            request={"goal": "整理启动架构", "selected_paths": []},
        ),
        owner_id=admin.principal_id,
        raw_source_ids=["code"],
        job_input_revision_set_id=rev_set_id,
        skill_fingerprint=skill_fp,
    )
    prod_worker = ProductionWorker(tmp_path, store, CapturingProdHost(), "prod-w1", settings=settings)
    prod_result = prod_worker.run_once()
    assert prod_result is not None
    assert len(captured_prod["execute_kwargs"]["mcp_servers"]) == 1
    assert captured_prod["execute_kwargs"]["mcp_servers"][0].name == "multi-repo"
    assert "mcp__multi-repo__repo_map" in captured_prod["execute_kwargs"]["allowed_mcp_tools"]
    assert captured_prod.get("review_called") is True

    # 4. Verify DeepQueryWorker fails closed if mcp_servers changes between submit and execution.
    drifted_snap = dict(cfg_snap)
    drifted_snap["mcp_servers"] = [{
        **cfg_snap["mcp_servers"][0],
        "args": ["-c", "drifted"],
    }]
    drifted_req = DeepQueryRunCreateRequest(
        contract_version="1",
        idempotency_key="dq-mcp-drift-001",
        knowledge_base_id="demo",
        operation="deepquery",
        input={"question": "启动流程", "snapshot_id": snap["snapshot_id"]},
    )
    store.create_deepquery_run(drifted_req, config_snapshot=drifted_snap, owner_id=admin.principal_id)
    drifted_result = dq_worker.run_once()
    assert drifted_result is not None
    assert drifted_result["execution_status"] == "failed"
    assert drifted_result["outcome"] == "FAIL"
    drift_events = store.list_events(drifted_result["run_id"])["events"]
    assert any("外部 MCP 配置已变化" in (e.get("message") or "") for e in drift_events)
