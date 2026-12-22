"""Tests for conservative change impact mapping and real-repo PoC verification."""

from __future__ import annotations

from pathlib import Path

from engineer_wiki_code_intel import (
    CodeGraphStore,
    CodeInvestigationSession,
    analyze_changed_files_impact,
    discover_concepts,
    extract_code_graph,
)

MONOREPO_ROOT = Path(__file__).resolve().parents[3]


def test_change_impact_propagates_callers_concepts_wiki_and_flags_unknown(tmp_path: Path):
    repo = tmp_path / "src-repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "low.py").write_text(
        """def compute_timeout() -> int:
    return 500
""",
        encoding="utf-8",
    )
    (repo / "src" / "high.py").write_text(
        """from src.low import compute_timeout

def start_service() -> int:
    return compute_timeout()
""",
        encoding="utf-8",
    )

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "startup.md").write_text(
        """# Startup

Service startup uses the configured timeout[^e1].

[^e1]: source=app-src; revision=sha256:abc; locator=filesystem.line_range(src/high.py#L3-L4)
""",
        encoding="utf-8",
    )
    (wiki / "ambiguous.md").write_text(
        """# Ambiguous

Some claim[^e2].

[^e2]: source=app-src; revision=sha256:abc; locator=custom.unknown_scheme(foo)
""",
        encoding="utf-8",
    )

    snapshot = extract_code_graph(repo, source_id="app-src", prefer_git=False)
    store = CodeGraphStore(tmp_path / "graph.sqlite3")
    store.write_snapshot(snapshot, discover_concepts(snapshot))

    # Changing src/low.py propagates to src/high.py::start_service and maps to startup.md!
    impact = analyze_changed_files_impact(
        store,
        ["src/low.py"],
        wiki_root=wiki,
    )
    assert impact["impact_status"] == "affected"
    assert any(s["symbol_id"] == "src/low.py::compute_timeout" for s in impact["directly_affected_symbols"])
    assert any(c["symbol_id"] == "src/high.py::start_service" for c in impact["propagated_callers"])
    assert any(c["concept_id"] == "concept:src" for c in impact["affected_concepts"])
    assert any(p["wiki_page"] == "startup.md" for p in impact["affected_wiki_pages"])
    assert any(u["page"] == "ambiguous.md" for u in impact["unknown_wiki_pages"])

    # Changing an unindexed config file conservatively yields impact_status == "unknown"
    unknown_impact = analyze_changed_files_impact(store, ["deploy/secret.yaml"], wiki_root=wiki)
    assert unknown_impact["impact_status"] == "unknown"
    assert unknown_impact["unindexed_or_unknown_files"] == ["deploy/secret.yaml"]


def test_poc_on_shared_cpp_fixture_and_monorepo_subset(tmp_path: Path):
    """Verify PoC works against Engineer Wiki's own shared acceptance fixture & backend."""
    fixture_raw = MONOREPO_ROOT / "tests" / "fixtures" / "engineering-wiki-sample" / "raw"
    fixture_wiki = MONOREPO_ROOT / "tests" / "fixtures" / "engineering-wiki-sample" / "wiki"

    snapshot = extract_code_graph(fixture_raw, source_id="sample-raw", prefer_git=False)
    store = CodeGraphStore(tmp_path / "fixture.sqlite3")
    store.write_snapshot(snapshot, discover_concepts(snapshot))

    session = CodeInvestigationSession(store, repo_root=fixture_raw)
    syms = session.find_symbol("waitForReady")
    assert len(syms) == 1
    assert syms[0]["file_path"] == "src/startup.cpp"

    impact = analyze_changed_files_impact(
        store,
        ["src/startup.cpp"],
        wiki_root=fixture_wiki,
    )
    assert impact["impact_status"] == "affected"
    assert any(
        p["wiki_page"] == "architecture/startup.md" for p in impact["affected_wiki_pages"]
    )
