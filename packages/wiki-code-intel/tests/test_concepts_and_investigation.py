"""Tests for evidence-grounded Concept Discovery and auditable Investigation Session."""

from __future__ import annotations

from pathlib import Path

import pytest

from engineer_wiki_code_intel import (
    CodeGraphStore,
    CodeInvestigationSession,
    discover_concepts,
    extract_code_graph,
)


def test_concept_discovery_binds_evidence_and_marks_empty_module_unknown(tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / "core").mkdir(parents=True)
    (repo / "core" / "engine.py").write_text(
        '''"""Execution engine."""

def run_pipeline(x: int) -> int:
    return x + 1
''',
        encoding="utf-8",
    )
    (repo / "empty_mod").mkdir(parents=True)
    (repo / "empty_mod" / "notes.py").write_text("# comment only, no definitions\n", encoding="utf-8")

    snapshot = extract_code_graph(repo, source_id="test-repo", prefer_git=False)
    concepts = {c.concept_id: c for c in discover_concepts(snapshot)}

    assert concepts["concept:core"].status == "verified"
    assert len(concepts["concept:core"].evidence) >= 1
    assert concepts["concept:core"].evidence[0].revision == snapshot.source_revision.revision
    assert concepts["concept:core"].evidence[0].locator.startswith("filesystem.line_range(core/engine.py#L")

    assert concepts["concept:empty-mod"].status == "unknown"
    assert concepts["concept:empty-mod"].evidence == ()


def test_investigation_session_traces_cross_file_chain_and_records_audit_trace(tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / "a").mkdir(parents=True)
    (repo / "b").mkdir(parents=True)
    (repo / "c").mkdir(parents=True)

    (repo / "c" / "leaf.py").write_text(
        """def leaf_op(v: int) -> int:
    return v * 2
""",
        encoding="utf-8",
    )
    (repo / "b" / "middle.py").write_text(
        """from c.leaf import leaf_op

def middle_op(v: int) -> int:
    return leaf_op(v)
""",
        encoding="utf-8",
    )
    (repo / "a" / "entry.py").write_text(
        """from b.middle import middle_op

def entry_op(v: int) -> int:
    return middle_op(v)
""",
        encoding="utf-8",
    )

    snapshot = extract_code_graph(repo, source_id="chain-repo", prefer_git=False)
    store = CodeGraphStore(tmp_path / "graph.sqlite3")
    store.write_snapshot(snapshot, discover_concepts(snapshot))

    session = CodeInvestigationSession(store, repo_root=repo)
    found = session.find_symbol("entry_op")
    assert len(found) == 1

    trace_res = session.trace_call_chain(found[0]["symbol_id"], direction="callees", max_depth=4)
    assert trace_res["found"] is True
    assert trace_res["cross_file_hops"] >= 2
    node_ids = {n["symbol_id"] for n in trace_res["nodes"]}
    assert node_ids == {
        "a/entry.py::entry_op",
        "b/middle.py::middle_op",
        "c/leaf.py::leaf_op",
    }

    evidence = session.read_source_evidence("c/leaf.py", 1, 2)
    assert "def leaf_op" in evidence["content"]
    assert evidence["revision"] == snapshot.source_revision.revision

    # Reject path traversal outside repo root
    with pytest.raises(ValueError):
        session.read_source_evidence("../outside.py", 1, 2)

    report = session.export_investigation_report()
    assert report["tool_calls_count"] == 3
    assert [step["tool_name"] for step in report["trace"]] == [
        "find_symbol",
        "trace_call_chain",
        "read_source_evidence",
    ]
    assert any("c/leaf.py#L1-L2" in loc for loc in report["verified_evidence_locators"])
