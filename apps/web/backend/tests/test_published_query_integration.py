from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from engineer_wiki_web.deepquery_worker import DeepQueryWorker, make_deepquery_prompt
from engineer_wiki_web.production_worker import (
    make_file_followup_prompt,
    make_production_prompt,
    make_review_prompt,
    make_search_followup_prompt,
)
from engineer_wiki_web.query_contract import bind_answer
from engineer_wiki_web.query_worker import QueryWorker
from engineer_wiki_web.run_store import web_run_store
from engineer_wiki_web.settings import Settings


def _configure_published_workspace(tmp_path: Path, monkeypatch) -> Settings:
    import engineer_wiki_web.settings as settings_module

    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings_module, "DEFAULT_WORKSPACE_ROOT", Path("."))

    wiki = tmp_path / "knowledge" / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "index.md").write_text(
        "# Startup Behavior\n\nDefault startup timeout is 500 ms.\n",
        encoding="utf-8",
    )
    raw = tmp_path / "raw" / "src"
    raw.mkdir(parents=True)
    (raw / "startup.cpp").write_text(
        "constexpr int kStartupTimeoutMs = 500;\n"
        "bool waitForReady() { return true; }\n",
        encoding="utf-8",
    )
    config = {
        "schema_version": 1,
        "workspace_root": ".",
        "knowledge_bases": [{
            "knowledge_base_id": "demo",
            "display_name": "Demo Published Wiki",
            "path": "knowledge/wiki",
            "raw_sources": [{
                "id": "demo-src",
                "adapter": "filesystem",
                "location": "raw",
            }],
        }],
    }
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(config, sort_keys=False),
        encoding="utf-8",
    )
    return Settings(
        workspace_root=tmp_path.resolve(),
        config_path=tmp_path / "config.yaml",
        config_display_path="config.yaml",
    )


class _FakeQueryHost:
    def __init__(self):
        self.sessions: list[str | None] = []

    def execute_chat(self, workspace, prompt, checkpoint, expected_session, on_preview):
        self.sessions.append(expected_session)
        assert (workspace / "index.md").is_file()
        assert not (workspace / "raw").exists()
        checkpoint()
        return (
            {
                "outcome": "PASS",
                "answer": "默认启动超时为 500 ms。",
                "citations": [{"page_id": "index.md"}],
            },
            expected_session or "acp-published-session-1",
        )


class _FakeDeepQueryHost:
    def __init__(self):
        self.turns = 0

    def execute(self, workspace, prompt, checkpoint, expected_session=None):
        self.turns += 1
        checkpoint()
        if self.turns == 1:
            return (
                {
                    "status": "need_files",
                    "files": [{"source_id": "demo-src", "path": "src/startup.cpp"}],
                    "reason": "Inspect startup timeout constant",
                },
                "acp-dq-session-1",
            )
        manifest = json.loads((workspace / "raw" / "deepquery-manifest.json").read_text(encoding="utf-8"))
        revision = manifest["sources"][0]["revision"]
        return (
            {
                "outcome": "PASS",
                "answer": "源码定义了 `kStartupTimeoutMs = 500` 和 `waitForReady`。",
                "citations": [{
                    "source_id": "demo-src",
                    "revision": revision,
                    "path": "src/startup.cpp",
                    "line_start": 1,
                    "line_end": 2,
                }],
            },
            expected_session or "acp-dq-session-1",
        )


def test_published_query_end_to_end_via_api_and_query_worker(tmp_path: Path, monkeypatch):
    settings = _configure_published_workspace(tmp_path, monkeypatch)
    from test_auth_helpers import authenticated_client

    client = authenticated_client(tmp_path, username="wiki.reader", role="reader", raw_access=True)
    snapshot = client.get("/api/v1/knowledge-bases/demo/snapshot").json()
    snapshot_id = snapshot["snapshot_id"]
    assert snapshot_id.startswith("sha256:")

    chat_resp = client.post("/api/v1/knowledge-bases/demo/chats", json={"snapshot_id": snapshot_id})
    assert chat_resp.status_code == 201, chat_resp.text
    chat = chat_resp.json()
    assert chat["visibility_manifest_id"] is not None

    run_resp = client.post(
        "/api/v1/runs",
        json={
            "contract_version": "1",
            "idempotency_key": "pub-query-turn-1",
            "knowledge_base_id": "demo",
            "operation": "query",
            "input": {
                "question": "默认启动超时是多少？",
                "snapshot_id": snapshot_id,
                "chat_id": chat["chat_id"],
            },
        },
    )
    assert run_resp.status_code == 202, run_resp.text
    run_id = run_resp.json()["run_id"]

    store = web_run_store(tmp_path.resolve())
    host = _FakeQueryHost()
    worker = QueryWorker(tmp_path.resolve(), store, host, "worker-pub-query", settings=settings)
    completed = worker.run_once()
    assert completed is not None
    assert completed["run_id"] == run_id
    assert completed["execution_status"] == "completed"
    assert completed["outcome"] == "PASS"
    assert completed["query_result"]["snapshot_id"] == snapshot_id
    assert completed["query_result"]["visibility_manifest_id"] == chat["visibility_manifest_id"]
    assert len(completed["query_result"]["citations"]) == 1
    assert completed["query_result"]["citations"][0]["snapshot_id"] == snapshot_id

    # Turn 2 continues the same ACP session on the same pinned Published Snapshot.
    run2_resp = client.post(
        "/api/v1/runs",
        json={
            "contract_version": "1",
            "idempotency_key": "pub-query-turn-2",
            "knowledge_base_id": "demo",
            "operation": "query",
            "input": {
                "question": "继续确认单位",
                "snapshot_id": snapshot_id,
                "chat_id": chat["chat_id"],
            },
        },
    )
    assert run2_resp.status_code == 202, run2_resp.text
    completed2 = worker.run_once()
    assert completed2 is not None
    assert completed2["execution_status"] == "completed"
    assert host.sessions == [None, "acp-published-session-1"]


def test_published_query_still_rejects_configured_path_drift(tmp_path: Path, monkeypatch):
    settings = _configure_published_workspace(tmp_path, monkeypatch)
    from test_auth_helpers import authenticated_client

    client = authenticated_client(tmp_path, username="wiki.reader", role="reader", raw_access=True)
    snapshot_id = client.get("/api/v1/knowledge-bases/demo/snapshot").json()["snapshot_id"]
    chat_id = client.post("/api/v1/knowledge-bases/demo/chats", json={"snapshot_id": snapshot_id}).json()["chat_id"]
    run_resp = client.post(
        "/api/v1/runs",
        json={
            "contract_version": "1",
            "idempotency_key": "pub-query-drift",
            "knowledge_base_id": "demo",
            "operation": "query",
            "input": {
                "question": "测试路径漂移校验",
                "snapshot_id": snapshot_id,
                "chat_id": chat_id,
            },
        },
    )
    assert run_resp.status_code == 202, run_resp.text

    # Mutate configured path in config.yaml after enqueue; Worker must reject.
    cfg_data = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    cfg_data["knowledge_bases"][0]["path"] = "knowledge/other-wiki"
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg_data, sort_keys=False), encoding="utf-8")

    store = web_run_store(tmp_path.resolve())
    worker = QueryWorker(tmp_path.resolve(), store, _FakeQueryHost(), "worker-pub-drift", settings=settings)
    failed = worker.run_once()
    assert failed is not None
    assert failed["execution_status"] == "failed"


def test_published_deepquery_end_to_end_via_api_and_worker(tmp_path: Path, monkeypatch):
    import engineer_wiki_web.deepquery as deepquery_module

    settings = _configure_published_workspace(tmp_path, monkeypatch)
    monkeypatch.setattr(
        deepquery_module,
        "discover_skills",
        lambda: {
            "runtime": "trae-acp",
            "agent_load_state": "unknown",
            "skills": [{
                "name": "wiki-deepquery",
                "status": "available",
                "installed": True,
                "scopes": ["trae-global"],
                "fingerprint": "a" * 64,
                "description": "test",
                "message": "ok",
            }],
        },
    )
    from test_auth_helpers import authenticated_client

    client = authenticated_client(tmp_path, username="wiki.reader", role="reader", raw_access=True)
    snapshot = client.get("/api/v1/knowledge-bases/demo/snapshot").json()
    snapshot_id = snapshot["snapshot_id"]

    run_resp = client.post(
        "/api/v1/runs",
        json={
            "contract_version": "1",
            "idempotency_key": "pub-deepquery-1",
            "knowledge_base_id": "demo",
            "operation": "deepquery",
            "input": {
                "question": "检查 src/startup.cpp 中的常量名",
                "snapshot_id": snapshot_id,
            },
        },
    )
    assert run_resp.status_code == 202, run_resp.text
    run_id = run_resp.json()["run_id"]

    store = web_run_store(tmp_path.resolve())
    worker = DeepQueryWorker(
        tmp_path.resolve(), store, _FakeDeepQueryHost(), "worker-pub-dq", settings=settings
    )
    completed = worker.run_once()
    assert completed is not None
    assert completed["run_id"] == run_id
    assert completed["execution_status"] == "completed"
    assert completed["outcome"] == "PASS"
    assert completed["query_result"]["wiki_snapshot_id"] == snapshot_id
    assert completed["query_result"]["citations"][0]["verified"] is True
    assert completed["query_result"]["citations"][0]["path"] == "src/startup.cpp"


def test_query_contract_bind_answer_accepts_sha256_prefixed_snapshot_id():
    published_snapshot_id = "sha256:" + "b" * 64
    snapshot = {
        "snapshot_id": published_snapshot_id,
        "page_details": {
            "page-1": {"page_id": "page-1", "path": "index.md", "title": "Index", "markdown": "body"},
        },
    }
    bound = bind_answer(
        {"outcome": "PASS", "answer": "OK", "citations": [{"page_id": "index.md"}]},
        snapshot,
    )
    assert bound.snapshot_id == published_snapshot_id

    bad_snapshot = {**snapshot, "snapshot_id": "md5:" + "b" * 64}
    with pytest.raises(ValueError):
        bind_answer({"outcome": "PASS", "answer": "OK", "citations": [{"page_id": "index.md"}]}, bad_snapshot)


def test_worker_prompts_include_readonly_review_and_search_guards():
    review_prompt = make_review_prompt("sha256:" + "a" * 64, "sha256:" + "b" * 64)
    assert "不要运行 shell / 终端命令" in review_prompt
    assert "不要请求额外权限" in review_prompt

    from engineer_wiki_web.models import KnowledgeBase

    kb = KnowledgeBase(knowledge_base_id="demo", display_name="Demo", path="knowledge/wiki")
    prod_prompt = make_production_prompt(
        "ingest",
        {"goal": "Document startup", "selected_paths": ["architecture/startup.md"]},
        kb,
        "sha256:" + "a" * 64,
        {"sources": []},
    )
    assert "至少 1 个字符" in prod_prompt
    assert "不要重复请求已经读取过的文件" in prod_prompt

    search_followup = make_search_followup_prompt(
        [{"source_id": "demo-src", "matches": []}],
        loaded_paths={("demo-src", "src/startup.cpp")},
    )
    assert "src/startup.cpp" in search_followup
    assert "严禁在 need_files 中重复请求" in search_followup

    file_followup = make_file_followup_prompt([{"source_id": "demo-src", "path": "src/startup.cpp"}], "inspect")
    assert "不得重复请求已读取文件" in file_followup

    dq_prompt = make_deepquery_prompt(
        "检查启动超时",
        "sha256:" + "a" * 64,
        {"snapshot_id": "c" * 64, "knowledge_base_id": "demo", "sources": []},
    )
    assert "不要请求额外权限" in dq_prompt
    assert "不要重复请求已经物化的文件" in dq_prompt
