"""Regression tests for Wave 1 P0 blockers and P1 security fixes."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from engineer_wiki_web import code_intel_service, production_worker
from engineer_wiki_web.acp_client import HostStopUnconfirmed
from engineer_wiki_web.authorization import AuthorizationDenied, AuthorizationStore, Principal
from engineer_wiki_web.local_auth import LocalAuthStore
from engineer_wiki_web.mcp_server import EngineerWikiMcpServer, McpError
from engineer_wiki_web.production_models import ProductionJobCreateRequest
from engineer_wiki_web.production_store import ProductionJobStore
from engineer_wiki_web.production_worker import ProductionWorker
from engineer_wiki_web.run_store import RunStore
from engineer_wiki_web.settings import Settings
from engineer_wiki_web.snapshot_service import InitialImportRequest, SnapshotService
from test_auth_helpers import authenticated_client


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _init_git_repo(repo: Path, files: dict[str, str], message: str = "init") -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "config", "user.email", "tester@example.com")
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


# ---------------------------------------------------------------------------
# P0-1: ProductionWorker need_files non-DOCX materialization & multi-source rev
# ---------------------------------------------------------------------------


def test_production_worker_need_files_materializes_non_docx_and_preserves_per_source_revisions(
    tmp_path: Path, monkeypatch,
):
    import engineer_wiki_web.settings as settings_module

    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings_module, "DEFAULT_WORKSPACE_ROOT", Path("."))

    wiki_dir = tmp_path / "wiki"
    wiki_dir.mkdir(parents=True)
    (wiki_dir / "index.md").write_text("# Demo\n", encoding="utf-8")

    src_a = tmp_path / "raw" / "src-a"
    src_b = tmp_path / "raw" / "src-b"
    src_a.mkdir(parents=True)
    src_b.mkdir(parents=True)
    (src_a / "alpha.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    (src_b / "beta.py").write_text("def beta():\n    return 2\n", encoding="utf-8")

    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({
            "schema_version": 1,
            "workspace_root": ".",
            "knowledge_bases": [{
                "knowledge_base_id": "demo",
                "display_name": "Demo",
                "path": "wiki",
                "raw_sources": [
                    {"id": "src-a", "adapter": "filesystem", "location": "raw/src-a"},
                    {"id": "src-b", "adapter": "filesystem", "location": "raw/src-b"},
                ],
            }],
        }),
        encoding="utf-8",
    )

    store = RunStore.for_workspace(tmp_path)
    auth = LocalAuthStore(store)
    acl = AuthorizationStore(store)
    admin_user = auth.create_initial_admin("wiki.admin", "correct horse battery staple")
    admin = Principal.from_user(admin_user)
    acl.grant_role(admin, admin_user["user_id"], "demo", "admin", "grant admin")
    acl.grant_role(admin, admin_user["user_id"], "demo", "producer", "grant producer")
    acl.grant_raw_read(admin, admin_user["user_id"], "demo", "src-a", "grant a")
    acl.grant_raw_read(admin, admin_user["user_id"], "demo", "src-b", "grant b")
    acl.grant_special_permission(admin, admin_user["user_id"], "demo", "kb.declassify", "import")

    settings = Settings.from_project()
    from engineer_wiki_web.config import load_config
    kb = load_config(settings).config.knowledge_bases[0]
    head = SnapshotService(store, tmp_path).import_initial(
        kb,
        admin,
        InitialImportRequest(
            contract_version="1",
            idempotency_key="init-need-files-001",
            reason="initial import",
            file_classifications={"index.md": []},
        ),
    )

    from engineer_wiki_web.deepquery_snapshot import build_raw_catalog, cleanup_raw_snapshot
    from engineer_wiki_web.production_inputs import job_input_revision_set_id

    cat = build_raw_catalog(kb, tmp_path, tmp_path / "tmp-cat")
    rev_a = cat.sources["src-a"].revision
    rev_b = cat.sources["src-b"].revision
    assert rev_a != rev_b
    rev_set_id = job_input_revision_set_id(kb, cat.manifest, tmp_path)
    cleanup_raw_snapshot(cat.root)

    skill_fp = "a" * 64
    monkeypatch.setattr(
        production_worker,
        "discover_skill",
        lambda name: {"name": name, "status": "available", "fingerprint": skill_fp, "message": "ok"},
    )

    jobs = ProductionJobStore(store)
    job, _ = jobs.create_job(
        ProductionJobCreateRequest(
            contract_version="1",
            idempotency_key="prod-need-files-001",
            knowledge_base_id="demo",
            operation="ingest",
            request={"goal": "Inspect alpha and beta", "selected_paths": ["index.md"]},
        ),
        owner_id=admin.principal_id,
        raw_source_ids=["src-a", "src-b"],
        job_input_revision_set_id=rev_set_id,
        skill_fingerprint=skill_fp,
        expected_base_snapshot_id=head["snapshot_id"],
        expected_base_release_sequence=1,
    )

    observed_followup_prompts: list[str] = []

    class FakeMultiSourceHost:
        runtime_id = "trae-acp"

        def execute(self, workdir, prompt, checkpoint, **kwargs):
            if not observed_followup_prompts:
                observed_followup_prompts.append("FIRST")
                return {
                    "status": "need_files",
                    "reason": "Need both non-DOCX sources",
                    "files": [
                        {"source_id": "src-a", "path": "alpha.py"},
                        {"source_id": "src-b", "path": "beta.py"},
                    ],
                }, "sess-wave1"
            observed_followup_prompts.append(prompt)
            (workdir / "index.md").write_text(
                "# Demo\n\n"
                "Alpha returns 1.[^a]\n\n"
                "Beta returns 2.[^b]\n\n"
                f"[^a]: source=src-a; revision={rev_a}; locator=filesystem.line_range(alpha.py#L1-L2)\n"
                f"[^b]: source=src-b; revision={rev_b}; locator=filesystem.line_range(beta.py#L1-L2)\n",
                encoding="utf-8",
            )
            return {
                "status": "complete",
                "summary": "Updated from both sources",
            }, "sess-wave1"

        def review(self, workdir, prompt, checkpoint, **kwargs):
            return {"outcome": "PASS", "summary": "Looks good", "findings": []}

    worker = ProductionWorker(
        tmp_path,
        store,
        FakeMultiSourceHost(),
        "prod-wave1-worker",
        settings=settings,
        supervisor_managed=False,
    )
    assert worker.run_once() is not None

    # Verify follow-up prompt delivered BOTH files with their own distinct revisions (not unavailable!).
    assert len(observed_followup_prompts) == 2
    followup = observed_followup_prompts[1]
    assert "unavailable" not in followup
    assert "def alpha():" in followup
    assert "def beta():" in followup
    assert '"source_id":"src-a"' in followup and rev_a in followup
    assert '"source_id":"src-b"' in followup and rev_b in followup
    # Ensure src-a entry specifically received rev_a, not rev_b.
    idx_a = followup.index('"source_id":"src-a"')
    idx_b = followup.index('"source_id":"src-b"')
    assert rev_a in followup[idx_a:idx_b]
    assert rev_b in followup[idx_b:]

    delivered = jobs.get_job(job["job_id"], owner_id=admin.principal_id)
    assert delivered["status"] == "delivered"


# ---------------------------------------------------------------------------
# P0-2: Re-import reconciles immediately without deadlock in supervisor mode
# ---------------------------------------------------------------------------


def test_reimport_reconciles_immediately_under_supervisor_managed_worker(
    tmp_path: Path, monkeypatch,
):
    from test_production_api import _configure_production_workspace

    _configure_production_workspace(tmp_path, monkeypatch)
    client = authenticated_client(
        tmp_path,
        username="wiki.importer",
        role="admin",
        raw_access=True,
    )
    store = RunStore.for_workspace(tmp_path)
    wiki_file = tmp_path / "knowledge" / "wiki" / "index.md"
    wiki_file.write_text("# Human edited Wiki\n\nReconcile immediately.\n", encoding="utf-8")

    with store._connection() as connection:
        admin_row = connection.execute(
            "SELECT user_id,display_name,is_admin FROM users WHERE is_admin=1 AND enabled=1 LIMIT 1"
        ).fetchone()
    client._test_authorization.grant_special_permission(
        Principal.from_user(dict(admin_row)),
        client._test_user["user_id"],
        "demo",
        "kb.declassify",
        "allow manual reimport",
    )

    resp = client.post(
        "/api/v1/knowledge-bases/demo/reimport",
        json={
            "contract_version": "1",
            "idempotency_key": "reimport-reconcile-001",
            "reason": "Test immediate reconciliation",
            "file_classifications": {"index.md": []},
        },
    )
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["job"]["job_id"]
    candidate_id = resp.json()["candidate_id"]

    class ReviewHost:
        runtime_id = "trae-acp"

        def review(self, workdir, prompt, checkpoint, **kwargs):
            return {"outcome": "PASS", "summary": "Verified manual edit", "findings": []}

    monkeypatch.setattr(
        production_worker.ProductionProcessSupervisor,
        "capture_current_process",
        staticmethod(lambda: {"pid": 987654, "process_group_id": 987654, "process_start_time": 123.0}),
    )

    worker = ProductionWorker(
        tmp_path,
        store,
        ReviewHost(),
        "reconciler-wave1",
        settings=Settings.from_project(),
        supervisor_managed=True,
    )
    reconciled = worker.reconcile_frozen_intents()
    assert reconciled == 1

    jobs = ProductionJobStore(store)
    state = jobs.get_import_state(job_id, owner_id=client._test_principal.principal_id)
    assert state["job"]["status"] == "delivered"
    assert state["candidate"] is not None
    assert state["candidate"]["candidate_id"] == candidate_id
    assert state["candidate"]["status"] == "pending_review"


# ---------------------------------------------------------------------------
# P0-3: _run_ai_review preserves HostStopUnconfirmed instead of masking via finally
# ---------------------------------------------------------------------------


def test_run_ai_review_does_not_cleanup_or_mask_host_stop_unconfirmed(
    tmp_path: Path, monkeypatch,
):
    wiki_dir = tmp_path / "wiki"
    wiki_dir.mkdir(parents=True)
    (wiki_dir / "index.md").write_text("# Base\n", encoding="utf-8")

    store = RunStore.for_workspace(tmp_path)
    auth = LocalAuthStore(store)
    acl = AuthorizationStore(store)
    admin_user = auth.create_initial_admin("wiki.admin", "correct horse battery staple")
    admin = Principal.from_user(admin_user)
    acl.grant_special_permission(admin, admin_user["user_id"], "demo", "kb.declassify", "import")

    from engineer_wiki_web.models import KnowledgeBase
    kb = KnowledgeBase(knowledge_base_id="demo", display_name="Demo", path="wiki")
    service = SnapshotService(store, tmp_path)
    head = service.import_initial(
        kb,
        admin,
        InitialImportRequest(
            contract_version="1",
            idempotency_key="init-ai-review-001",
            reason="init",
            file_classifications={"index.md": []},
        ),
    )

    cleanup_called = False

    def exploding_cleanup(path: Path) -> None:
        nonlocal cleanup_called
        cleanup_called = True
        raise PermissionError("Windows handle still held by live ACP process")

    monkeypatch.setattr(production_worker, "_cleanup_tree", exploding_cleanup)

    class HungReviewHost:
        runtime_id = "trae-acp"

        def review(self, workdir, prompt, checkpoint, **kwargs):
            raise HostStopUnconfirmed("ACP review child refused to exit")

    settings = Settings(
        workspace_root=tmp_path.resolve(),
        config_path=tmp_path / "config.yaml",
        config_display_path="config.yaml",
    )
    worker = ProductionWorker(
        tmp_path,
        store,
        HungReviewHost(),
        "review-guard",
        settings=settings,
    )
    with pytest.raises(HostStopUnconfirmed):
        worker._run_ai_review(
            service, "demo", head["snapshot_id"], head["snapshot_id"], lambda: None
        )
    assert cleanup_called is False


# ---------------------------------------------------------------------------
# P0-4: wiki-code-intel handles overloaded symbols, colliding concepts, dot paths
# ---------------------------------------------------------------------------


def test_code_intel_handles_duplicate_symbols_colliding_concepts_and_dot_paths(tmp_path: Path):
    from engineer_wiki_code_intel import (
        CodeGraphStore,
        SourceRevision,
        discover_concepts,
        extract_code_graph_from_blobs,
    )

    rev = SourceRevision(
        source_id="code",
        adapter="git",
        revision="a" * 40,
        root_path="",
        is_dirty=False,
    )
    blobs = [
        (
            "pkg/prop.py",
            (
                "FLAG = 1\n"
                "FLAG = 2\n"
                "class Box:\n"
                "    @property\n"
                "    def value(self):\n"
                "        return 1\n"
                "    @value.setter\n"
                "    def value(self, v):\n"
                "        self._v = v\n"
            ).encode("utf-8"),
        ),
        (
            "cpp/overload.cpp",
            (
                "int calc(int a) { return a; }\n"
                "double calc(double a) { return a; }\n"
            ).encode("utf-8"),
        ),
        (
            "./.github/scripts/check.py",
            b"def check_ci():\n    return True\n",
        ),
        ("模块一/a.py", b"def fn_one():\n    return 1\n"),
        ("模块二/b.py", b"def fn_two():\n    return 2\n"),
    ]
    snapshot = extract_code_graph_from_blobs(rev, blobs)
    concepts = discover_concepts(snapshot)

    assert len({s.symbol_id for s in snapshot.symbols}) == len(snapshot.symbols)
    assert len({c.concept_id for c in concepts}) == len(concepts)
    assert any(f.file_path == ".github/scripts/check.py" for f in snapshot.files)

    db = tmp_path / "graph.sqlite3"
    store = CodeGraphStore(db)
    stats = store.write_snapshot(snapshot, concepts)
    assert stats["symbols"] == len(snapshot.symbols)
    assert "call_edges_unresolved" in stats


def test_code_intel_service_wraps_sqlite_errors_as_code_intel_error(tmp_path: Path, monkeypatch):
    from engineer_wiki_web.deepquery_snapshot import RawFile, RawSourceCatalog

    fake_file = tmp_path / "a.py"
    fake_file.write_text("def hello():\n    return 1\n", encoding="utf-8")
    source = RawSourceCatalog(
        source_id="src",
        adapter="filesystem",
        source_path=tmp_path,
        revision="sha256:" + "1" * 64,
        file_count=1,
        total_bytes=fake_file.stat().st_size,
        files={
            "a.py": RawFile(
                path="a.py",
                size=fake_file.stat().st_size,
                sha256="2" * 64,
            )
        },
        requested_ref=None,
        ref_resolution="filesystem",
    )
    monkeypatch.setattr(
        code_intel_service,
        "_read_catalogued_source_bytes",
        lambda *args, **kwargs: (b"def hello():\n    return 1\n", "2" * 64),
    )
    monkeypatch.setattr(
        code_intel_service,
        "extract_code_graph_from_blobs",
        lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.IntegrityError("boom")),
    )
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    with pytest.raises(code_intel_service.CodeIntelError):
        code_intel_service.load_or_build_code_graph(state_dir, "demo", source)


# ---------------------------------------------------------------------------
# P0-5 & P1-16: Offline wheelhouse installer & __pycache__ exclusion
# ---------------------------------------------------------------------------


def test_web_installer_wheelhouse_is_fully_offline_and_skills_skip_parser_and_pycache(
    tmp_path: Path, monkeypatch,
):
    repo_root = Path(__file__).resolve().parents[4]
    web_installer_path = repo_root / "apps" / "web" / "scripts" / "install.py"
    spec = importlib.util.spec_from_file_location("web_installer_mod", web_installer_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    wh = tmp_path / "wheelhouse"
    wh.mkdir()
    (wh / "dummy-0.1.0-py3-none-any.whl").write_bytes(b"PK")
    skills_target = tmp_path / "skills-out"

    recorded_pip: list[tuple[str, ...]] = []
    recorded_subproc: list[list[str]] = []

    monkeypatch.setattr(mod, "run_pip", lambda *args: recorded_pip.append(args))
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda cmd, check=True: recorded_subproc.append(list(cmd)),
    )

    rc = mod.main([
        "--wheelhouse", str(wh),
        "--skills-target", str(skills_target),
        "--force-skills",
    ])
    assert rc == 0
    assert len(recorded_pip) >= 3
    for pip_args in recorded_pip:
        assert "--no-index" in pip_args, pip_args
        assert "--find-links" in pip_args, pip_args
        assert "--no-build-isolation" in pip_args, pip_args
    assert len(recorded_subproc) == 1
    assert "--skip-parser" in recorded_subproc[0]
    assert "--force" in recorded_subproc[0]

    # Also verify wiki-skills/scripts/install.py skips parser and ignores __pycache__.
    skills_installer_path = repo_root / "packages" / "wiki-skills" / "scripts" / "install.py"
    s_spec = importlib.util.spec_from_file_location("skills_installer_mod", skills_installer_path)
    assert s_spec and s_spec.loader
    s_mod = importlib.util.module_from_spec(s_spec)
    s_spec.loader.exec_module(s_mod)

    s_mod.install(skills_target, skip_parser=True, force=True)
    assert (skills_target / "wiki-query" / "SKILL.md").is_file()
    assert not list(skills_target.rglob("__pycache__"))
    assert not list(skills_target.rglob("*.pyc"))


# ---------------------------------------------------------------------------
# P1-1, P1-3, P1-5: Authorization hardening, rollback pre-auth, no enumeration
# ---------------------------------------------------------------------------


def test_kb_admin_cannot_self_escalate_or_grant_declassify_or_enumerate_hidden_resources(
    tmp_path: Path, monkeypatch,
):
    import engineer_wiki_web.settings as settings_module

    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings_module, "DEFAULT_WORKSPACE_ROOT", Path("."))

    raw_dir = tmp_path / "raw" / "secret-src"
    raw_dir.mkdir(parents=True)
    (raw_dir / "code.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({
            "schema_version": 1,
            "workspace_root": ".",
            "knowledge_bases": [{
                "knowledge_base_id": "demo",
                "display_name": "Demo",
                "path": "wiki",
                "raw_sources": [{"id": "secret-src", "adapter": "filesystem", "location": "raw/secret-src"}],
            }],
        }),
        encoding="utf-8",
    )

    store = RunStore.for_workspace(tmp_path)
    auth = LocalAuthStore(store)
    acl = AuthorizationStore(store)
    sys_admin_user = auth.create_initial_admin("sys.admin", "correct horse battery staple")
    sys_admin = Principal.from_user(sys_admin_user)

    kb_admin_user = auth.create_user(
        "kb.admin", "kb admin password 1234",
        actor_principal_id=sys_admin.principal_id, reason="delegated kb admin",
    )
    kb_admin = Principal.from_user(kb_admin_user)
    acl.grant_role(sys_admin, kb_admin_user["user_id"], "demo", "admin", "delegate demo admin")

    other_user = auth.create_user(
        "alice.dev", "alice dev password 1234",
        actor_principal_id=sys_admin.principal_id, reason="regular dev",
    )
    disabled_user = auth.create_user(
        "old.disabled", "disabled password 1234",
        actor_principal_id=sys_admin.principal_id, reason="retired",
    )
    auth.set_user_enabled(
        disabled_user["user_id"], False,
        actor_principal_id=sys_admin.principal_id, reason="offboarded",
    )

    # 1. Delegated KB admin cannot self-grant raw.read, non-reader roles, or kb.declassify.
    with pytest.raises(AuthorizationDenied):
        acl.grant_raw_read(kb_admin, kb_admin_user["user_id"], "demo", "secret-src", "self grant")
    with pytest.raises(AuthorizationDenied):
        acl.grant_role(kb_admin, kb_admin_user["user_id"], "demo", "producer", "self escalate")
    with pytest.raises(AuthorizationDenied):
        acl.grant_special_permission(kb_admin, other_user["user_id"], "demo", "kb.declassify", "try")

    # Delegated KB admin CAN still grant reader & raw.read to another user.
    acl.grant_role(kb_admin, other_user["user_id"], "demo", "reader", "grant reader")
    acl.grant_raw_read(kb_admin, other_user["user_id"], "demo", "secret-src", "delegate raw")

    # 2. Delegated KB admin's list_kb_access hides global is_admin and unrelated disabled accounts.
    matrix = acl.list_kb_access(
        kb_admin, "demo", [{"id": "secret-src", "adapter": "filesystem", "ref": None}]
    )
    assert matrix["available_special_permissions"] == []
    usernames = {p["username"] for p in matrix["principals"]}
    assert "old.disabled" not in usernames
    sys_entry = next(p for p in matrix["principals"] if p["username"] == "sys.admin")
    assert sys_entry["is_admin"] is False

    # 3. Unprivileged reader gets 403 (not 404) when probing hidden raw sources or rollback.
    reader_client = authenticated_client(tmp_path, username="plain.reader", role="reader", raw_access=False)
    probe_raw = reader_client.put(
        f"/api/v1/admin/knowledge-bases/demo/principals/{other_user['user_id']}/raw-sources/nonexistent-src",
        json={"reason": "probe"},
    )
    assert probe_raw.status_code == 403
    probe_kb = reader_client.get("/api/v1/admin/knowledge-bases/nonexistent-kb/access")
    assert probe_kb.status_code == 403

    rollback_probe = reader_client.post(
        "/api/v1/knowledge-bases/demo/rollback",
        json={
            "contract_version": "1",
            "idempotency_key": "rollback-probe-001",
            "expected_current_snapshot_id": "sha256:" + "0" * 64,
            "expected_current_release_sequence": 1,
            "rollback_target_release_id": "release_" + "0" * 32,
            "reason": "unauthorized probe",
        },
    )
    assert rollback_probe.status_code == 403


# ---------------------------------------------------------------------------
# P1-4: MCP raw revision override rejects branch/ref names & off-branch commits
# ---------------------------------------------------------------------------


def test_mcp_raw_revision_rejects_ref_names_and_unallowlisted_branch_commits(tmp_path: Path):
    repo = tmp_path / "repo"
    main_commit = _init_git_repo(repo, {"app.py": "VALUE = 1\n"}, "main commit")

    # Create a separate unallowlisted branch with a secret commit not in `main`.
    _git(repo, "checkout", "-b", "secret-branch")
    (repo / "secret.py").write_text("SECRET = 'top-secret'\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "secret commit")
    secret_commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "main")

    wiki_dir = tmp_path / "wiki"
    wiki_dir.mkdir(parents=True)
    (wiki_dir / "index.md").write_text(
        f"# Demo\n\nApp value.[^a]\n\n[^a]: source=code; revision={main_commit}; locator=git.line_range(app.py#L1-L1)\n",
        encoding="utf-8",
    )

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
                    "adapter": "git",
                    "location": "repo",
                    "ref": "main",
                }],
            }],
        }),
        encoding="utf-8",
    )

    store = RunStore.for_workspace(tmp_path)
    auth = LocalAuthStore(store)
    acl = AuthorizationStore(store)
    admin_user = auth.create_initial_admin("wiki.admin", "correct horse battery staple")
    admin = Principal.from_user(admin_user)
    acl.grant_raw_read(admin, admin_user["user_id"], "demo", "code", "allow main repo")

    settings = Settings.from_config_path(config_path)
    from engineer_wiki_web.config import load_config
    kb = load_config(settings).config.knowledge_bases[0]
    SnapshotService(store, tmp_path).import_initial(
        kb,
        admin,
        InitialImportRequest(
            contract_version="1",
            idempotency_key="init-mcp-branch-001",
            reason="init",
            file_classifications={},
        ),
    )

    server = EngineerWikiMcpServer(settings, principal_username="wiki.admin")

    # 1. Valid ancestor commit on `main` succeeds.
    ok = server.call_tool("wiki_read_raw_evidence", {
        "knowledge_base_id": "demo",
        "source_id": "code",
        "path": "app.py",
        "revision": main_commit,
    })
    assert ok["revision"] == main_commit

    # 2. Branch/ref name is rejected.
    with pytest.raises(McpError) as exc_ref:
        server.call_tool("wiki_read_raw_evidence", {
            "knowledge_base_id": "demo",
            "source_id": "code",
            "path": "secret.py",
            "revision": "refs/heads/secret-branch",
        })
    assert exc_ref.value.code == "INVALID_PARAMS"

    # 3. Full SHA from an unallowlisted branch is rejected via ancestry check.
    with pytest.raises(McpError) as exc_branch:
        server.call_tool("wiki_read_raw_evidence", {
            "knowledge_base_id": "demo",
            "source_id": "code",
            "path": "secret.py",
            "revision": secret_commit,
        })
    assert exc_branch.value.code == "RAW_ACCESS_DENIED"
