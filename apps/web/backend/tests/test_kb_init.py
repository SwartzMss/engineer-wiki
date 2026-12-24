from __future__ import annotations

import io
import subprocess
from pathlib import Path

import yaml
from docx import Document
from fastapi.testclient import TestClient

from engineer_wiki_web.authorization import AuthorizationStore, Principal
from engineer_wiki_web.local_auth import LocalAuthStore
from engineer_wiki_web.main import app
from engineer_wiki_web.run_store import RunStore


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _git(repo, "config", "user.name", "Init Test")
    _git(repo, "config", "user.email", "init@example.invalid")
    _git(repo, "branch", "-M", "main")
    (repo / "src").mkdir(parents=True)
    (repo / "docs").mkdir(parents=True)
    (repo / "src" / "boot.py").write_text("def boot() -> int:\n    return 0\n", encoding="utf-8")
    (repo / "docs" / "spec.pdf").write_bytes(b"%PDF-1.4 mock\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "initial commit")
    return _git(repo, "rev-parse", "HEAD")


def _docx_bytes() -> bytes:
    doc = Document()
    doc.add_paragraph("Design spec overview")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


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


def _setup_unimported_workspace(tmp_path: Path, monkeypatch, *, with_raw_sources: bool = True):
    import engineer_wiki_web.settings as settings_module

    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings_module, "DEFAULT_WORKSPACE_ROOT", Path("."))

    git_rev = None
    raw_sources = []
    if with_raw_sources:
        git_rev = _init_git_repo(tmp_path / "raw" / "code-repo")
        docs_dir = tmp_path / "raw" / "design-docs"
        docs_dir.mkdir(parents=True)
        (docs_dir / "design.docx").write_bytes(_docx_bytes())
        raw_sources = [
            {"id": "code-repo", "adapter": "git", "location": "raw/code-repo", "ref": "main"},
            {"id": "design-docs", "adapter": "filesystem", "location": "raw/design-docs"},
        ]

    config = {
        "schema_version": 1,
        "workspace_root": ".",
        "knowledge_bases": [{
            "knowledge_base_id": "demo",
            "display_name": "Demo Engineering Wiki",
            "path": "knowledge/wiki",
            "raw_sources": raw_sources,
        }],
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    store = RunStore.for_workspace(tmp_path)
    auth = LocalAuthStore(store)
    acl = AuthorizationStore(store)
    admin_user = auth.create_initial_admin("wiki.admin", "correct horse battery staple")
    admin = Principal.from_user(admin_user)
    reader_user = auth.create_user(
        "wiki.reader",
        "reader password 12345",
        actor_principal_id=admin.principal_id,
        reason="Test regular reader",
    )
    acl.grant_role(admin, reader_user["user_id"], "demo", "reader", "grant reader")
    return {
        "store": store,
        "acl": acl,
        "admin": admin,
        "admin_user": admin_user,
        "reader_user": reader_user,
        "git_rev": git_rev,
    }


def test_init_preview_discovers_sources_formats_and_enforces_raw_acl(tmp_path: Path, monkeypatch):
    ctx = _setup_unimported_workspace(tmp_path, monkeypatch)

    # Regular reader without kb.import is denied.
    reader_client = _login_client("wiki.reader", "reader password 12345")
    assert reader_client.get("/api/v1/admin/knowledge-bases/demo/init-preview").status_code == 403
    assert reader_client.post(
        "/api/v1/admin/knowledge-bases/demo/init",
        json={"contract_version": "1", "idempotency_key": "reader-init-001", "mode": "scaffold"},
    ).status_code == 403

    # Admin without raw.read sees unauthorized sources and cannot initialize until granted.
    admin_client = _login_client("wiki.admin", "correct horse battery staple")
    preview_unauth = admin_client.get("/api/v1/admin/knowledge-bases/demo/init-preview")
    assert preview_unauth.status_code == 200, preview_unauth.text
    data_unauth = preview_unauth.json()
    assert data_unauth["initialized"] is False
    assert data_unauth["can_initialize"] is False
    assert set(data_unauth["permissions"]["missing_raw_read_sources"]) == {"code-repo", "design-docs"}
    assert all(src["status"] == "unauthorized" and src["revision"] is None for src in data_unauth["raw_sources"])

    denied_init = admin_client.post(
        "/api/v1/admin/knowledge-bases/demo/init",
        json={"contract_version": "1", "idempotency_key": "admin-init-denied-1", "mode": "scaffold"},
    )
    assert denied_init.status_code == 403
    assert denied_init.json()["detail"]["code"] == "RAW_ACCESS_DENIED"

    # Grant raw.read to admin and re-preview.
    for sid in ("code-repo", "design-docs"):
        ctx["acl"].grant_raw_read(ctx["admin"], ctx["admin_user"]["user_id"], "demo", sid, "init grant")

    preview_ok = admin_client.get("/api/v1/admin/knowledge-bases/demo/init-preview")
    assert preview_ok.status_code == 200, preview_ok.text
    data = preview_ok.json()
    assert data["initialized"] is False
    assert data["can_initialize"] is True
    assert data["recommended_mode"] == "scaffold"
    assert data["existing_wiki"]["directory_exists"] is False

    by_id = {src["id"]: src for src in data["raw_sources"]}
    assert by_id["code-repo"]["status"] == "ready"
    assert by_id["code-repo"]["revision"] == ctx["git_rev"]
    assert by_id["code-repo"]["code_intel_file_count"] == 1
    assert by_id["code-repo"]["unsupported_formats"] == [
        {"extension": ".pdf", "count": 1, "sample_paths": ["docs/spec.pdf"]},
    ]
    assert by_id["design-docs"]["status"] == "ready"
    assert by_id["design-docs"]["docx_count"] == 1
    assert data["capabilities"]["document_parser"]["needed"] is True
    assert data["capabilities"]["code_intel"]["needed"] is True


def test_init_scaffold_creates_published_head_without_mutating_workspace_and_is_idempotent(
    tmp_path: Path, monkeypatch,
):
    ctx = _setup_unimported_workspace(tmp_path, monkeypatch)
    for sid in ("code-repo", "design-docs"):
        ctx["acl"].grant_raw_read(ctx["admin"], ctx["admin_user"]["user_id"], "demo", sid, "init grant")

    admin_client = _login_client("wiki.admin", "correct horse battery staple")

    # Before init, Reader returns 409 KB_NOT_IMPORTED.
    before = admin_client.get("/api/v1/knowledge-bases/demo/snapshot")
    assert before.status_code == 409
    assert before.json()["detail"]["code"] == "KB_NOT_IMPORTED"

    # Initialize via scaffold mode (configured knowledge/wiki does not even exist on disk!).
    init_payload = {
        "contract_version": "1",
        "idempotency_key": "web-init-scaffold-001",
        "mode": "scaffold",
        "reason": "Cold-start KB via Web UI",
    }
    resp = admin_client.post("/api/v1/admin/knowledge-bases/demo/init", json=init_payload)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["mode"] == "scaffold"
    assert body["status"] == "published"
    assert body["visibility_mode"] == "source_intersection"
    assert body["release_sequence"] == 1
    assert body["created"] is True
    assert not (tmp_path / "knowledge" / "wiki").exists()  # Never mutates workspace path!

    # Reader immediately sees the frozen starter index.md!
    snap_resp = admin_client.get("/api/v1/knowledge-bases/demo/snapshot")
    assert snap_resp.status_code == 200, snap_resp.text
    snap = snap_resp.json()
    assert snap["snapshot_id"] == body["snapshot_id"]
    assert len(snap["pages"]) == 1
    page_id = snap["pages"][0]["page_id"]
    page_resp = admin_client.get(f"/api/v1/knowledge-bases/demo/pages/{page_id}")
    assert page_resp.status_code == 200
    markdown = page_resp.json()["markdown"]
    assert "Demo Engineering Wiki" in markdown
    assert "`code-repo`" in markdown
    assert "`design-docs`" in markdown
    assert "docs/spec.pdf" in markdown

    # Same idempotency key replays cleanly as no-op.
    replay = admin_client.post("/api/v1/admin/knowledge-bases/demo/init", json=init_payload)
    assert replay.status_code == 201
    assert replay.json()["no_op"] is True
    assert replay.json()["created"] is False

    # Different idempotency key is rejected fail-closed with 409 KB_ALREADY_IMPORTED.
    dup = admin_client.post(
        "/api/v1/admin/knowledge-bases/demo/init",
        json={**init_payload, "idempotency_key": "web-init-scaffold-002"},
    )
    assert dup.status_code == 409
    assert dup.json()["detail"]["code"] == "KB_ALREADY_IMPORTED"


def test_init_protects_existing_markdown_and_supports_existing_mode_import(
    tmp_path: Path, monkeypatch,
):
    ctx = _setup_unimported_workspace(tmp_path, monkeypatch)
    for sid in ("code-repo", "design-docs"):
        ctx["acl"].grant_raw_read(ctx["admin"], ctx["admin_user"]["user_id"], "demo", sid, "init grant")

    wiki_dir = tmp_path / "knowledge" / "wiki"
    wiki_dir.mkdir(parents=True)
    (wiki_dir / "index.md").write_text("# Handcrafted Overview\n\nHuman authored content.\n", encoding="utf-8")

    admin_client = _login_client("wiki.admin", "correct horse battery staple")
    preview = admin_client.get("/api/v1/admin/knowledge-bases/demo/init-preview").json()
    assert preview["recommended_mode"] == "existing"
    assert preview["existing_wiki"]["markdown_count"] == 1
    assert preview["existing_wiki"]["files"] == ["index.md"]

    # Scaffold without ignore_existing refuses to discard existing Markdown.
    blocked = admin_client.post(
        "/api/v1/admin/knowledge-bases/demo/init",
        json={"contract_version": "1", "idempotency_key": "scaffold-blocked-001", "mode": "scaffold"},
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "INIT_EXISTING_WIKI_DETECTED"

    # Existing mode preserves human-authored Markdown.
    imported = admin_client.post(
        "/api/v1/admin/knowledge-bases/demo/init",
        json={
            "contract_version": "1",
            "idempotency_key": "existing-import-001",
            "mode": "existing",
            "reason": "Import existing human wiki",
            "file_classifications": {"index.md": ["code-repo", "design-docs"]},
        },
    )
    assert imported.status_code == 201, imported.text
    assert imported.json()["mode"] == "existing"
    snap = admin_client.get("/api/v1/knowledge-bases/demo/snapshot").json()
    page = admin_client.get(f"/api/v1/knowledge-bases/demo/pages/{snap['pages'][0]['page_id']}").json()
    assert "Human authored content." in page["markdown"]


def test_init_standalone_kb_without_raw_sources_requires_declassify(tmp_path: Path, monkeypatch):
    ctx = _setup_unimported_workspace(tmp_path, monkeypatch, with_raw_sources=False)
    admin_client = _login_client("wiki.admin", "correct horse battery staple")

    preview = admin_client.get("/api/v1/admin/knowledge-bases/demo/init-preview").json()
    assert preview["can_initialize"] is False
    assert preview["permissions"]["can_declassify"] is False

    denied = admin_client.post(
        "/api/v1/admin/knowledge-bases/demo/init",
        json={"contract_version": "1", "idempotency_key": "standalone-init-001", "mode": "scaffold"},
    )
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "KB_DECLASSIFY_REQUIRED"

    ctx["acl"].grant_special_permission(
        ctx["admin"], ctx["admin_user"]["user_id"], "demo", "kb.declassify", "allow standalone init",
    )
    ok = admin_client.post(
        "/api/v1/admin/knowledge-bases/demo/init",
        json={"contract_version": "1", "idempotency_key": "standalone-init-002", "mode": "scaffold"},
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["visibility_mode"] == "kb_readers"
