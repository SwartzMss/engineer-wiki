"""Tests for multi-language Code Graph extraction, revision pinning and SQLite store."""

from __future__ import annotations

from pathlib import Path

from engineer_wiki_code_intel import (
    CodeGraphStore,
    discover_concepts,
    extract_code_graph,
)


def _create_sample_repo(root: Path) -> Path:
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text('"""Core package."""\n', encoding="utf-8")
    (root / "pkg" / "auth.py").write_text(
        '''"""Authentication helpers."""

MAX_RETRIES = 3


def verify_token(token: str) -> bool:
    """Validate an opaque bearer token."""
    return bool(token)


class AuthService:
    """Handles request authorization."""

    def authorize(self, token: str) -> bool:
        return verify_token(token)
''',
        encoding="utf-8",
    )
    (root / "pkg" / "service.py").write_text(
        '''"""Application workflow service."""

from pkg.auth import AuthService, verify_token


def handle_request(token: str) -> bool:
    svc = AuthService()
    if not verify_token(token):
        return False
    return svc.authorize(token)
''',
        encoding="utf-8",
    )
    (root / "native").mkdir()
    (root / "native" / "startup.cpp").write_text(
        """constexpr int kStartupTimeoutMs = 500;

bool checkHealth() {
    return true;
}

bool waitForReady() {
    return checkHealth();
}
""",
        encoding="utf-8",
    )
    (root / "ui").mkdir()
    (root / "ui" / "api.ts").write_text(
        """export function fetchStatus(id: string) {
  return id;
}
""",
        encoding="utf-8",
    )
    (root / "ui" / "app.ts").write_text(
        """import { fetchStatus } from "./api";

export function loadDashboard(id: string) {
  return fetchStatus(id);
}
""",
        encoding="utf-8",
    )
    return root


def test_extracts_multilanguage_graphs_with_revision_and_sqlite_persistence(tmp_path: Path):
    repo = _create_sample_repo(tmp_path / "repo")
    snapshot = extract_code_graph(repo, source_id="sample-src", prefer_git=False)

    assert snapshot.source_revision.adapter == "filesystem"
    assert snapshot.source_revision.revision.startswith("sha256:")

    files = {f.file_path: f for f in snapshot.files}
    assert set(files) == {
        "native/startup.cpp",
        "pkg/__init__.py",
        "pkg/auth.py",
        "pkg/service.py",
        "ui/api.ts",
        "ui/app.ts",
    }
    assert files["pkg/auth.py"].language == "python"
    assert files["native/startup.cpp"].language == "cpp"
    assert files["ui/app.ts"].language == "typescript"

    symbols = {s.symbol_id: s for s in snapshot.symbols}
    assert "pkg/auth.py::verify_token" in symbols
    assert "pkg/auth.py::AuthService.authorize" in symbols
    assert "pkg/auth.py::MAX_RETRIES" in symbols
    assert "pkg/service.py::handle_request" in symbols
    assert "native/startup.cpp::kStartupTimeoutMs" in symbols
    assert "native/startup.cpp::waitForReady" in symbols
    assert "ui/app.ts::loadDashboard" in symbols
    assert "ui/api.ts::fetchStatus" in symbols

    # Every symbol carries exact revision and locator
    for sym in symbols.values():
        assert sym.source_id == "sample-src"
        assert sym.revision == snapshot.source_revision.revision
        assert sym.locator.startswith("filesystem.line_range(")

    # Cross-file Python & TS calls and C++ intra-file calls resolved
    resolved_pairs = {
        (e.caller_symbol_id, e.callee_symbol_id)
        for e in snapshot.call_edges
        if e.resolution_status == "resolved"
    }
    assert ("pkg/service.py::handle_request", "pkg/auth.py::verify_token") in resolved_pairs
    assert ("pkg/auth.py::AuthService.authorize", "pkg/auth.py::verify_token") in resolved_pairs
    assert ("native/startup.cpp::waitForReady", "native/startup.cpp::checkHealth") in resolved_pairs
    assert ("ui/app.ts::loadDashboard", "ui/api.ts::fetchStatus") in resolved_pairs

    # Store in SQLite and verify queries
    db_path = tmp_path / "code_graph.sqlite3"
    store = CodeGraphStore(db_path)
    concepts = discover_concepts(snapshot)
    stats = store.write_snapshot(snapshot, concepts)

    assert stats["files"] == 6
    assert stats["symbols"] >= 9
    assert stats["call_edges_resolved"] >= 4
    assert stats["concepts"] == 3

    callers = store.get_callers("pkg/auth.py::verify_token")
    caller_ids = {c["caller_symbol_id"] for c in callers}
    assert "pkg/service.py::handle_request" in caller_ids
    assert "pkg/auth.py::AuthService.authorize" in caller_ids

    deps = store.get_file_dependencies("pkg/service.py")
    assert any(d["target_file"] == "pkg/auth.py" for d in deps["imports"])
