from __future__ import annotations

import json
import os
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from engineer_wiki_web import doctor, launch
from engineer_wiki_web.authorization import AuthorizationStore, Principal
from engineer_wiki_web.local_auth import LocalAuthStore
from engineer_wiki_web.main import app
from engineer_wiki_web.run_store import RunStore
from engineer_wiki_web.settings import Settings


def _login_client(username: str, password: str) -> TestClient:
    client = TestClient(app, base_url="https://testserver")
    resp = client.post(
        "/api/v1/auth/login",
        headers={"Origin": "https://testserver"},
        json={"username": username, "password": password},
    )
    assert resp.status_code == 200, resp.text
    csrf = client.cookies.get("__Host-ewauth-csrf") or client.cookies.get("ewauth_csrf_dev")
    orig_request = client.request

    def with_csrf(method: str, url: str, *args, **kwargs):
        if method.upper() not in {"GET", "HEAD", "OPTIONS"}:
            headers = dict(kwargs.get("headers") or {})
            headers.setdefault("Origin", "https://testserver")
            if csrf:
                headers.setdefault("X-CSRF-Token", csrf)
            kwargs["headers"] = headers
        return orig_request(method, url, *args, **kwargs)

    client.request = with_csrf  # type: ignore[assignment]
    return client


def test_doctor_init_config_never_overwrites_and_reports_missing_admin_and_unimported_kb(
    tmp_path: Path,
):
    example = tmp_path / "config.example.yaml"
    example.write_text(
        yaml.safe_dump({
            "schema_version": 1,
            "workspace_root": ".",
            "knowledge_bases": [{
                "knowledge_base_id": "demo",
                "display_name": "Demo KB",
                "path": "wiki",
            }],
        }),
        encoding="utf-8",
    )
    config_path = tmp_path / "config.yaml"

    # Before init-config, doctor flags missing config as error.
    settings_missing = Settings(
        workspace_root=tmp_path.resolve(),
        config_path=config_path,
        config_display_path="config.yaml",
    )
    before = doctor.run_doctor(settings_missing, project_root=tmp_path)
    assert before["overall"] == "error"
    assert any(c["key"] == "config" and c["status"] == "error" for c in before["checks"])

    # init_config_from_example creates config.yaml and refuses to overwrite it.
    doctor.init_config_from_example(config_path, example)
    assert config_path.is_file()
    with pytest.raises(FileExistsError):
        doctor.init_config_from_example(config_path, example)

    # After creating config, doctor reports warnings for missing admin & unimported KB, no errors.
    settings_ok = Settings.from_config_path(config_path)
    after = doctor.run_doctor(settings_ok, project_root=tmp_path)
    by_key = {item["key"]: item for item in after["checks"]}
    assert by_key["config"]["status"] == "ok"
    assert by_key["admin_account"]["status"] == "warn"
    assert by_key["knowledge_bases"]["status"] == "warn"
    assert after["knowledge_bases"][0]["initialized"] is False

    # Creating an admin turns admin_account green.
    store = RunStore.for_workspace(tmp_path)
    LocalAuthStore(store).create_initial_admin("wiki.admin", "correct horse battery staple")
    with_admin = doctor.run_doctor(settings_ok, project_root=tmp_path)
    by_key_2 = {item["key"]: item for item in with_admin["checks"]}
    assert by_key_2["admin_account"]["status"] == "ok"


def test_doctor_cli_json_output_exits_zero_when_no_blocking_errors(
    tmp_path: Path, capsys,
):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump({"schema_version": 1, "workspace_root": ".", "knowledge_bases": []}),
        encoding="utf-8",
    )
    code = doctor.main(["--config", str(config_path), "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["error_count"] == 0


def test_launch_supports_api_port_skip_probe_and_serve_dist_without_node(
    tmp_path: Path, monkeypatch,
):
    args = Namespace(
        web_only=False,
        api_port=8088,
        frontend_port=15173,
        skip_probe=True,
        serve_dist=True,
        runtime="trae-acp",
    )
    settings = launch.Settings(
        workspace_root=tmp_path.resolve(),
        config_path=tmp_path / "config.yaml",
        config_display_path="config.yaml",
    )
    store = RunStore.for_workspace(tmp_path)
    started_commands: list[list[str]] = []
    checked_ports: list[int] = []

    monkeypatch.setattr(launch.Settings, "from_project", classmethod(lambda cls: settings))
    monkeypatch.setattr(launch, "_find_trae", lambda: None)
    # Prove --serve-dist works even when node is unavailable!
    monkeypatch.setattr(launch.shutil, "which", lambda _: None)
    monkeypatch.setattr(launch.Path, "is_file", lambda p: str(p).endswith("index.html"))
    monkeypatch.setattr(launch, "_check_port", lambda port: checked_ports.append(port))
    monkeypatch.setattr(launch, "load_config", lambda _: SimpleNamespace(config=SimpleNamespace(knowledge_bases=[])))
    monkeypatch.setattr(launch, "probe", lambda _: (_ for _ in ()).throw(AssertionError("probe must be skipped")))
    monkeypatch.setattr(launch, "web_run_store", lambda _: store)
    monkeypatch.setattr(launch, "_web_ready", lambda url: url == "http://127.0.0.1:8088")

    worker_id = None
    observed_env: dict[str, str | None] = {}

    def start(command, cwd, cleanup):
        nonlocal worker_id
        started_commands.append(list(command))
        if "uvicorn" in command:
            observed_env["serve_dist"] = os.environ.get("ENGINEER_WIKI_SERVE_DIST")
            observed_env["api_port"] = os.environ.get("ENGINEER_WIKI_API_PORT")
        if "engineer_wiki_web.query_worker" in command:
            worker_id = command[command.index("--worker-id") + 1]
        return SimpleNamespace(poll=lambda: None)

    def wait_for(ready, description, processes):
        if worker_id is None:
            assert ready()
            return
        store.announce_query_worker(worker_id)
        assert ready()
        raise KeyboardInterrupt

    monkeypatch.setattr(launch, "_start", start)
    monkeypatch.setattr(launch, "_wait_for", wait_for)
    monkeypatch.delenv("ENGINEER_WIKI_API_PORT", raising=False)
    monkeypatch.delenv("ENGINEER_WIKI_SERVE_DIST", raising=False)

    with pytest.raises(KeyboardInterrupt):
        launch.run(args)

    assert checked_ports == [8088]
    assert observed_env == {"serve_dist": "1", "api_port": "8088"}
    # ExitStack restores global os.environ cleanly after shutdown.
    assert "ENGINEER_WIKI_SERVE_DIST" not in os.environ
    assert "ENGINEER_WIKI_API_PORT" not in os.environ
    # Only uvicorn + query_worker started (no Vite node process!).
    assert any("uvicorn" in cmd and "8088" in cmd for cmd in started_commands)
    assert not any("vite.js" in " ".join(cmd) for cmd in started_commands)


def test_admin_kb_access_matrix_endpoint_enforces_acl_and_reflects_live_grants(
    tmp_path: Path, monkeypatch,
):
    import engineer_wiki_web.settings as settings_module

    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings_module, "DEFAULT_WORKSPACE_ROOT", Path("."))

    raw_dir = tmp_path / "raw" / "docs"
    raw_dir.mkdir(parents=True)
    (raw_dir / "guide.md").write_text("# Guide\n", encoding="utf-8")
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({
            "schema_version": 1,
            "workspace_root": ".",
            "knowledge_bases": [{
                "knowledge_base_id": "demo",
                "display_name": "Demo",
                "path": "wiki",
                "raw_sources": [{"id": "docs", "adapter": "filesystem", "location": "raw/docs"}],
            }],
        }),
        encoding="utf-8",
    )

    store = RunStore.for_workspace(tmp_path)
    auth = LocalAuthStore(store)
    acl = AuthorizationStore(store)
    admin_user = auth.create_initial_admin("wiki.admin", "correct horse battery staple")
    admin = Principal.from_user(admin_user)
    reader_user = auth.create_user(
        "bob.reader",
        "bob reader password 123",
        actor_principal_id=admin.principal_id,
        reason="Test reader",
    )
    acl.grant_role(admin, reader_user["user_id"], "demo", "reader", "grant reader")

    # Regular reader is denied access to the admin access matrix.
    reader_client = _login_client("bob.reader", "bob reader password 123")
    assert reader_client.get("/api/v1/admin/knowledge-bases/demo/access").status_code == 403

    # Admin reads initial matrix, grants raw.read + producer + kb.declassify, and sees live update.
    admin_client = _login_client("wiki.admin", "correct horse battery staple")
    initial = admin_client.get("/api/v1/admin/knowledge-bases/demo/access")
    assert initial.status_code == 200, initial.text
    matrix = initial.json()
    assert matrix["configured_raw_sources"] == [{"id": "docs", "adapter": "filesystem", "ref": None}]
    assert "location" not in json.dumps(matrix)

    assert admin_client.put(
        f"/api/v1/admin/knowledge-bases/demo/principals/{reader_user['user_id']}/roles",
        json={"role": "producer", "reason": "promote via admin console"},
    ).status_code == 200
    assert admin_client.put(
        f"/api/v1/admin/knowledge-bases/demo/principals/{reader_user['user_id']}/raw-sources/docs",
        json={"reason": "grant raw read via admin console"},
    ).status_code == 200
    assert admin_client.put(
        f"/api/v1/admin/knowledge-bases/demo/principals/{reader_user['user_id']}/permissions",
        json={"permission": "kb.declassify", "reason": "grant declassify"},
    ).status_code == 200

    updated = admin_client.get("/api/v1/admin/knowledge-bases/demo/access").json()
    bob_entry = next(item for item in updated["principals"] if item["username"] == "bob.reader")
    assert bob_entry["roles"] == ["producer", "reader"]
    assert bob_entry["raw_sources"] == ["docs"]
    assert bob_entry["special_permissions"] == ["kb.declassify"]
