import json

import pytest

from engineer_wiki_web.models import KnowledgeBase
from engineer_wiki_web.authorization import AuthorizationStore, Principal
from engineer_wiki_web.local_auth import LocalAuthStore
from engineer_wiki_web.query_worker import (
    HostStopUnconfirmed,
    QueryFailure,
    QueryWorker,
    TraeAcpHost,
    build_acp_command,
    make_prompt,
)
from engineer_wiki_web.reader import load_snapshot_data
from engineer_wiki_web.run_models import RunCreateRequest
from engineer_wiki_web.run_store import RunStore
from engineer_wiki_web.settings import Settings


def test_chat_prompt_uses_web_page_citations_without_markdown_footnotes():
    prompt = make_prompt("管理员界面有哪些页面？")

    assert "必须显式使用当前用户已安装的 TRAE Skill `wiki-query`" in prompt
    assert "无法发现或调用 `wiki-query`" in prompt
    assert "不要使用 Markdown 脚注标记" in prompt
    assert "Footnotes" in prompt
    assert "参考资料" in prompt
    assert "页面来源统一且仅通过 JSON 的 citations 字段返回" in prompt
    assert "Raw Source、Revision、代码路径或行号" in prompt



def _setup(tmp_path):
    kb = KnowledgeBase(knowledge_base_id="demo", display_name="Demo", path="knowledge/wiki")
    root = tmp_path / kb.path
    root.mkdir(parents=True)
    (root / "index.md").write_text("# Overview\n\nVisible", encoding="utf-8")
    (root / "log.md").write_text("# Maintenance log", encoding="utf-8")
    (root / "_meta").mkdir()
    (root / "_meta" / "private.md").write_text("Hidden metadata", encoding="utf-8")
    config = tmp_path / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"schema_version": 1, "workspace_root": ".", "knowledge_bases": [kb.model_dump()]}), encoding="utf-8")
    store = RunStore.for_workspace(tmp_path)
    user = LocalAuthStore(store).create_initial_admin("wiki.admin", "correct horse battery staple")
    principal = Principal.from_user(user)
    AuthorizationStore(store).grant_role(
        principal, user["user_id"], kb.knowledge_base_id, "reader",
        "Query Worker integration test",
    )
    store.test_principal = principal
    store.test_user = user
    return kb, store


def _worker(tmp_path, store, host, worker_id):
    settings = Settings(
        workspace_root=tmp_path.resolve(),
        config_path=tmp_path / "config.yaml",
        config_display_path="config.yaml",
    )
    return QueryWorker(tmp_path, store, host, worker_id, settings=settings)


def _enqueue(store, kb, key="query", snapshot_id=None):
    snapshot_id = snapshot_id or load_snapshot_data(kb, store.database_path.parents[2])["snapshot_id"]
    chat = store.create_chat(
        kb.knowledge_base_id, snapshot_id, owner_id=store.test_principal.principal_id,
    )
    request = RunCreateRequest.model_validate({
        "contract_version": "1", "idempotency_key": key, "knowledge_base_id": kb.knowledge_base_id,
        "operation": "query", "input": {"question": "介绍模块", "snapshot_id": snapshot_id, "chat_id": chat["chat_id"]},
    })
    return store.create_run(
        request, kb.model_dump(mode="json"), owner_id=store.test_principal.principal_id,
    )[0]


class Host:
    def __init__(self, answer=None, action=None):
        self.answer = answer or {"outcome": "PASS", "answer": "测试答案", "citations": [{"page_id": "index.md"}]}
        self.action = action
        self.views = []
        self.prompts = []

    def execute_chat(self, workspace, prompt, checkpoint, expected_session, on_preview):
        self.views.append(workspace)
        self.prompts.append(prompt)
        assert (workspace / "index.md").read_text(encoding="utf-8").endswith("Visible")
        assert not (workspace / "draft.md").exists()
        assert not (workspace / "log.md").exists()
        assert not (workspace / "_meta").exists()
        assert not (workspace / ".git").exists()
        index = json.loads((workspace / ".wiki-query-index.json").read_text(encoding="utf-8"))
        assert index[0]["path"] == "index.md"
        assert not (workspace / ".wiki-knowledge-index.json").exists()
        assert not (workspace / ".wiki-knowledge").exists()
        assert "Visible" not in prompt
        if self.action:
            self.action()
        checkpoint()
        return self.answer, "acp-test-session"


def test_directory_query_uses_only_reader_visible_view_and_binds_answer(tmp_path):
    kb, store = _setup(tmp_path)
    snap = load_snapshot_data(kb, tmp_path)
    run = _enqueue(store, kb, snapshot_id=snap["snapshot_id"])
    host = Host()
    result = _worker(tmp_path, store, host, "worker").run_once()
    assert result["run_id"] == run["run_id"]
    assert result["execution_status"] == "completed"
    assert result["query_result"]["answer"] == "测试答案"
    assert result["query_result"]["snapshot_id"] == snap["snapshot_id"]
    assert not host.views[0].exists()
    assert not (tmp_path / "runtime/workspaces").exists()
    assert "介绍模块" in host.prompts[0]
    assert RunStore.for_workspace(tmp_path).get_run(run["run_id"])["query_result"] == result["query_result"]
    citation = result["query_result"]["citations"][0]
    assert citation["page_id"] == snap["pages"][0]["page_id"]


@pytest.mark.parametrize("citation", [{"page_id": "hidden"}, {"page_id": "overview", "evidence_id": "fake"}])
def test_query_rejects_unknown_citations(tmp_path, citation):
    kb, store = _setup(tmp_path)
    _enqueue(store, kb)
    host = Host({"outcome": "PASS", "answer": "invalid", "citations": [citation]})
    result = _worker(tmp_path, store, host, "worker").run_once()
    assert result["execution_status"] == "failed"
    assert result["query_result"] is None
    assert not host.views[0].exists()


def test_cancel_does_not_publish_answer(tmp_path):
    kb, store = _setup(tmp_path)
    run = _enqueue(store, kb)
    host = Host(action=lambda: store.request_cancel(run["run_id"]))
    result = _worker(tmp_path, store, host, "worker").run_once()
    assert result["execution_status"] == "cancelled"
    assert result["query_result"] is None
    assert not host.views[0].exists()


def test_changed_snapshot_fails_before_agent(tmp_path):
    kb, store = _setup(tmp_path)
    snap = load_snapshot_data(kb, tmp_path)
    _enqueue(store, kb, snapshot_id=snap["snapshot_id"])
    (tmp_path / kb.path / "index.md").write_text("changed", encoding="utf-8")
    host = Host()
    result = _worker(tmp_path, store, host, "worker").run_once()
    assert result["execution_status"] == "failed"
    assert not host.views


def test_empty_view_blocks_without_agent(tmp_path):
    kb, store = _setup(tmp_path)
    (tmp_path / kb.path / "index.md").unlink()
    _enqueue(store, kb)
    host = Host()
    result = _worker(tmp_path, store, host, "worker").run_once()
    assert result["execution_status"] == "completed"
    assert result["query_result"]["outcome"] == "BLOCKED"
    assert not host.views


def test_unconfirmed_stop_does_not_ack_cancel(tmp_path):
    import shutil

    kb, store = _setup(tmp_path)
    run = _enqueue(store, kb)
    view = store.database_path.parent / "chat-views" / run["request"]["input"]["chat_id"]

    class UncertainHost:
        def execute_chat(self, workspace, prompt, checkpoint, expected_session, on_preview):
            store.request_cancel(run["run_id"])
            raise HostStopUnconfirmed("unknown")

    try:
        with pytest.raises(HostStopUnconfirmed):
            _worker(tmp_path, store, UncertainHost(), "worker").run_once()
        assert store.get_run(run["run_id"])["execution_status"] == "cancel_requested"
        assert store.get_run(run["run_id"])["query_result"] is None
        assert view.exists()
    finally:
        for path in view.iterdir():
            if path.is_file():
                path.chmod(0o600)
        shutil.rmtree(view)


def test_read_only_launch_command_and_check_for_missing_cli(monkeypatch, capsys):
    import sys
    from engineer_wiki_web.query_worker import main

    assert build_acp_command("traecli") == [
        "traecli", "--sandbox", "read-only", "--permission-mode", "default", "acp", "serve",
    ]
    monkeypatch.setattr(sys, "argv", ["query_worker", "--help"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    assert "--adapter" not in help_text
    assert "--external-isolation-confirmed" not in help_text
    monkeypatch.setattr("engineer_wiki_web.query_worker.shutil.which", lambda _: None)
    monkeypatch.setattr(sys, "argv", ["query_worker"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert "找不到 traecli" in capsys.readouterr().err


def test_session_persistence_failure_does_not_stop_worker(tmp_path):
    from engineer_wiki_web.acp_process import SessionPersistenceError

    kb, store = _setup(tmp_path)
    first = _enqueue(store, kb, key="first")

    class FailingOnce(Host):
        def execute_chat(self, workspace, prompt, checkpoint, expected_session, on_preview):
            if not self.views:
                self.views.append(workspace)
                raise SessionPersistenceError("会话持久化无法保证")
            return super().execute_chat(workspace, prompt, checkpoint, expected_session, on_preview)

    host = FailingOnce()
    worker = _worker(tmp_path, store, host, "worker")
    assert worker.run_once()["execution_status"] == "failed"
    assert not host.views[0].exists()
    chat = store.get_chat(first["request"]["input"]["chat_id"])
    assert not chat["can_continue"]
    assert "持久化" in chat["turns"][0]["failure_message"]
    _enqueue(store, kb, key="second")
    assert worker.run_once()["execution_status"] == "completed"
    assert store.query_worker_available()


@pytest.mark.parametrize("change", ["deleted", "moved", "invalid"])
def test_queued_turn_revalidates_current_config(tmp_path, change):
    kb, store = _setup(tmp_path)
    run = _enqueue(store, kb)
    config = tmp_path / "config.yaml"
    if change == "deleted":
        config.write_text('{"schema_version":1,"workspace_root":".","knowledge_bases":[]}', encoding="utf-8")
    elif change == "moved":
        config.write_text(json.dumps({"schema_version": 1, "workspace_root": ".", "knowledge_bases": [
            {**kb.model_dump(), "path": "knowledge/other"}]}), encoding="utf-8")
    else:
        config.write_text("invalid: [", encoding="utf-8")
    host = Host()
    assert _worker(tmp_path, store, host, "worker").run_once()["execution_status"] == "failed"
    assert not host.views
    assert "知识库" in store.get_chat(run["request"]["input"]["chat_id"])["turns"][0]["failure_message"]


def test_config_revoked_during_turn_does_not_publish_answer(tmp_path):
    kb, store = _setup(tmp_path)
    run = _enqueue(store, kb)
    config = tmp_path / "config.yaml"
    host = Host(action=lambda: config.unlink())
    result = _worker(tmp_path, store, host, "worker").run_once()
    assert result["execution_status"] == "failed"
    assert result["query_result"] is None
    assert not host.views[0].exists()


def test_cleanup_failure_does_not_stop_worker(tmp_path, monkeypatch):
    import engineer_wiki_web.query_worker as module

    kb, store = _setup(tmp_path)
    _enqueue(store, kb, key="first")
    real_cleanup = module.cleanup_view
    host = Host()
    worker = _worker(tmp_path, store, host, "worker")

    def fail_cleanup(view):
        raise PermissionError("locked")

    monkeypatch.setattr(module, "cleanup_view", fail_cleanup)
    assert worker.run_once()["execution_status"] == "failed"
    assert host.views[0].exists()
    monkeypatch.setattr(module, "cleanup_view", real_cleanup)
    real_cleanup(host.views[0])
    _enqueue(store, kb, key="second")
    assert worker.run_once()["execution_status"] == "completed"


def test_keyboard_interrupt_retains_view_until_process_stop_can_be_checked(tmp_path):
    from engineer_wiki_web.query_worker import cleanup_view

    kb, store = _setup(tmp_path)
    _enqueue(store, kb)

    def interrupt():
        raise KeyboardInterrupt()

    host = Host(action=interrupt)
    worker = _worker(tmp_path, store, host, "worker")
    try:
        with pytest.raises(KeyboardInterrupt):
            worker.run_once()
        assert host.views[0].exists()
        assert not store.query_worker_available()
    finally:
        if host.views:
            cleanup_view(host.views[0])


def _available_skill_discovery():
    return {
        "skills": [
            {"name": "wiki-query", "status": "available", "message": "已发现"},
            {"name": "wiki-deepquery", "status": "missing", "message": "未安装"},
        ],
    }


def test_trae_acp_host_fails_closed_when_wiki_query_skill_is_missing(tmp_path, monkeypatch):
    import engineer_wiki_web.query_worker as module

    called = False

    async def fake_run_turn(command, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("ACP must not start without wiki-query")

    monkeypatch.setattr(module.shutil, "which", lambda _: "traecli")
    monkeypatch.setattr(module, "run_turn", fake_run_turn)
    monkeypatch.setattr(module, "discover_skills", lambda: {
        "skills": [{"name": "wiki-query", "status": "missing", "message": "未安装"}],
    })
    host = TraeAcpHost()

    with pytest.raises(QueryFailure, match="无法调用 wiki-query Skill"):
        host.execute_chat(tmp_path, "原始问题", lambda: None, None, lambda _preview: None)

    assert called is False


def test_trae_acp_host_repairs_invalid_json_once_in_same_session(tmp_path, monkeypatch):
    import engineer_wiki_web.query_worker as module

    answer = {
        "outcome": "PASS",
        "answer": "结构化知识回答",
        "citations": [{
            "page_id": "index.md",
        }],
    }
    responses = [
        ("not-json", "acp-session"),
        (json.dumps(answer, ensure_ascii=False), "acp-session"),
    ]
    calls = []

    async def fake_run_turn(command, **kwargs):
        calls.append((command, kwargs.copy()))
        return responses.pop(0)

    monkeypatch.setattr(module.shutil, "which", lambda _: "traecli")
    monkeypatch.setattr(module, "run_turn", fake_run_turn)
    monkeypatch.setattr(module, "discover_skills", _available_skill_discovery)
    host = TraeAcpHost()
    result, session_id = host.execute_chat(
        tmp_path, "原始问题", lambda: None, None, lambda _preview: None,
    )

    assert result == answer
    assert session_id == "acp-session"
    assert len(calls) == 2
    assert calls[0][1]["prompt"] == "原始问题"
    assert calls[1][1]["expected_session"] == "acp-session"
    repair_prompt = calls[1][1]["prompt"]
    assert "只修复 JSON 语法和格式" in repair_prompt
    assert '"page_id"' in repair_prompt
    assert "claim_ids" not in repair_prompt and "evidence_ids" not in repair_prompt
    assert "原样保留" in repair_prompt


def test_trae_acp_host_stops_after_one_failed_json_repair(tmp_path, monkeypatch):
    import engineer_wiki_web.query_worker as module

    responses = [("not-json", "acp-session"), ("still-not-json", "acp-session")]
    calls = []

    async def fake_run_turn(command, **kwargs):
        calls.append(kwargs.copy())
        return responses.pop(0)

    monkeypatch.setattr(module.shutil, "which", lambda _: "traecli")
    monkeypatch.setattr(module, "run_turn", fake_run_turn)
    monkeypatch.setattr(module, "discover_skills", _available_skill_discovery)
    host = TraeAcpHost()

    with pytest.raises(QueryFailure, match="一次格式修复后"):
        host.execute_chat(tmp_path, "原始问题", lambda: None, None, lambda _preview: None)

    assert len(calls) == 2
    assert calls[1]["expected_session"] == "acp-session"


def test_query_worker_stops_when_kb_read_role_is_revoked_during_acp(tmp_path):
    kb, store = _setup(tmp_path)
    run = _enqueue(store, kb, key="revoked-reader")
    host = Host(action=lambda: AuthorizationStore(store).revoke_role(
        store.test_principal, store.test_user["user_id"], kb.knowledge_base_id,
        "reader", "Reader access revoked during query",
    ))

    result = _worker(tmp_path, store, host, "worker").run_once()

    assert result["run_id"] == run["run_id"]
    assert result["execution_status"] == "failed"
    events = store.list_events(run["run_id"])["events"]
    assert any("读取权限已撤销" in event["message"] for event in events)
    assert all(not view.exists() for view in host.views)
