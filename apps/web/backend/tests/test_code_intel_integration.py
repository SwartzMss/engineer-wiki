from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest
import yaml

from engineer_wiki_web.code_intel_service import (
    CodeIntelBatch,
    CodeIntelError,
    MAX_CODE_INTEL_ROUNDS,
    execute_code_intel_batch,
    load_or_build_code_graph,
)
from engineer_wiki_web.deepquery_snapshot import build_raw_catalog, cleanup_raw_snapshot
from engineer_wiki_web.deepquery_worker import DeepQueryWorker
from engineer_wiki_web.models import KnowledgeBase, RawSource
from engineer_wiki_web.production_store import ProductionJobStore
from engineer_wiki_web.production_worker import ProductionWorker
from engineer_wiki_web.run_store import RunStore, web_run_store
from engineer_wiki_web.settings import Settings


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _git(repo, "config", "user.name", "Code Intel Integration Test")
    _git(repo, "config", "user.email", "code-intel@example.invalid")
    _git(repo, "branch", "-M", "main")


def _configure_project(tmp_path: Path, monkeypatch) -> None:
    import engineer_wiki_web.settings as settings_module

    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings_module, "DEFAULT_WORKSPACE_ROOT", Path("."))


def test_code_intel_cache_pins_git_commit_and_ignores_dirty_working_tree(tmp_path: Path):
    repo = tmp_path / "raw" / "code-src"
    _init_git_repo(repo)
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "helper.py").write_text(
        "def low_level_v1() -> int:\n    return 500\n", encoding="utf-8",
    )
    (repo / "src" / "entry.py").write_text(
        "from src.helper import low_level_v1\n\n"
        "def boot_entry() -> int:\n    return low_level_v1()\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "v1")
    rev_v1 = _git(repo, "rev-parse", "HEAD")

    # Mutate working tree WITHOUT committing — pinned Git Code Graph MUST NOT leak this!
    (repo / "src" / "dirty.py").write_text(
        "def dirty_secret_fn() -> int:\n    return 999\n", encoding="utf-8",
    )

    kb = KnowledgeBase(
        knowledge_base_id="demo",
        display_name="Demo",
        path="knowledge/wiki",
        raw_sources=[RawSource(id="code-src", adapter="git", location="raw/code-src", ref="main")],
    )
    state_dir = tmp_path / "runtime" / "state"
    state_dir.mkdir(parents=True)

    catalog_v1 = build_raw_catalog(kb, tmp_path, tmp_path / "cat-v1")
    try:
        src_v1 = catalog_v1.sources["code-src"]
        assert src_v1.revision == rev_v1

        store1, stats1 = load_or_build_code_graph(state_dir, "demo", src_v1)
        assert stats1["cache_hit"] is False
        assert store1.find_symbols("low_level_v1")
        assert store1.find_symbols("boot_entry")
        assert store1.find_symbols("dirty_secret_fn") == []

        # Second lookup hits the immutable SQLite cache immediately.
        store2, stats2 = load_or_build_code_graph(state_dir, "demo", src_v1)
        assert stats2["cache_hit"] is True
        assert store2.find_symbols("low_level_v1")
    finally:
        cleanup_raw_snapshot(catalog_v1.root)

    # Commit v2 and confirm a new cache entry is created cleanly.
    (repo / "src" / "dirty.py").unlink()
    (repo / "src" / "helper.py").write_text(
        "def low_level_v2() -> int:\n    return 750\n", encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "v2")
    rev_v2 = _git(repo, "rev-parse", "HEAD")
    assert rev_v2 != rev_v1

    catalog_v2 = build_raw_catalog(kb, tmp_path, tmp_path / "cat-v2")
    try:
        src_v2 = catalog_v2.sources["code-src"]
        store3, stats3 = load_or_build_code_graph(state_dir, "demo", src_v2)
        assert stats3["cache_hit"] is False
        assert store3.find_symbols("low_level_v2")
        assert store3.find_symbols("low_level_v1") == []
    finally:
        cleanup_raw_snapshot(catalog_v2.root)


def test_deepquery_worker_executes_code_intel_trace_then_need_files_and_enforces_acl(
    tmp_path: Path, monkeypatch,
):
    import engineer_wiki_web.deepquery as deepquery_module

    _configure_project(tmp_path, monkeypatch)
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

    wiki = tmp_path / "knowledge" / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "index.md").write_text("# Startup\n\nEntry flow starts the service.\n", encoding="utf-8")

    raw_src = tmp_path / "raw" / "src"
    raw_src.mkdir(parents=True)
    (raw_src / "leaf.py").write_text(
        "TIMEOUT_MS = 500\n\ndef wait_leaf() -> int:\n    return TIMEOUT_MS\n",
        encoding="utf-8",
    )
    (raw_src / "mid.py").write_text(
        "from src.leaf import wait_leaf\n\ndef middle_step() -> int:\n    return wait_leaf()\n",
        encoding="utf-8",
    )
    (raw_src / "entry.py").write_text(
        "from src.mid import middle_step\n\ndef entry_flow() -> int:\n    return middle_step()\n",
        encoding="utf-8",
    )

    config = {
        "schema_version": 1,
        "workspace_root": ".",
        "knowledge_bases": [{
            "knowledge_base_id": "demo",
            "display_name": "Demo",
            "path": "knowledge/wiki",
            "raw_sources": [{
                "id": "demo-src",
                "adapter": "filesystem",
                "location": "raw",
            }],
        }],
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    settings = Settings(
        workspace_root=tmp_path.resolve(),
        config_path=tmp_path / "config.yaml",
        config_display_path="config.yaml",
    )

    from test_auth_helpers import authenticated_client

    client = authenticated_client(tmp_path, username="wiki.reader", role="reader", raw_access=True)
    snapshot_id = client.get("/api/v1/knowledge-bases/demo/snapshot").json()["snapshot_id"]

    run_resp = client.post(
        "/api/v1/runs",
        json={
            "contract_version": "1",
            "idempotency_key": "dq-code-intel-1",
            "knowledge_base_id": "demo",
            "operation": "deepquery",
            "input": {
                "question": "Trace entry_flow to its leaf timeout implementation.",
                "snapshot_id": snapshot_id,
            },
        },
    )
    assert run_resp.status_code == 202, run_resp.text

    class _CodeIntelDeepQueryHost:
        def __init__(self):
            self.turns = 0
            self.entry_symbol_id = None
            self.traced_leaf = False

        def execute(self, workspace, prompt, checkpoint, expected_session=None):
            self.turns += 1
            checkpoint()
            if self.turns == 1:
                assert '"status":"code_intel"' in prompt
                return (
                    {
                        "status": "code_intel",
                        "queries": [{
                            "source_id": "demo-src",
                            "op": "find_symbol",
                            "query": "entry_flow",
                        }],
                    },
                    "dq-ci-sess",
                )
            if self.turns == 2:
                assert "entry_flow" in prompt
                # Extract symbol_id returned by find_symbol
                payload_start = prompt.index("[{")
                payload_end = prompt.index("\n请按定位出的文件路径")
                results = json.loads(prompt[payload_start:payload_end])
                matches = results[0]["result"]
                assert len(matches) == 1
                self.entry_symbol_id = matches[0]["symbol_id"]
                return (
                    {
                        "status": "code_intel",
                        "queries": [{
                            "source_id": "demo-src",
                            "op": "trace",
                            "symbol_id": self.entry_symbol_id,
                            "direction": "callees",
                            "max_depth": 4,
                        }],
                    },
                    expected_session,
                )
            if self.turns == 3:
                payload_start = prompt.index("[{")
                payload_end = prompt.index("\n请按定位出的文件路径")
                results = json.loads(prompt[payload_start:payload_end])
                trace_res = results[0]["result"]
                assert trace_res["found"] is True
                assert trace_res["cross_file_hops"] >= 2
                node_files = {node["file_path"] for node in trace_res["nodes"]}
                assert {"src/entry.py", "src/mid.py", "src/leaf.py"} <= node_files
                self.traced_leaf = True
                return (
                    {
                        "status": "need_files",
                        "files": [{"source_id": "demo-src", "path": "src/leaf.py"}],
                        "reason": "Read traced leaf file before citing",
                    },
                    expected_session,
                )
            manifest = json.loads((workspace / "raw" / "deepquery-manifest.json").read_text(encoding="utf-8"))
            revision = manifest["sources"][0]["revision"]
            return (
                {
                    "outcome": "PASS",
                    "answer": "`entry_flow` 经 `middle_step` 调用 `wait_leaf`，返回 `TIMEOUT_MS = 500`。",
                    "citations": [{
                        "source_id": "demo-src",
                        "revision": revision,
                        "path": "src/leaf.py",
                        "line_start": 1,
                        "line_end": 4,
                    }],
                },
                expected_session,
            )

    store = web_run_store(tmp_path.resolve())
    host = _CodeIntelDeepQueryHost()
    worker = DeepQueryWorker(tmp_path.resolve(), store, host, "worker-dq-ci", settings=settings)
    completed = worker.run_once()
    assert completed is not None
    assert completed["execution_status"] == "completed"
    assert completed["outcome"] == "PASS"
    assert host.traced_leaf is True
    assert completed["query_result"]["citations"][0]["verified"] is True
    assert completed["query_result"]["citations"][0]["path"] == "src/leaf.py"

    # Direct ACL guard check: requesting an unauthorized source_id fails closed.
    kb = KnowledgeBase.model_validate(config["knowledge_bases"][0])
    catalog = build_raw_catalog(kb, tmp_path, tmp_path / "acl-check-cat")
    try:
        with pytest.raises(CodeIntelError, match="未授权"):
            execute_code_intel_batch(
                catalog,
                store.database_path.parent,
                "demo",
                CodeIntelBatch.model_validate({
                    "status": "code_intel",
                    "queries": [{"source_id": "demo-src", "op": "list_concepts"}],
                }),
                allowed_source_ids={"other-src"},
            )
    finally:
        cleanup_raw_snapshot(catalog.root)


def test_production_worker_executes_code_intel_and_enforces_round_limit(
    tmp_path: Path, monkeypatch,
):
    import engineer_wiki_web.main as main_module
    import engineer_wiki_web.production_worker as prod_module

    _configure_project(tmp_path, monkeypatch)
    fake_skill = {
        "name": "wiki-ingest",
        "status": "available",
        "fingerprint": "c" * 64,
        "message": "available",
    }
    monkeypatch.setattr(main_module, "discover_skill", lambda _name: fake_skill)
    monkeypatch.setattr(prod_module, "discover_skill", lambda _name: fake_skill)

    wiki = tmp_path / "knowledge" / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "index.md").write_text("# Index\n", encoding="utf-8")

    raw_src = tmp_path / "raw" / "src"
    raw_src.mkdir(parents=True)
    (raw_src / "boot.py").write_text(
        "def boot_service() -> int:\n    return 500\n", encoding="utf-8",
    )

    config = {
        "schema_version": 1,
        "workspace_root": ".",
        "knowledge_bases": [{
            "knowledge_base_id": "demo",
            "display_name": "Demo",
            "path": "knowledge/wiki",
            "raw_sources": [{
                "id": "demo-src",
                "adapter": "filesystem",
                "location": "raw",
            }],
        }],
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    settings = Settings(
        workspace_root=tmp_path.resolve(),
        config_path=tmp_path / "config.yaml",
        config_display_path="config.yaml",
    )

    from test_auth_helpers import authenticated_client

    client = authenticated_client(tmp_path, username="wiki.producer", role="producer", raw_access=True)
    job_resp = client.post(
        "/api/v1/production-jobs",
        json={
            "contract_version": "1",
            "idempotency_key": "prod-ci-job-001",
            "knowledge_base_id": "demo",
            "operation": "ingest",
            "request": {
                "goal": "Document boot_service from src/boot.py",
                "selected_paths": ["boot.md"],
            },
        },
    )
    assert job_resp.status_code == 202, job_resp.text

    class _CodeIntelProductionHost:
        def __init__(self):
            self.turns = 0
            self.revision = None

        def execute(
            self, workspace, prompt, checkpoint, expected_session=None,
            on_process_started=None, on_process_stopped=None,
        ):
            self.turns += 1
            checkpoint()
            if self.turns == 1:
                assert '"status":"code_intel"' in prompt
                return (
                    {
                        "status": "code_intel",
                        "queries": [
                            {"source_id": "demo-src", "op": "find_symbol", "query": "boot_service"},
                            {"source_id": "demo-src", "op": "list_concepts"},
                        ],
                    },
                    "prod-ci-sess",
                )
            if self.turns == 2:
                assert "boot_service" in prompt
                payload_start = prompt.index("[{")
                payload_end = prompt.index("\n请按定位出的路径")
                results = json.loads(prompt[payload_start:payload_end])
                self.revision = results[0]["revision"]
                assert results[0]["result"][0]["file_path"] == "src/boot.py"
                return (
                    {
                        "status": "need_files",
                        "files": [{"source_id": "demo-src", "path": "src/boot.py"}],
                        "reason": "Verify boot_service lines",
                    },
                    expected_session,
                )
            (Path(workspace) / "boot.md").write_text(
                "# Boot\n\n`boot_service` returns 500. [^ev-boot]\n\n"
                f"[^ev-boot]: source=demo-src; revision={self.revision}; "
                "locator=filesystem.line_range(src/boot.py#L1-L2); kind=implementation\n",
                encoding="utf-8",
            )
            return {"status": "complete", "summary": "Documented boot_service.", "limitations": []}, expected_session

        def review(self, workspace, prompt, checkpoint, on_process_started=None, on_process_stopped=None):
            return {"status": "complete", "outcome": "PASS", "summary": "ok", "findings": []}

    store = RunStore.for_workspace(tmp_path)
    worker = ProductionWorker(
        tmp_path.resolve(), store, _CodeIntelProductionHost(), "worker-prod-ci", settings=settings,
    )
    delivered = worker.run_once()
    assert delivered is not None
    assert delivered["status"] == "delivered"

    # Enforcing MAX_CODE_INTEL_ROUNDS limit fails closed cleanly.
    job2_resp = client.post(
        "/api/v1/production-jobs",
        json={
            "contract_version": "1",
            "idempotency_key": "prod-ci-job-002",
            "knowledge_base_id": "demo",
            "operation": "ingest",
            "request": {"goal": "Test round limit", "selected_paths": ["boot.md"]},
        },
    )
    assert job2_resp.status_code == 202, job2_resp.text

    class _LoopingCodeIntelHost:
        def execute(self, workspace, prompt, checkpoint, expected_session=None, **_kwargs):
            return (
                {
                    "status": "code_intel",
                    "queries": [{"source_id": "demo-src", "op": "list_concepts"}],
                },
                expected_session or "prod-loop-sess",
            )

        def review(self, workspace, prompt, checkpoint, **_kwargs):
            raise AssertionError("review must not run on failed job")

    loop_worker = ProductionWorker(
        tmp_path.resolve(), store, _LoopingCodeIntelHost(), "worker-prod-ci-loop", settings=settings,
    )
    failed = loop_worker.run_once()
    assert failed is not None
    assert failed["status"] == "failed"
    assert "代码图谱查询轮数超过安全上限" in (failed["active_attempt"]["error_message"] or "")
    assert MAX_CODE_INTEL_ROUNDS == 6


def test_source_impact_propagates_transitive_call_graph_changes_and_tracks_unindexed_files(
    tmp_path: Path, monkeypatch,
):
    _configure_project(tmp_path, monkeypatch)
    repo = tmp_path / "raw" / "source-a"
    _init_git_repo(repo)
    (repo / "src").mkdir(parents=True)
    (repo / "config").mkdir(parents=True)

    (repo / "src" / "helper.py").write_text(
        "def compute_timeout() -> int:\n    return 500\n", encoding="utf-8",
    )
    (repo / "src" / "entry.py").write_text(
        "from src.helper import compute_timeout\n\n"
        "def entry_boot() -> int:\n    return compute_timeout()\n",
        encoding="utf-8",
    )
    (repo / "config" / "settings.yaml").write_text("timeout: 500\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "v1")
    rev_v1 = _git(repo, "rev-parse", "HEAD")

    # Wiki cites ONLY src/entry.py — NOT src/helper.py!
    wiki = tmp_path / "knowledge" / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "index.md").write_text(
        "# Entry Boot\n\nThe boot entrypoint delegates timeout lookup.[^entry]\n\n"
        f"[^entry]: source=source-a; revision={rev_v1}; "
        "locator=git.line_range(src/entry.py#L1-L4)\n",
        encoding="utf-8",
    )
    config = {
        "schema_version": 1,
        "workspace_root": ".",
        "knowledge_bases": [{
            "knowledge_base_id": "demo",
            "display_name": "Demo",
            "path": "knowledge/wiki",
            "raw_sources": [{
                "id": "source-a",
                "adapter": "git",
                "location": "raw/source-a",
                "ref": "main",
            }],
        }],
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    from test_auth_helpers import authenticated_client

    username = "impact." + hashlib.sha256(str(tmp_path).encode("utf-8")).hexdigest()[:10]
    client = authenticated_client(tmp_path, username=username, role="producer", raw_access=True)

    # Commit v2 changes ONLY src/helper.py (callee of src/entry.py) + unindexed config/settings.yaml!
    (repo / "src" / "helper.py").write_text(
        "def compute_timeout() -> int:\n    return 1000\n", encoding="utf-8",
    )
    (repo / "config" / "settings.yaml").write_text("timeout: 1000\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "v2 helper timeout change")

    resp = client.get("/api/v1/knowledge-bases/demo/raw-impact")
    assert resp.status_code == 200, resp.text
    data = resp.json()

    assert data["status"] == "changes_detected"
    assert data["summary"]["code_intel_enabled"] is True
    assert data["summary"]["affected_page_count"] == 1
    assert data["summary"]["transitive_affected_page_count"] == 1

    page = data["pages"][0]
    assert page["path"] == "index.md"
    assert page["status"] == "affected"
    assert page["direct_affected_reference_count"] == 0
    assert page["transitive_affected_reference_count"] == 1

    ref = page["references"][0]
    assert ref["status"] == "affected"
    assert ref["impact_kind"] == "transitive_code_intel"
    assert ref["raw_path"] == "src/entry.py"
    assert any(p["kind"] == "caller" and "entry_boot" in p["name"] for p in ref["propagation_paths"])

    ci = data["sources"][0]["code_intel"]
    assert ci["status"] == "analyzed"
    assert ci["directly_affected_symbol_count"] >= 1
    assert ci["propagated_caller_count"] >= 1
    assert "config/settings.yaml" in ci["unindexed_or_unknown_files"]
