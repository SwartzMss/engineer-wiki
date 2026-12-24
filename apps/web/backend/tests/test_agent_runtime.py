from __future__ import annotations

import json
import sys
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from engineer_wiki_web import (
    agent_runtime,
    deepquery_worker,
    launch,
    production_worker,
    query_worker,
)
from engineer_wiki_web.agent_runtime import (
    ENV_AGENT_RUNTIME,
    ENV_CLAUDE_ACP_BIN,
    ENV_CODEX_ACP_BIN,
    ENV_CUSTOM_ACP_COMMAND,
    ENV_CUSTOM_ACP_READ_COMMAND,
    ENV_CUSTOM_ACP_WRITE_COMMAND,
    AgentRuntimeSpec,
    RuntimeConfigError,
    describe_runtimes,
    get_runtime,
    register_runtime,
    resolve_runtime_command,
    unregister_runtime,
)
from engineer_wiki_web.run_store import RunStore


def test_default_trae_runtime_preserves_exact_cli_flags(monkeypatch):
    monkeypatch.delenv(ENV_AGENT_RUNTIME, raising=False)
    spec, read_cmd = resolve_runtime_command(
        None, read_only=True, which_fn=lambda name: "/usr/bin/traecli" if name == "traecli" else None,
    )
    _, write_cmd = resolve_runtime_command(
        None, read_only=False, which_fn=lambda name: "/usr/bin/traecli" if name == "traecli" else None,
    )
    assert spec.runtime_id == "trae-acp"
    assert spec.require_skills is True
    assert read_cmd == [
        "/usr/bin/traecli", "--sandbox", "read-only", "--permission-mode", "default", "acp", "serve",
    ]
    assert write_cmd == [
        "/usr/bin/traecli", "--sandbox", "workspace-write", "--permission-mode", "auto", "acp", "serve",
    ]


def test_builtin_claude_and_codex_runtimes_honor_env_overrides(monkeypatch):
    monkeypatch.setenv(ENV_CLAUDE_ACP_BIN, "my-claude-acp")
    monkeypatch.setenv(ENV_CODEX_ACP_BIN, "my-codex-acp")
    fake_which = lambda name: f"/opt/bin/{name}" if name in {"my-claude-acp", "my-codex-acp"} else None

    claude_spec, claude_cmd = resolve_runtime_command("claude-acp", read_only=True, which_fn=fake_which)
    codex_spec, codex_cmd = resolve_runtime_command("codex-acp", read_only=False, which_fn=fake_which)

    assert claude_spec.require_skills is False
    assert claude_cmd == ["/opt/bin/my-claude-acp"]
    assert codex_spec.require_skills is False
    assert codex_cmd == ["/opt/bin/my-codex-acp"]


def test_custom_acp_supports_json_and_shell_commands_and_fails_closed_for_write(monkeypatch):
    monkeypatch.delenv(ENV_CUSTOM_ACP_READ_COMMAND, raising=False)
    monkeypatch.delenv(ENV_CUSTOM_ACP_WRITE_COMMAND, raising=False)
    monkeypatch.setenv(ENV_CUSTOM_ACP_COMMAND, json.dumps([sys.executable, "-m", "fake_acp", "--ro"]))

    spec, read_cmd = resolve_runtime_command("custom-acp", read_only=True)
    assert spec.runtime_id == "custom-acp"
    assert spec.require_skills is False
    assert read_cmd == [sys.executable, "-m", "fake_acp", "--ro"]

    # Write mode MUST NOT silently inherit ENGINEER_WIKI_ACP_COMMAND.
    with pytest.raises(RuntimeConfigError, match=ENV_CUSTOM_ACP_WRITE_COMMAND):
        resolve_runtime_command("custom-acp", read_only=False)

    # Explicit write command succeeds.
    monkeypatch.setenv(ENV_CUSTOM_ACP_WRITE_COMMAND, json.dumps([sys.executable, "-m", "fake_acp", "--rw"]))
    _, write_cmd = resolve_runtime_command("custom-acp", read_only=False)
    assert write_cmd == [sys.executable, "-m", "fake_acp", "--rw"]

    # Missing binary fails closed.
    monkeypatch.setenv(ENV_CUSTOM_ACP_READ_COMMAND, "definitely-missing-acp-binary --serve")
    with pytest.raises(RuntimeConfigError, match="不存在或不可执行"):
        resolve_runtime_command("custom-acp", read_only=True, which_fn=lambda _: None)

    # Control characters fail closed.
    monkeypatch.setenv(ENV_CUSTOM_ACP_READ_COMMAND, json.dumps([sys.executable, "bad\narg"]))
    with pytest.raises(RuntimeConfigError, match="非法控制字符"):
        resolve_runtime_command("custom-acp", read_only=True)


def test_register_and_unregister_custom_runtime_adapter():
    spec = AgentRuntimeSpec(
        runtime_id="test-custom-adapter",
        display_name="Test Adapter",
        require_skills=False,
        default_executable="test-acp-bin",
        read_only_args=("--readonly",),
        workspace_write_args=("--write",),
    )
    register_runtime(spec)
    try:
        assert get_runtime("test-custom-adapter") == spec
        _, cmd = resolve_runtime_command(
            "test-custom-adapter", read_only=True, which_fn=lambda name: f"/bin/{name}",
        )
        assert cmd == ["/bin/test-acp-bin", "--readonly"]
        with pytest.raises(RuntimeConfigError):
            register_runtime(spec, replace=False)
        with pytest.raises(RuntimeConfigError):
            unregister_runtime("trae-acp")
    finally:
        unregister_runtime("test-custom-adapter")


def test_worker_hosts_skip_trae_skills_for_custom_acp_and_keep_trae_strict(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_CUSTOM_ACP_READ_COMMAND, json.dumps([sys.executable, "-m", "mock_ro"]))
    monkeypatch.setenv(ENV_CUSTOM_ACP_WRITE_COMMAND, json.dumps([sys.executable, "-m", "mock_rw"]))

    # Fail if TRAE skill discovery is invoked for custom-acp.
    def fail_discover():
        raise AssertionError("discover_skills must not be called for non-TRAE runtime")

    calls = []

    async def fake_query_turn(command, **kwargs):
        calls.append(("query", command))
        return json.dumps({"outcome": "PASS", "answer": "ok", "citations": [{"page_id": "index.md"}]}), "sess-1"

    async def fake_dq_turn(command, **kwargs):
        calls.append(("deepquery", command))
        return json.dumps({"outcome": "PASS", "answer": "ok", "citations": []}), "sess-2"

    async def fake_prod_turn(command, **kwargs):
        calls.append(("production", command))
        return json.dumps({"status": "complete", "summary": "done", "limitations": []}), "sess-3"

    monkeypatch.setattr(query_worker, "discover_skills", fail_discover)
    monkeypatch.setattr(query_worker, "run_turn", fake_query_turn)
    monkeypatch.setattr(deepquery_worker, "discover_skills", fail_discover)
    monkeypatch.setattr(deepquery_worker, "run_turn", fake_dq_turn)
    monkeypatch.setattr(production_worker, "run_turn", fake_prod_turn)

    q_host = query_worker.AcpQueryHost(runtime="custom-acp")
    assert q_host.runtime_id == "custom-acp"
    assert q_host.require_skills is False
    q_ans, q_sid = q_host.execute_chat(tmp_path, "hello", lambda: None, None, lambda _: None)
    assert q_ans["outcome"] == "PASS" and q_sid == "sess-1"

    dq_host = deepquery_worker.AcpDeepQueryHost(runtime="custom-acp")
    dq_ans, dq_sid = dq_host.execute(tmp_path, "hello", lambda: None)
    assert dq_ans["outcome"] == "PASS" and dq_sid == "sess-2"

    prod_host = production_worker.AcpProductionHost(runtime="custom-acp")
    assert prod_host.write_command == [sys.executable, "-m", "mock_rw"]
    assert prod_host.read_command == [sys.executable, "-m", "mock_ro"]
    p_ans, p_sid = prod_host.execute(tmp_path, "build", lambda: None)
    assert p_ans["status"] == "complete" and p_sid == "sess-3"

    assert calls == [
        ("query", [sys.executable, "-m", "mock_ro"]),
        ("deepquery", [sys.executable, "-m", "mock_ro"]),
        ("production", [sys.executable, "-m", "mock_rw"]),
    ]


def test_launch_forwards_custom_runtime_and_skips_trae_binary_check(monkeypatch, tmp_path):
    args = Namespace(web_only=False, frontend_port=15173, runtime="custom-acp")
    settings = launch.Settings(
        workspace_root=tmp_path.resolve(),
        config_path=tmp_path / "config.yaml",
        config_display_path="config.yaml",
    )
    store = RunStore.for_workspace(tmp_path)
    config = SimpleNamespace(knowledge_bases=[SimpleNamespace(raw_sources=[object()])])

    def fail_find_trae():
        raise AssertionError("_find_trae must not be called for custom-acp")

    host_kwargs = []
    started_commands: dict[str, list[str]] = {}

    monkeypatch.setattr(launch.Settings, "from_project", classmethod(lambda cls: settings))
    monkeypatch.setattr(launch, "_find_trae", fail_find_trae)
    monkeypatch.setattr(launch.shutil, "which", lambda _: "node")
    monkeypatch.setattr(launch.Path, "is_file", lambda _: True)
    monkeypatch.setattr(launch, "_check_port", lambda _: None)
    monkeypatch.setattr(launch, "load_config", lambda _: SimpleNamespace(config=config))
    monkeypatch.setattr(launch, "TraeAcpHost", lambda **kw: host_kwargs.append(kw) or object())
    monkeypatch.setattr(launch, "probe", lambda _: None)
    monkeypatch.setattr(launch, "web_run_store", lambda _: store)
    monkeypatch.setattr(launch, "_web_ready", lambda _: True)

    worker_ids: dict[str, str] = {}

    def start(command, cwd, cleanup):
        for marker, name in (
            ("engineer_wiki_web.query_worker", "query"),
            ("engineer_wiki_web.deepquery_worker", "deepquery"),
            ("engineer_wiki_web.production_worker", "production"),
        ):
            if marker in command:
                started_commands[name] = list(command)
                worker_ids[name] = command[command.index("--worker-id") + 1]
        return SimpleNamespace(poll=lambda: None)

    def wait_for(ready, description, processes):
        if "问答 Worker" in description:
            store.announce_query_worker(worker_ids["query"])
        elif "DeepQuery Worker" in description:
            store.announce_deepquery_worker(worker_ids["deepquery"])
        elif "Production Worker" in description:
            launch.ProductionJobStore(store).announce_worker(worker_ids["production"])
            raise KeyboardInterrupt

    monkeypatch.setattr(launch, "_start", start)
    monkeypatch.setattr(launch, "_wait_for", wait_for)

    with pytest.raises(KeyboardInterrupt):
        launch.run(args)

    assert host_kwargs == [{"timeout": 120, "runtime": "custom-acp"}]
    for key in ("query", "deepquery", "production"):
        cmd = started_commands[key]
        assert "--runtime" in cmd
        assert cmd[cmd.index("--runtime") + 1] == "custom-acp"


def test_runtimes_api_requires_auth_and_returns_safe_metadata(tmp_path: Path, monkeypatch):
    import engineer_wiki_web.settings as settings_module
    from fastapi.testclient import TestClient
    from engineer_wiki_web.main import app
    from test_auth_helpers import authenticated_client

    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings_module, "DEFAULT_WORKSPACE_ROOT", Path("."))
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "workspace_root": ".", "knowledge_bases": []}),
        encoding="utf-8",
    )

    anon = TestClient(app, base_url="https://testserver")
    assert anon.get("/api/v1/runtimes").status_code == 401

    client = authenticated_client(tmp_path, username="rt.viewer", role="reader", raw_access=False)
    resp = client.get("/api/v1/runtimes")
    assert resp.status_code == 200
    body = resp.json()
    assert body["default_runtime"] == "trae-acp"
    ids = [item["runtime_id"] for item in body["runtimes"]]
    assert ids[0] == "trae-acp"
    assert {"claude-acp", "codex-acp", "custom-acp"}.issubset(set(ids))
    # Verify no host binary paths are exposed.
    serialized = json.dumps(body)
    assert sys.executable not in serialized
    assert describe_runtimes()["default_runtime"] == "trae-acp"
