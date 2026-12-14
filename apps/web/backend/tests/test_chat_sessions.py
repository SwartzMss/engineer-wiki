from pathlib import Path

import pytest

from engineer_wiki_web.acp_client import answer_preview
from engineer_wiki_web.reader import load_snapshot_data
from engineer_wiki_web.run_models import RunCreateRequest
from engineer_wiki_web.run_store import RunStateConflict, RunStore
from test_query_worker import _setup, _worker


def _request(kb, chat, key, question="介绍模块"):
    return RunCreateRequest.model_validate({
        "contract_version": "1", "idempotency_key": key,
        "knowledge_base_id": kb.knowledge_base_id, "operation": "query",
        "input": {"question": question, "snapshot_id": chat["snapshot_id"], "chat_id": chat["chat_id"]},
    })


class Host:
    def __init__(self, store, chat_id):
        self.store = store
        self.chat_id = chat_id
        self.calls = []

    def execute_chat(self, workspace, prompt, checkpoint, expected_session, on_preview):
        assert (workspace / "index.md").is_file()
        self.calls.append((str(workspace), expected_session, prompt))
        checkpoint()
        on_preview("暂定答案")
        chat = self.store.get_chat(self.chat_id)
        assert chat["turns"][-1]["preview"] == "暂定答案"
        return {"outcome": "PASS", "answer": "测试答案", "citations": [{"page_id": "index.md"}]}, "acp-session"


def test_chat_turns_resume_same_session_and_cwd(tmp_path):
    kb, store = _setup(tmp_path)
    snapshot = load_snapshot_data(kb, tmp_path)
    chat = store.create_chat(
        kb.knowledge_base_id, snapshot["snapshot_id"],
        owner_id=store.test_principal.principal_id,
    )
    cid = chat["chat_id"]
    host = Host(store, cid)
    request = _request(kb, chat, "first")
    first, created = store.create_run(
        request, kb.model_dump(mode="json"), owner_id=store.test_principal.principal_id,
    )
    assert created
    duplicate, created = store.create_run(
        request, kb.model_dump(mode="json"), owner_id=store.test_principal.principal_id,
    )
    assert not created and duplicate["run_id"] == first["run_id"]
    with pytest.raises(RunStateConflict, match="执行中的问题"):
        store.create_run(
            _request(kb, chat, "parallel"), kb.model_dump(mode="json"),
            owner_id=store.test_principal.principal_id,
        )
    worker = _worker(tmp_path, store, host, "worker")
    assert worker.run_once()["execution_status"] == "completed"
    assert not Path(host.calls[0][0]).exists()
    assert host.calls[0][1] is None
    principal = store.test_principal
    store = RunStore.for_workspace(tmp_path)
    store.test_principal = principal
    persisted = store.get_chat(cid)
    assert persisted["can_continue"] and len(persisted["turns"]) == 1
    assert persisted["turns"][0]["preview"] == ""
    assert "acp_session_id" not in persisted["turns"][0]
    second, _ = store.create_run(
        _request(kb, chat, "second", "继续解释"), kb.model_dump(mode="json"),
        owner_id=store.test_principal.principal_id,
    )
    assert _worker(tmp_path, store, host, "worker-2").run_once()["run_id"] == second["run_id"]
    assert host.calls[1][0] == host.calls[0][0]
    assert host.calls[1][1] == "acp-session"
    assert "继续解释" in host.calls[1][2]
    assert not Path(host.calls[1][0]).exists()
    persisted = store.get_chat(cid)
    assert [r["turn"] for r in persisted["turns"]] == [1, 2]
    assert persisted["can_continue"]
    assert store.list_chats(kb.knowledge_base_id)[0]["title"] == "介绍模块"


def test_cancelled_turn_cannot_resume_and_snapshot_is_pinned(tmp_path):
    kb, store = _setup(tmp_path)
    chat = store.create_chat(
        kb.knowledge_base_id, "a" * 64, owner_id=store.test_principal.principal_id,
    )
    bad = _request(kb, {**chat, "snapshot_id": "b" * 64}, "bad")
    with pytest.raises(RunStateConflict) as error:
        store.create_run(
            bad, kb.model_dump(mode="json"), owner_id=store.test_principal.principal_id,
        )
    assert error.value.code == "CHAT_SNAPSHOT_CHANGED"
    run, _ = store.create_run(
        _request(kb, chat, "first"), kb.model_dump(mode="json"),
        owner_id=store.test_principal.principal_id,
    )
    store.request_cancel(run["run_id"])
    assert not store.get_chat(chat["chat_id"])["can_continue"]
    with pytest.raises(RunStateConflict) as error:
        store.create_run(
            _request(kb, chat, "next"), kb.model_dump(mode="json"),
            owner_id=store.test_principal.principal_id,
        )
    assert error.value.code == "CHAT_NOT_RESUMABLE"


def test_chat_api_lists_history_and_checks_snapshot(tmp_path, monkeypatch):
    from test_directory_reader import _client, _kb, _write

    _write(tmp_path / _kb().path, "index.md", "# Wiki")
    client = _client(tmp_path, monkeypatch)
    base = "/api/v1/knowledge-bases/demo"
    snap = client.get(base + "/snapshot").json()["snapshot_id"]
    assert client.post(base + "/chats", json={"snapshot_id": "0" * 64}).status_code == 409
    response = client.post(base + "/chats", json={"snapshot_id": snap})
    assert response.status_code == 201
    chat = response.json()
    payload = {"contract_version": "1", "idempotency_key": "chat-api",
               "knowledge_base_id": "demo", "operation": "query",
               "input": {"question": "test", "snapshot_id": snap, "chat_id": chat["chat_id"]}}
    assert client.post("/api/v1/runs", json=payload).status_code == 202
    history = client.get("/api/v1/chats/" + chat["chat_id"]).json()
    assert history["active"] and history["turns"][0]["request"]["input"]["question"] == "test"
    assert client.get(base + "/chats").json()["chats"][0]["title"] == "test"
    payload["idempotency_key"] = "parallel-api"
    assert client.post("/api/v1/runs", json=payload).status_code == 409


def test_preview_decodes_only_answer_and_complete_escapes():
    assert answer_preview('{"outcome":"PASS","answer":"hello\\nworld') == "hello\nworld"
    assert answer_preview('{"outcome":"PASS","answer":"a\\u4e') == "a"
    assert answer_preview('{"outcome":"PASS","answer":"a\\ud83d\\ude00') == "a😀"
    assert answer_preview('{"outcome":"PASS","answer":"done","citations":[]}') == "done"
    assert answer_preview('thinking... {"outcome":"PASS","answer":"secret') == ""


def test_web_poll_interrupts_expired_worker_without_new_worker(tmp_path, monkeypatch):
    import sqlite3
    from test_directory_reader import _client, _kb, _write

    _write(tmp_path / _kb().path, "index.md", "# Wiki")
    client = _client(tmp_path, monkeypatch)
    base = "/api/v1/knowledge-bases/demo"
    snap = client.get(base + "/snapshot").json()["snapshot_id"]
    chat = client.post(base + "/chats", json={"snapshot_id": snap}).json()
    payload = {"contract_version": "1", "idempotency_key": "expired",
               "knowledge_base_id": "demo", "operation": "query",
               "input": {"question": "test", "snapshot_id": snap, "chat_id": chat["chat_id"]}}
    run = client.post("/api/v1/runs", json=payload).json()
    store = RunStore.for_workspace(tmp_path)
    store.claim_next_run("dead-worker")
    store.mark_running(run["run_id"], "dead-worker")
    with sqlite3.connect(store.database_path) as db:
        db.execute("UPDATE runs SET lease_expires_at='2000-01-01T00:00:00.000Z' WHERE run_id=?", (run["run_id"],))
    status = client.get("/api/v1/chats/" + chat["chat_id"]).json()
    assert not status["active"]
    assert not status["can_continue"]
    assert status["turns"][0]["execution_status"] == "interrupted"
    assert "租约过期" in status["turns"][0]["failure_message"]
    assert client.get("/api/v1/runs/" + run["run_id"]).json()["execution_status"] == "interrupted"


def test_chat_poll_returns_only_unfinished_suffix_and_resets_invalid_cursor(tmp_path):
    kb, store = _setup(tmp_path)
    snapshot = load_snapshot_data(kb, tmp_path)
    chat = store.create_chat(
        kb.knowledge_base_id, snapshot["snapshot_id"],
        owner_id=store.test_principal.principal_id,
    )
    cid = chat["chat_id"]
    first, _ = store.create_run(
        _request(kb, chat, "first"), kb.model_dump(mode="json"),
        owner_id=store.test_principal.principal_id,
    )
    host = Host(store, cid)
    assert _worker(tmp_path, store, host, "worker").run_once()["execution_status"] == "completed"
    full = store.get_chat(cid)
    assert full["turn_count"] == 1
    assert full["after_turn"] == 0
    assert full["turns"][0]["run_id"] == first["run_id"]
    delta = store.get_chat(cid, after_turn=1)
    assert delta["turns"] == []
    assert delta["turn_count"] == 1 and delta["can_continue"]
    second, _ = store.create_run(
        _request(kb, chat, "second"), kb.model_dump(mode="json"),
        owner_id=store.test_principal.principal_id,
    )
    delta = store.get_chat(cid, after_turn=1)
    assert delta["active"] and not delta["can_continue"]
    assert [r["run_id"] for r in delta["turns"]] == [second["run_id"]]
    assert store.get_chat(cid, after_turn=2)["after_turn"] == 0
    assert store.get_chat(cid, after_turn=99)["after_turn"] == 0
    assert _worker(tmp_path, store, host, "worker-2").run_once()["execution_status"] == "completed"
    delta = store.get_chat(cid, after_turn=1)
    assert delta["turns"][0]["execution_status"] == "completed"
    assert delta["can_continue"]
    assert store.get_chat(cid, after_turn=2)["turns"] == []


def test_chat_delta_api_validates_cursor(tmp_path, monkeypatch):
    from test_directory_reader import _client, _kb, _write

    _write(tmp_path / _kb().path, "index.md", "# Wiki")
    client = _client(tmp_path, monkeypatch)
    base = "/api/v1/knowledge-bases/demo"
    snapshot_id = client.get(base + "/snapshot").json()["snapshot_id"]
    chat = client.post(base + "/chats", json={"snapshot_id": snapshot_id}).json()
    url = "/api/v1/chats/" + chat["chat_id"]
    assert client.get(url, params={"after_turn": 101}).status_code == 422
    assert client.get(url, params={"after_turn": -1}).status_code == 422
    response = client.get(url, params={"after_turn": 1}).json()
    assert response["after_turn"] == 0
    assert response["turn_count"] == 0
    assert response["turns"] == []
