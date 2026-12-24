"""Wave 3 regression tests: Evidence/Lint parity, Code-Intel batch/accuracy, DOCX merged cells, RunStore & MCP."""
from __future__ import annotations

import importlib.util
import io
import sqlite3
import subprocess
from pathlib import Path

import pytest

from engineer_wiki_code_intel import (
    CodeGraphStore,
    CodeInvestigationSession,
    SourceRevision,
    analyze_changed_files_impact,
    extract_code_graph_from_blobs,
)
from engineer_wiki_document import parse_document_bytes
from engineer_wiki_web.code_intel_service import load_or_build_code_graph
from engineer_wiki_web.deepquery_snapshot import build_raw_catalog, cleanup_raw_snapshot
from engineer_wiki_web.markdown_footnotes import fenced_line_mask, footnote_definitions
from engineer_wiki_web.mcp_server import SUPPORTED_PROTOCOL_VERSIONS, EngineerWikiMcpServer
from engineer_wiki_web.models import KnowledgeBase, RawSource
from engineer_wiki_web.run_store import RunStore
from engineer_wiki_web.settings import Settings
from engineer_wiki_web.snapshot_service import SnapshotService


def _load_validate_module():
    script = (
        Path(__file__).resolve().parents[4]
        / "packages" / "wiki-skills" / "skills" / "wiki-lint" / "scripts" / "validate.py"
    )
    spec = importlib.util.spec_from_file_location("wiki_lint_validate_w3", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_fenced_code_block_footnotes_are_ignored_across_backend_scanners(tmp_path: Path):
    md = tmp_path / "guide.md"
    md.write_text(
        "# Guide\n\n"
        "Example format:\n\n"
        "```markdown\n"
        "See[^example].\n\n"
        "[^example]: source=fake-src; revision=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa; "
        "locator=git.line_range(fake.py#L1-L2)\n"
        "```\n\n"
        "Real claim[^real].\n\n"
        "[^real]: source=real-src; revision=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb; "
        "locator=git.line_range(src/app.py#L10-L12)\n",
        encoding="utf-8",
    )
    lines = md.read_text(encoding="utf-8").splitlines()
    mask = fenced_line_mask(lines)
    assert any(mask)
    defs, _ = footnote_definitions(lines)
    assert set(defs) == {"real"}

    sources = SnapshotService._evidence_sources(md)
    assert list(sources) == ["real-src"]
    assert "fake-src" not in sources


def test_validate_py_accepts_docx_header_footer_tables_and_rejects_encoded_backslash(tmp_path: Path):
    mod = _load_validate_module()
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    sha = "a" * 64
    (wiki / "sources.yaml").write_text(
        "sources:\n"
        "  - id: docs\n"
        "    adapter: filesystem\n",
        encoding="utf-8",
    )
    (wiki / "index.md").write_text(
        "# Index\n\n"
        "- [Spec](spec.md)\n",
        encoding="utf-8",
    )
    (wiki / "spec.md").write_text(
        "# Spec\n\n"
        "Header table fact[^1]. Bad backslash[^2].\n\n"
        f"[^1]: source=docs; revision=sha256:{sha}; "
        f"locator=document.block(specs/design.docx#section:1/header/table:1/row:1/cell:2); "
        f"file_sha256={sha}; parser_version=1.0.0\n"
        f"[^2]: source=docs; revision=sha256:{sha}; "
        f"locator=filesystem.line_range(a%5Cb.py#L1-L2)\n",
        encoding="utf-8",
    )
    report = mod.Validator(wiki).run()
    codes = [(f["code"], f["message"]) for f in report["findings"]]
    assert not any(code == "INVALID_LOCATOR" and "section:1/header/table:1" in msg for code, msg in codes)
    assert any(code == "INVALID_LOCATOR_PATH" for code, _ in codes)


def test_code_intel_locator_encoding_dot_paths_like_escaping_and_caller_cross_file(tmp_path: Path):
    rev = SourceRevision(
        source_id="repo",
        adapter="git",
        revision="a" * 40,
        root_path="",
        is_dirty=False,
    )
    assert rev.format_locator("docs/my file.py", 1, 3) == "git.line_range(docs/my%20file.py#L1-L3)"

    blobs = [
        (".github/helper.py", b"def leaf_fn():\n    return 1\n"),
        ("pkg/mid.py", b"from .github import helper\ndef mid_fn():\n    return leaf_fn()\n"),
        ("pkg/top.py", b"def top_fn():\n    return mid_fn()\n"),
    ]
    snapshot = extract_code_graph_from_blobs(rev, blobs)
    db_path = tmp_path / "graph.sqlite3"
    store = CodeGraphStore(db_path)
    store.write_snapshot(snapshot, [])

    # LIKE wildcard escaping: '%' should not match all symbols.
    assert store.find_symbols("%") == []
    assert len(store.find_symbols("leaf_fn")) == 1

    # Impact preserves leading dot-directories like `.github/helper.py`.
    impact = analyze_changed_files_impact(store, ["./.github/helper.py"])
    assert impact["changed_files"] == [".github/helper.py"]
    assert any(s["qualified_name"] == "leaf_fn" for s in impact["directly_affected_symbols"])

    # Empty root_path never silently resolves to process CWD.
    session = CodeInvestigationSession(store)
    assert session.repo_root is None
    with pytest.raises(FileNotFoundError):
        session.read_source_evidence("pkg/top.py", 1, 2)

    # Multi-hop callers cross_file checks caller_file != current_node_file (not root_sym).
    leaf_id = store.find_symbols("leaf_fn")[0]["symbol_id"]
    chain = session.trace_call_chain(leaf_id, direction="callers", max_depth=4)
    assert chain["found"] is True
    assert chain["cross_file_hops"] == len(chain["edges"])


def test_code_intel_service_batch_git_reads_and_caches(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "ci@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "CI"], cwd=repo, check=True)
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("def alpha():\n    return 42\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("from src.a import alpha\ndef beta():\n    return alpha()\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    kb = KnowledgeBase(
        knowledge_base_id="demo",
        display_name="Demo",
        path="wiki",
        raw_sources=[RawSource(id="code", adapter="git", location="repo", ref="main")],
    )
    catalog_dir = tmp_path / "catalog"
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    catalog = build_raw_catalog(kb, tmp_path, catalog_dir)
    try:
        store1, stats1 = load_or_build_code_graph(state_dir, "demo", catalog.sources["code"])
        assert stats1["cache_hit"] is False
        assert stats1["files"] == 2
        assert store1.find_symbols("alpha")

        store2, stats2 = load_or_build_code_graph(state_dir, "demo", catalog.sources["code"])
        assert stats2["cache_hit"] is True
        assert store2.find_symbols("beta")
    finally:
        cleanup_raw_snapshot(catalog_dir)


def test_docx_parser_deduplicates_merged_cells_and_includes_nested_tables():
    from docx import Document

    doc = Document()
    table = doc.add_table(rows=2, cols=3)
    merged = table.cell(0, 0).merge(table.cell(0, 2))
    merged.text = "Merged Banner"
    table.cell(1, 0).text = "Left"
    nested = table.cell(1, 1).add_table(rows=1, cols=2)
    nested.cell(0, 0).text = "NestedA"
    nested.cell(0, 1).text = "NestedB"
    table.cell(1, 2).text = "Right"

    buf = io.BytesIO()
    doc.save(buf)
    parsed = parse_document_bytes(buf.getvalue(), "merged.docx")
    texts = [b["text"] for b in parsed["blocks"]]
    assert texts.count("Merged Banner") == 1
    assert any("NestedA" in t and "NestedB" in t for t in texts)


def test_run_store_v15_fast_path_skips_write_lock_on_reopen(tmp_path: Path):
    db_path = tmp_path / "runs.sqlite3"
    RunStore(db_path)

    # Hold an active write transaction on another connection; reopening an already-v15
    # RunStore should succeed via the read-only fast path without waiting for BEGIN IMMEDIATE.
    blocker = sqlite3.connect(db_path, isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        reopened = RunStore(db_path)
        assert reopened.database_path == db_path
    finally:
        blocker.rollback()
        blocker.close()


def test_mcp_protocol_fallback_prefers_latest_supported_version(tmp_path: Path):
    server = EngineerWikiMcpServer(
        Settings(workspace_root=tmp_path, config_path=tmp_path / "config.yaml", config_display_path="config.yaml"),
        principal_username="admin",
    )
    resp = server.handle_message({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2099-01-01"},
    })
    assert resp is not None
    assert resp["result"]["protocolVersion"] == SUPPORTED_PROTOCOL_VERSIONS[0]
