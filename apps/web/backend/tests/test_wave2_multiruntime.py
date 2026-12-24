"""Regression tests for Wave 2 multi-runtime unblocking and launcher env hygiene."""
from __future__ import annotations

import os
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from engineer_wiki_web import deepquery, launch, skill_discovery
from engineer_wiki_web.deepquery_worker import make_deepquery_prompt
from engineer_wiki_web.models import KnowledgeBase
from engineer_wiki_web.production_worker import make_production_prompt
from engineer_wiki_web.query_worker import make_prompt
from test_auth_helpers import authenticated_client


def test_non_trae_runtime_unblocks_skills_deepquery_and_production_job_creation(
    tmp_path: Path, monkeypatch,
):
    from test_production_api import _configure_production_workspace

    _configure_production_workspace(tmp_path, monkeypatch)
    monkeypatch.setenv("ENGINEER_WIKI_AGENT_RUNTIME", "claude-acp")
    # Point HOME to an empty directory with zero ~/.trae/skills installed.
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setattr(skill_discovery.Path, "home", classmethod(lambda cls: empty_home))

    disc = skill_discovery.discover_skills()
    assert disc["runtime"] == "claude-acp"
    assert disc["require_skills"] is False

    client = authenticated_client(tmp_path, username="wiki.producer", role="producer", raw_access=True)

    # 1. /api/v1/skills reports require_skills=False so frontend QueryPanel stays enabled.
    skills_resp = client.get("/api/v1/skills")
    assert skills_resp.status_code == 200
    assert skills_resp.json()["runtime"] == "claude-acp"
    assert skills_resp.json()["require_skills"] is False

    # 2. /deepquery-status is ready even without wiki-deepquery Skill files.
    dq_resp = client.get("/api/v1/knowledge-bases/demo/deepquery-status")
    assert dq_resp.status_code == 200, dq_resp.text
    assert dq_resp.json()["ready"] is True
    assert dq_resp.json()["status"] == "ready"

    # 3. POST /api/v1/production-jobs succeeds without ~/.trae/skills.
    job_resp = client.post(
        "/api/v1/production-jobs",
        json={
            "contract_version": "1",
            "idempotency_key": "non-trae-prod-001",
            "knowledge_base_id": "demo",
            "operation": "update",
            "request": {"goal": "Update docs using claude-acp", "selected_paths": ["index.md"]},
        },
    )
    assert job_resp.status_code == 202, job_resp.text
    assert len(job_resp.json()["skill_fingerprint"]) == 64


def test_prompts_adapt_cleanly_for_non_trae_runtimes_and_drop_stale_page_locator():
    q_prompt = make_prompt("hello", require_skills=False)
    assert "必须返回 BLOCKED" not in q_prompt
    assert "TRAE Skill `wiki-query`" not in q_prompt

    dq_prompt = make_deepquery_prompt(
        "hello",
        "sha256:" + "a" * 64,
        {"snapshot_id": "sha256:" + "b" * 64, "knowledge_base_id": "demo", "sources": []},
        require_skills=False,
    )
    assert "TRAE Skill `wiki-deepquery`" not in dq_prompt
    assert "page:4" not in dq_prompt
    assert "section:1/header/paragraph:1" in dq_prompt

    kb = KnowledgeBase(knowledge_base_id="demo", display_name="Demo", path="wiki")
    p_prompt = make_production_prompt(
        "update",
        {"goal": "update", "selected_paths": []},
        kb,
        "sha256:" + "a" * 64,
        {"sources": []},
        require_skills=False,
    )
    assert "TRAE Skill `wiki-update`" not in p_prompt


def test_skill_tree_fingerprint_ignores_pycache_and_pyc_artifacts(tmp_path: Path):
    skill_dir = tmp_path / "wiki-ingest"
    (skill_dir / "scripts").mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: wiki-ingest\ndescription: test\n---\n", encoding="utf-8")
    (skill_dir / "scripts" / "validate.py").write_text("print('ok')\n", encoding="utf-8")

    before = skill_discovery._skill_tree_fingerprint(skill_dir)

    pycache = skill_dir / "scripts" / "__pycache__"
    pycache.mkdir()
    (pycache / "validate.cpython-312.pyc").write_bytes(b"\x00\x01\x02")
    after = skill_discovery._skill_tree_fingerprint(skill_dir)
    assert before == after


def test_launch_clears_stale_env_vars_and_propagates_runtime(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ENGINEER_WIKI_SERVE_DIST", "1")
    monkeypatch.setenv("ENGINEER_WIKI_API_PORT", "9999")
    monkeypatch.delenv("ENGINEER_WIKI_AGENT_RUNTIME", raising=False)

    args = Namespace(
        web_only=True,
        api_port=8000,
        frontend_port=15173,
        skip_probe=True,
        serve_dist=False,
        runtime="claude-acp",
    )
    settings = launch.Settings(
        workspace_root=tmp_path.resolve(),
        config_path=tmp_path / "config.yaml",
        config_display_path="config.yaml",
    )
    monkeypatch.setattr(launch.Settings, "from_project", classmethod(lambda cls: settings))
    monkeypatch.setattr(launch.shutil, "which", lambda _: "node")
    monkeypatch.setattr(launch.Path, "is_file", lambda _: True)
    monkeypatch.setattr(launch, "_check_port", lambda _: None)
    monkeypatch.setattr(launch, "load_config", lambda _: SimpleNamespace(config=SimpleNamespace(knowledge_bases=[])))
    observed_env: dict[str, str | None] = {}

    def fake_start(cmd, cwd, cleanup):
        if "uvicorn" in cmd:
            observed_env["serve_dist"] = os.environ.get("ENGINEER_WIKI_SERVE_DIST")
            observed_env["api_port"] = os.environ.get("ENGINEER_WIKI_API_PORT")
            observed_env["runtime"] = os.environ.get("ENGINEER_WIKI_AGENT_RUNTIME")
        return SimpleNamespace(poll=lambda: None)

    monkeypatch.setattr(launch, "_start", fake_start)
    monkeypatch.setattr(launch, "_wait_for", lambda ready, desc, procs: (_ for _ in ()).throw(KeyboardInterrupt))

    with pytest.raises(KeyboardInterrupt):
        launch.run(args)

    assert observed_env == {"serve_dist": None, "api_port": None, "runtime": "claude-acp"}
    # After shutdown, caller's prior environment is cleanly restored.
    assert "ENGINEER_WIKI_AGENT_RUNTIME" not in os.environ
