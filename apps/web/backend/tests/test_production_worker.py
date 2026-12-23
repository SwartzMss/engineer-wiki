from pathlib import Path

import pytest
from pydantic import ValidationError

from engineer_wiki_web.production_worker import (
    ProductionFileBatch,
    ProductionFileRequest,
    ProductionReviewResult,
    _acp_command,
    _safe_relative,
    make_production_prompt,
)
from engineer_wiki_web.models import KnowledgeBase


def test_raw_file_request_rejects_traversal_and_windows_absolute_paths():
    for value in ("../secret.txt", "C:/secret.txt", "/etc/passwd", "a\\..\\secret", "a//b.txt"):
        with pytest.raises((ValueError, ValidationError)):
            ProductionFileRequest(source_id="source-a", path=value)


def test_raw_file_request_accepts_canonical_posix_relative_path():
    request = ProductionFileRequest(source_id="source-a", path="src/启动流程.md")
    assert request.path == "src/启动流程.md"
    assert _safe_relative("src/main.cpp", "path") == "src/main.cpp"


def test_raw_file_batch_rejects_duplicate_fields_and_empty_requests():
    with pytest.raises(ValidationError):
        ProductionFileBatch.model_validate({"status": "need_files", "files": []})


def test_production_prompt_unwraps_server_job_request():
    knowledge_base = KnowledgeBase.model_validate({
        "knowledge_base_id": "demo",
        "display_name": "Demo Wiki",
        "path": "knowledge/wiki",
        "raw_sources": [{
            "id": "source-a",
            "adapter": "filesystem",
            "location": "raw/source-a",
        }],
    })
    prompt = make_production_prompt(
        "update",
        {
            "contract_version": "1",
            "knowledge_base_id": "demo",
            "operation": "update",
            "request": {
                "goal": "更新启动主流程",
                "selected_paths": ["startup.md"],
            },
        },
        knowledge_base,
        "sha256:" + "a" * 64,
        {
            "sources": [{
                "id": "source-a",
                "adapter": "filesystem",
                "revision": "sha256:" + "b" * 64,
                "file_count": 2,
                "total_bytes": 128,
            }],
        },
    )
    assert "更新启动主流程" in prompt
    assert "startup.md" in prompt
    assert "wiki-update" in prompt


def test_acp_command_uses_workspace_write_only_for_candidate_generation():
    executable = "traecli"
    assert _acp_command(executable, read_only=False) == [
        executable, "--sandbox", "workspace-write", "--permission-mode", "auto", "acp", "serve"
    ]
    assert _acp_command(executable, read_only=True) == [
        executable, "--sandbox", "read-only", "--permission-mode", "default", "acp", "serve"
    ]


def test_ai_review_contract_rejects_unknown_fields():
    result = ProductionReviewResult.model_validate({
        "status": "complete",
        "outcome": "REVISE",
        "summary": "需要补充证据",
        "findings": [{
            "severity": "major",
            "path": "startup.md",
            "message": "关键流程缺少来源定位",
        }],
    })
    assert result.outcome == "REVISE"
    with pytest.raises(ValidationError):
        ProductionReviewResult.model_validate({
            "status": "complete",
            "outcome": "PASS",
            "summary": "ok",
            "unexpected": True,
        })


def test_review_prompt_mentions_review_manifest_and_readonly_boundaries():
    from engineer_wiki_web.production_worker import REVIEW_MANIFEST_FILE, make_review_prompt

    prompt = make_review_prompt("sha256:" + "a" * 64, "sha256:" + "b" * 64)
    assert f"./{REVIEW_MANIFEST_FILE}" in prompt
    assert "不要运行 shell / 终端命令" in prompt
    assert "不要请求额外权限" in prompt
    assert "孤儿页面" in prompt


def test_trae_production_host_execute_repairs_invalid_json_once_in_same_session(tmp_path, monkeypatch):
    import json
    import engineer_wiki_web.production_worker as module

    repaired = {"status": "complete", "summary": "已写入候选页面", "limitations": []}
    responses = [
        ("Done editing!\n" + json.dumps(repaired, ensure_ascii=False) + "\nThanks.", "prod-sess-1"),
        (json.dumps(repaired, ensure_ascii=False), "prod-sess-1"),
    ]
    calls = []
    started_cb = lambda *_a: None
    stopped_cb = lambda *_a: None

    async def fake_run_turn(command, **kwargs):
        calls.append((command, kwargs.copy()))
        return responses.pop(0)

    monkeypatch.setattr(module.shutil, "which", lambda _: "traecli")
    monkeypatch.setattr(module, "run_turn", fake_run_turn)

    host = module.TraeProductionHost()
    result, session_id = host.execute(
        tmp_path,
        "执行 Ingest",
        lambda: None,
        on_process_started=started_cb,
        on_process_stopped=stopped_cb,
    )

    assert result == repaired
    assert session_id == "prod-sess-1"
    assert len(calls) == 2
    assert calls[1][1]["expected_session"] == "prod-sess-1"
    assert calls[1][1]["on_process_started"] is started_cb
    assert calls[1][1]["on_process_stopped"] is stopped_cb
    assert "只修复 JSON 语法和格式" in calls[1][1]["prompt"]


def test_trae_production_host_execute_stops_after_one_failed_json_repair(tmp_path, monkeypatch):
    import engineer_wiki_web.production_worker as module

    responses = [("not-json", "prod-sess-2"), ("still-not-json", "prod-sess-2")]
    calls = []

    async def fake_run_turn(command, **kwargs):
        calls.append(kwargs.copy())
        return responses.pop(0)

    monkeypatch.setattr(module.shutil, "which", lambda _: "traecli")
    monkeypatch.setattr(module, "run_turn", fake_run_turn)

    host = module.TraeProductionHost()
    with pytest.raises(module.ProductionFailure, match="一次格式修复后"):
        host.execute(tmp_path, "执行 Ingest", lambda: None)

    assert len(calls) == 2
    assert calls[1]["expected_session"] == "prod-sess-2"


def test_trae_production_host_review_repairs_invalid_json_once_in_same_session(tmp_path, monkeypatch):
    import json
    import engineer_wiki_web.production_worker as module

    repaired = {"status": "complete", "outcome": "PASS", "summary": "审核通过", "findings": []}
    responses = [
        ("Review complete:\nnot valid json", "rev-sess-1"),
        (json.dumps(repaired, ensure_ascii=False), "rev-sess-1"),
    ]
    calls = []

    async def fake_run_turn(command, **kwargs):
        calls.append((command, kwargs.copy()))
        return responses.pop(0)

    monkeypatch.setattr(module.shutil, "which", lambda _: "traecli")
    monkeypatch.setattr(module, "run_turn", fake_run_turn)

    host = module.TraeProductionHost()
    result = host.review(tmp_path, "执行 AI Review", lambda: None)

    assert result == repaired
    assert len(calls) == 2
    assert calls[0][1]["expected_session"] is None
    assert calls[1][1]["expected_session"] == "rev-sess-1"
    assert "只修复 JSON 语法和格式" in calls[1][1]["prompt"]


def test_trae_production_host_review_stops_after_one_failed_json_repair(tmp_path, monkeypatch):
    import engineer_wiki_web.production_worker as module

    responses = [("not-json", "rev-sess-2"), ("still-not-json", "rev-sess-2")]
    calls = []

    async def fake_run_turn(command, **kwargs):
        calls.append(kwargs.copy())
        return responses.pop(0)

    monkeypatch.setattr(module.shutil, "which", lambda _: "traecli")
    monkeypatch.setattr(module, "run_turn", fake_run_turn)

    host = module.TraeProductionHost()
    with pytest.raises(module.ProductionFailure, match="一次格式修复后"):
        host.review(tmp_path, "执行 AI Review", lambda: None)

    assert len(calls) == 2
    assert calls[1]["expected_session"] == "rev-sess-2"

