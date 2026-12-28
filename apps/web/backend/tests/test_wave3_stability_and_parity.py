"""Wave 3 regression tests: Evidence/Lint parity, DOCX merged cells & RunStore fast path."""
from __future__ import annotations

import importlib.util
import io
import sqlite3
from pathlib import Path

from engineer_wiki_document import parse_document_bytes
from engineer_wiki_web.markdown_footnotes import fenced_line_mask, footnote_definitions
from engineer_wiki_web.run_store import RunStore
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
