from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from docx import Document

from engineer_wiki_web.authorization import AuthorizationStore, Principal
from engineer_wiki_web.local_auth import LocalAuthStore
from engineer_wiki_web.mcp_server import (
    SERVER_NAME,
    TOOL_DEFINITIONS,
    EngineerWikiMcpServer,
)
from engineer_wiki_web.models import KnowledgeBase
from engineer_wiki_web.run_store import RunStore
from engineer_wiki_web.settings import Settings
from engineer_wiki_web.snapshot_service import InitialImportRequest, SnapshotService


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
    _git(repo, "config", "user.name", "MCP Test")
    _git(repo, "config", "user.email", "mcp@example.invalid")
    _git(repo, "branch", "-M", "main")


def _make_docx_bytes(*paragraphs: str) -> bytes:
    doc = Document()
    for text in paragraphs:
        doc.add_paragraph(text)
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Timeout"
    table.cell(0, 1).text = "500 ms watchdog limit"
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _call_mcp_tool(server: EngineerWikiMcpServer, name: str, arguments: dict | None = None) -> tuple[bool, dict]:
    resp = server.handle_message({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
    })
    assert resp is not None
    assert "result" in resp
    result = resp["result"]
    payload = json.loads(result["content"][0]["text"])
    return bool(result["isError"]), payload


def _build_published_workspace(tmp_path: Path, monkeypatch) -> dict:
    """Create a realistic Published KB with Git code chain, DOCX source, and multiple principals."""
    import engineer_wiki_web.settings as settings_module

    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings_module, "DEFAULT_WORKSPACE_ROOT", Path("."))

    # 1. Git raw source with 3-file call chain.
    repo = tmp_path / "raw" / "code-repo"
    _init_git_repo(repo)
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "engine.py").write_text(
        "def arm_watchdog(limit_ms: int) -> bool:\n"
        "    return limit_ms > 0\n",
        encoding="utf-8",
    )
    (repo / "src" / "service.py").write_text(
        "from src.engine import arm_watchdog\n\n"
        "def schedule_init() -> bool:\n"
        "    return arm_watchdog(500)\n",
        encoding="utf-8",
    )
    (repo / "src" / "app.py").write_text(
        "from src.service import schedule_init\n\n"
        "def dispatch_boot() -> bool:\n"
        "    return schedule_init()\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "v1 initial chain")
    rev_v1 = _git(repo, "rev-parse", "HEAD")

    # 2. Filesystem raw source with DOCX design spec.
    docs_dir = tmp_path / "raw" / "design-docs"
    docs_dir.mkdir(parents=True)
    docx_bytes = _make_docx_bytes(
        "Watchdog Design Spec",
        "Boot path arms the hardware watchdog before enabling interrupts.",
    )
    docx_sha = hashlib.sha256(docx_bytes).hexdigest()
    (docs_dir / "watchdog.docx").write_bytes(docx_bytes)

    # 3. Wiki pages with Evidence footnotes + one orphan page.
    wiki = tmp_path / "knowledge" / "wiki"
    (wiki / "architecture").mkdir(parents=True)
    (wiki / "orphan").mkdir(parents=True)
    (wiki / "index.md").write_text(
        "# System Overview\n\n"
        "Startup calls `dispatch_boot()` to initialize the watchdog subsystem.[^boot]\n\n"
        "See [Boot Flow](architecture/flow.md).\n\n"
        f"[^boot]: source=code-repo; revision={rev_v1}; locator=git.line_range(src/app.py#L3-L4)\n",
        encoding="utf-8",
    )
    (wiki / "architecture" / "flow.md").write_text(
        "# Boot Flow\n\n"
        "`schedule_init()` delegates to `arm_watchdog()` with a 500 ms timeout.[^svc]\n\n"
        f"[^svc]: source=code-repo; revision={rev_v1}; locator=git.line_range(src/service.py#L3-L4)\n",
        encoding="utf-8",
    )
    (wiki / "orphan" / "stray.md").write_text(
        "# Stray Notes\n\nUnlinked page for orphan diagnostic coverage.\n",
        encoding="utf-8",
    )

    demo_kb_dict = {
        "knowledge_base_id": "demo",
        "display_name": "Demo Engineering Wiki",
        "path": "knowledge/wiki",
        "raw_sources": [
            {
                "id": "code-repo",
                "adapter": "git",
                "location": "raw/code-repo",
                "ref": "main",
            },
            {
                "id": "design-docs",
                "adapter": "filesystem",
                "location": "raw/design-docs",
            },
        ],
    }
    config = {
        "schema_version": 1,
        "workspace_root": ".",
        "knowledge_bases": [
            demo_kb_dict,
            {
                "knowledge_base_id": "unimported",
                "display_name": "Unimported KB",
                "path": "knowledge/unimported",
                "raw_sources": [],
            },
        ],
    }
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    # Bootstrap local admin, producer, reader-with-raw, and reader-without-raw.
    store = RunStore.for_workspace(tmp_path)
    auth = LocalAuthStore(store)
    acl = AuthorizationStore(store)
    admin_user = auth.create_initial_admin("wiki.admin", "correct horse battery staple")
    admin = Principal.from_user(admin_user)
    acl.grant_special_permission(
        admin, admin_user["user_id"], "demo", "kb.declassify", "import non-raw orphan page",
    )
    acl.grant_raw_read(admin, admin_user["user_id"], "demo", "code-repo", "import grant")
    acl.grant_raw_read(admin, admin_user["user_id"], "demo", "design-docs", "import grant")

    # Publish `demo` with source_intersection visibility (requiring raw.read on code-repo & design-docs).
    demo_kb = KnowledgeBase.model_validate(demo_kb_dict)
    snapshot_service = SnapshotService(store, tmp_path)
    snapshot_service.import_initial(
        demo_kb,
        admin,
        InitialImportRequest(
            contract_version="1",
            idempotency_key="mcp-test-import-demo",
            reason="Publish demo KB for MCP verification",
            file_classifications={
                "index.md": ["code-repo"],
                "architecture/flow.md": ["code-repo", "design-docs"],
                "orphan/stray.md": [],
            },
        ),
    )
    head = snapshot_service.get_head("demo")
    assert head is not None and head["status"] == "published"
    assert head["visibility_manifest"]["visibility_mode"] == "source_intersection"

    producer_user = auth.create_user(
        "alice.producer", "alice producer password 123",
        actor_principal_id=admin.principal_id, reason="producer with raw.read",
    )
    acl.grant_role(admin, producer_user["user_id"], "demo", "producer", "grant producer")
    acl.grant_raw_read(admin, producer_user["user_id"], "demo", "code-repo", "allow code-repo")
    acl.grant_raw_read(admin, producer_user["user_id"], "demo", "design-docs", "allow design-docs")

    reader_with_raw = auth.create_user(
        "bob.reader", "bob reader password 123",
        actor_principal_id=admin.principal_id, reason="reader with raw.read",
    )
    acl.grant_role(admin, reader_with_raw["user_id"], "demo", "reader", "grant reader")
    acl.grant_role(admin, reader_with_raw["user_id"], "unimported", "reader", "grant reader")
    acl.grant_raw_read(admin, reader_with_raw["user_id"], "demo", "code-repo", "allow code-repo")
    acl.grant_raw_read(admin, reader_with_raw["user_id"], "demo", "design-docs", "allow design-docs")

    reader_no_raw = auth.create_user(
        "carol.noraw", "carol reader password 123",
        actor_principal_id=admin.principal_id, reason="reader without raw.read",
    )
    acl.grant_role(admin, reader_no_raw["user_id"], "demo", "reader", "grant reader only")

    # Commit v2 in git repo: shift engine.py and app.py to trigger direct + transitive impact + line drift!
    padding = "".join(f"# shift line {i}\n" for i in range(1, 15))
    (repo / "src" / "engine.py").write_text(
        padding + "def arm_watchdog(limit_ms: int) -> bool:\n    return limit_ms >= 500\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "v2 update engine watchdog")
    rev_v2 = _git(repo, "rev-parse", "HEAD")

    # Dirty uncommitted working-tree mutation: MUST NOT leak into pinned MCP raw reads!
    (repo / "src" / "app.py").write_text(
        "UNCOMMITTED_DIRTY_SECRET_LINE = True\n",
        encoding="utf-8",
    )

    settings = Settings.from_config_path(config_path)
    return {
        "settings": settings,
        "config_path": config_path,
        "rev_v1": rev_v1,
        "rev_v2": rev_v2,
        "docx_sha": docx_sha,
        "admin": admin,
        "reader_with_raw": reader_with_raw,
        "reader_no_raw": reader_no_raw,
        "store": store,
    }


def test_mcp_jsonrpc_handshake_errors_and_tool_listing(tmp_path: Path, monkeypatch):
    ctx = _build_published_workspace(tmp_path, monkeypatch)
    server = EngineerWikiMcpServer(ctx["settings"], "alice.producer")

    init = server.handle_message({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test"}},
    })
    assert init is not None
    assert init["result"]["protocolVersion"] == "2025-03-26"
    assert init["result"]["serverInfo"]["name"] == SERVER_NAME

    # Notifications receive no reply.
    assert server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    # Ping succeeds.
    assert server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"}) == {
        "jsonrpc": "2.0", "id": 2, "result": {},
    }

    # tools/list exposes all 8 read-only tools.
    listed = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert listed is not None
    tools = listed["result"]["tools"]
    assert len(tools) == len(TOOL_DEFINITIONS) == 8
    assert all(tool["annotations"]["readOnlyHint"] is True for tool in tools)
    assert all(tool["annotations"]["destructiveHint"] is False for tool in tools)

    # Unknown method -> -32601; parse error via stdio -> -32700.
    unknown = server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "resources/list"})
    assert unknown["error"]["code"] == -32601

    out = io.StringIO()
    server.serve_stdio(io.StringIO("{not valid json\n"), out)
    err_obj = json.loads(out.getvalue().strip())
    assert err_obj["error"]["code"] == -32700


def test_mcp_all_eight_tools_end_to_end_and_git_dirty_tree_isolation(tmp_path: Path, monkeypatch):
    ctx = _build_published_workspace(tmp_path, monkeypatch)
    server = EngineerWikiMcpServer(ctx["settings"], "alice.producer")

    # 1. wiki_list_kbs
    is_err, kbs = _call_mcp_tool(server, "wiki_list_kbs")
    assert not is_err
    demo_kb = next(item for item in kbs["knowledge_bases"] if item["knowledge_base_id"] == "demo")
    assert demo_kb["readable"] is True
    assert demo_kb["publication_status"] == "published"
    assert {s["id"] for s in demo_kb["authorized_raw_sources"]} == {"code-repo", "design-docs"}
    assert "location" not in json.dumps(demo_kb)

    # 2. wiki_list_pages (full and filtered)
    is_err, pages = _call_mcp_tool(server, "wiki_list_pages", {"knowledge_base_id": "demo"})
    assert not is_err
    assert pages["total"] == 3
    index_page = next(p for p in pages["pages"] if p["path"] == "index.md")
    is_err, arch_pages = _call_mcp_tool(
        server, "wiki_list_pages", {"knowledge_base_id": "demo", "path_prefix": "architecture/"},
    )
    assert not is_err
    assert [p["path"] for p in arch_pages["pages"]] == ["architecture/flow.md"]

    # 3. wiki_read_page (by path and by page_id)
    is_err, page_by_path = _call_mcp_tool(
        server, "wiki_read_page", {"knowledge_base_id": "demo", "path": "index.md"},
    )
    assert not is_err
    assert page_by_path["page_id"] == index_page["page_id"]
    assert "dispatch_boot()" in page_by_path["markdown"]

    is_err, page_by_id = _call_mcp_tool(
        server, "wiki_read_page", {"knowledge_base_id": "demo", "page_id": index_page["page_id"]},
    )
    assert not is_err
    assert page_by_id["path"] == "index.md"

    # 4. wiki_search
    is_err, search_res = _call_mcp_tool(
        server, "wiki_search", {"knowledge_base_id": "demo", "query": "arm_watchdog"},
    )
    assert not is_err
    assert search_res["total"] >= 1
    assert search_res["results"][0]["path"] == "architecture/flow.md"

    # 5. wiki_graph
    is_err, graph_res = _call_mcp_tool(
        server, "wiki_graph", {"knowledge_base_id": "demo", "page_id": index_page["page_id"], "direction": "outgoing"},
    )
    assert not is_err
    assert len(graph_res["edges"]) == 1
    assert graph_res["edges"][0]["target_path"] == "architecture/flow.md"

    # 6. wiki_code_intel (find_symbol + trace multi-hop call chain)
    is_err, sym_res = _call_mcp_tool(
        server,
        "wiki_code_intel",
        {
            "knowledge_base_id": "demo",
            "source_id": "code-repo",
            "op": "find_symbol",
            "query": "dispatch_boot",
        },
    )
    assert not is_err
    assert sym_res["revision"] == ctx["rev_v2"]
    matches = sym_res["result"]
    assert matches and matches[0]["name"] == "dispatch_boot"
    boot_sym_id = matches[0]["symbol_id"]

    is_err, trace_res = _call_mcp_tool(
        server,
        "wiki_code_intel",
        {
            "knowledge_base_id": "demo",
            "source_id": "code-repo",
            "op": "trace",
            "symbol_id": boot_sym_id,
            "direction": "callees",
            "max_depth": 4,
        },
    )
    assert not is_err
    traced_names = {node["name"] for node in trace_res["result"]["nodes"]}
    assert {"dispatch_boot", "schedule_init", "arm_watchdog"}.issubset(traced_names)

    # 7. wiki_read_raw_evidence: Git pinned commit ignores dirty working tree!
    is_err, raw_text = _call_mcp_tool(
        server,
        "wiki_read_raw_evidence",
        {
            "knowledge_base_id": "demo",
            "source_id": "code-repo",
            "path": "src/app.py",
            "line_start": 1,
            "line_end": 4,
        },
    )
    assert not is_err
    assert raw_text["revision"] == ctx["rev_v2"]
    assert "UNCOMMITTED_DIRTY_SECRET_LINE" not in raw_text["numbered_excerpt"]
    assert "def dispatch_boot()" in raw_text["numbered_excerpt"]
    assert raw_text["evidence_locator"] == "git.line_range(src/app.py#L1-L4)"

    # Historical revision override reads v1 of engine.py (only 2 lines before v2 padding).
    is_err, hist_text = _call_mcp_tool(
        server,
        "wiki_read_raw_evidence",
        {
            "knowledge_base_id": "demo",
            "source_id": "code-repo",
            "path": "src/engine.py",
            "line_start": 1,
            "line_end": 2,
            "revision": ctx["rev_v1"],
        },
    )
    assert not is_err
    assert hist_text["revision"] == ctx["rev_v1"]
    assert hist_text["line_count"] == 2
    assert "return limit_ms > 0" in hist_text["numbered_excerpt"]

    # DOCX preview and exact block locator.
    is_err, docx_preview = _call_mcp_tool(
        server,
        "wiki_read_raw_evidence",
        {
            "knowledge_base_id": "demo",
            "source_id": "design-docs",
            "path": "watchdog.docx",
        },
    )
    assert not is_err
    assert docx_preview["content_type"] == "document"
    assert docx_preview["file_sha256"] == ctx["docx_sha"]
    assert docx_preview["total_blocks"] >= 3

    is_err, docx_block = _call_mcp_tool(
        server,
        "wiki_read_raw_evidence",
        {
            "knowledge_base_id": "demo",
            "source_id": "design-docs",
            "path": "watchdog.docx",
            "locator": "table:1/row:1/cell:2",
        },
    )
    assert not is_err
    assert "500 ms watchdog limit" in docx_block["text"]
    assert docx_block["evidence_locator"] == "document.block(watchdog.docx#table:1/row:1/cell:2)"

    # Rejects DOCX with line numbers and path traversal.
    is_err, bad_docx = _call_mcp_tool(
        server,
        "wiki_read_raw_evidence",
        {"knowledge_base_id": "demo", "source_id": "design-docs", "path": "watchdog.docx", "line_start": 1},
    )
    assert is_err and bad_docx["error"]["code"] == "INVALID_PARAMS"

    is_err, bad_path = _call_mcp_tool(
        server,
        "wiki_read_raw_evidence",
        {"knowledge_base_id": "demo", "source_id": "code-repo", "path": "../config.yaml"},
    )
    assert is_err and bad_path["error"]["code"] == "INVALID_PARAMS"

    # 8. wiki_raw_impact
    is_err, impact = _call_mcp_tool(server, "wiki_raw_impact", {"knowledge_base_id": "demo"})
    assert not is_err
    assert impact["status"] == "changes_detected"
    assert impact["summary"]["orphan_page_count"] == 1
    assert impact["summary"]["transitive_affected_page_count"] >= 1


def test_mcp_enforces_live_acl_visibility_and_user_disablement(tmp_path: Path, monkeypatch):
    ctx = _build_published_workspace(tmp_path, monkeypatch)

    # Reader WITH raw.read but WITHOUT kb.produce:
    bob = EngineerWikiMcpServer(ctx["settings"], "bob.reader")
    is_err, pages = _call_mcp_tool(bob, "wiki_list_pages", {"knowledge_base_id": "demo"})
    assert not is_err and pages["total"] == 3

    is_err, impact_denied = _call_mcp_tool(bob, "wiki_raw_impact", {"knowledge_base_id": "demo"})
    assert is_err and impact_denied["error"]["code"] == "PERMISSION_DENIED"

    # Unimported KB is rejected fail-closed.
    is_err, unimported = _call_mcp_tool(bob, "wiki_list_pages", {"knowledge_base_id": "unimported"})
    assert is_err and unimported["error"]["code"] == "KB_NOT_IMPORTED"

    # Reader WITHOUT raw.read: blocked on source_intersection KB, raw evidence, and code intel!
    carol = EngineerWikiMcpServer(ctx["settings"], "carol.noraw")
    is_err, kbs = _call_mcp_tool(carol, "wiki_list_kbs")
    assert not is_err
    demo_entry = next(item for item in kbs["knowledge_bases"] if item["knowledge_base_id"] == "demo")
    assert demo_entry["readable"] is False
    assert demo_entry["publication_status"] == "restricted"
    assert demo_entry["authorized_raw_sources"] == []

    is_err, pages_denied = _call_mcp_tool(carol, "wiki_list_pages", {"knowledge_base_id": "demo"})
    assert is_err and pages_denied["error"]["code"] == "RAW_ACCESS_DENIED"

    is_err, raw_denied = _call_mcp_tool(
        carol,
        "wiki_read_raw_evidence",
        {"knowledge_base_id": "demo", "source_id": "code-repo", "path": "src/app.py"},
    )
    assert is_err and raw_denied["error"]["code"] == "RAW_ACCESS_DENIED"

    is_err, ci_denied = _call_mcp_tool(
        carol,
        "wiki_code_intel",
        {"knowledge_base_id": "demo", "source_id": "code-repo", "op": "list_concepts"},
    )
    assert is_err and ci_denied["error"]["code"] == "RAW_ACCESS_DENIED"

    # Live user disablement takes effect immediately on the SAME server instance!
    LocalAuthStore(ctx["store"]).set_user_enabled(
        ctx["reader_with_raw"]["user_id"],
        False,
        actor_principal_id=ctx["admin"].principal_id,
        reason="Revoke MCP access immediately",
    )
    is_err, disabled = _call_mcp_tool(bob, "wiki_list_kbs")
    assert is_err and disabled["error"]["code"] == "PRINCIPAL_UNAVAILABLE"


def test_mcp_stdio_subprocess_smoke(tmp_path: Path, monkeypatch):
    ctx = _build_published_workspace(tmp_path, monkeypatch)
    requests = "\n".join([
        json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "smoke"}},
        }),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        json.dumps({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "wiki_search",
                "arguments": {"knowledge_base_id": "demo", "query": "dispatch_boot"},
            },
        }),
    ]) + "\n"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "engineer_wiki_web.mcp_server",
            "--config",
            str(ctx["config_path"]),
            "--principal",
            "alice.producer",
        ],
        input=requests,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 3  # notification produces no response
    r1, r2, r3 = (json.loads(line) for line in lines)
    assert r1["id"] == 1 and r1["result"]["serverInfo"]["name"] == SERVER_NAME
    assert r2["id"] == 2 and len(r2["result"]["tools"]) == 8
    assert r3["id"] == 3 and r3["result"]["isError"] is False
    search_payload = json.loads(r3["result"]["content"][0]["text"])
    assert search_payload["total"] >= 1
    assert search_payload["results"][0]["path"] == "index.md"
