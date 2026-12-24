from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import yaml

from engineer_wiki_web.wiki_diagnostics import (
    classify_page_freshness,
    evaluate_line_drift,
    extract_statement_symbols,
    find_orphan_wiki_pages,
)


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
    _git(repo, "config", "user.name", "Diagnostics Test")
    _git(repo, "config", "user.email", "diag@example.invalid")
    _git(repo, "branch", "-M", "main")


def test_extract_statement_symbols_filters_paths_and_short_tokens():
    stmt = (
        "The `waitForReady()` helper uses `kStartupTimeoutMs` and `boot_sequence` "
        "in `src/startup.cpp`, ignoring `ab` and `source_a`."
    )
    syms = extract_statement_symbols(stmt, excluded_tokens={"source_a"})
    assert syms == ["waitForReady", "kStartupTimeoutMs", "boot_sequence"]


def test_evaluate_line_drift_detects_aligned_shifted_drifted_missing_and_oob():
    lines = ["line " + str(i) for i in range(1, 25)]
    lines[1] = "def compute_timeout():"  # line 2

    aligned = evaluate_line_drift(
        lines, line_start=1, line_end=3, statement_excerpt="Calls `compute_timeout()`.",
    )
    assert aligned["status"] == "aligned"
    assert aligned["line_delta"] == 0

    # Move symbol slightly (+3 lines -> line 5, inside ±5 window)
    shifted_lines = ["pad"] * 3 + lines
    shifted = evaluate_line_drift(
        shifted_lines, line_start=1, line_end=2, statement_excerpt="Calls `compute_timeout()`.",
    )
    assert shifted["status"] == "shifted"
    assert shifted["suggested_line"] == 5
    assert shifted["line_delta"] == 4

    # Move symbol far away (+15 lines -> line 17, outside ±5 window)
    drifted_lines = ["pad"] * 15 + lines
    drifted = evaluate_line_drift(
        drifted_lines, line_start=1, line_end=2, statement_excerpt="Calls `compute_timeout()`.",
    )
    assert drifted["status"] == "drifted"
    assert drifted["suggested_line"] == 17
    assert drifted["line_delta"] == 16

    # Remove symbol altogether
    missing_lines = ["def renamed_fn():", "    return 500"]
    missing = evaluate_line_drift(
        missing_lines, line_start=1, line_end=2, statement_excerpt="Calls `compute_timeout()`.",
    )
    assert missing["status"] == "symbol_missing"
    assert missing["missing_symbols"] == ["compute_timeout"]

    # Out of bounds when file shrinks
    oob = evaluate_line_drift(
        ["only one line"], line_start=1, line_end=5, statement_excerpt="Calls `compute_timeout()`.",
    )
    assert oob["status"] == "out_of_bounds"
    assert oob["current_total_lines"] == 1


def test_find_orphan_wiki_pages_ignores_fences_and_resolves_nested_links(tmp_path: Path):
    (tmp_path / "guides").mkdir()
    (tmp_path / "orphan").mkdir()
    (tmp_path / "index.md").write_text(
        "# Home\n\nSee [Guide](guides/start.md) and [Ref][r1].\n\n"
        "```md\n[Fake](orphan/unlinked.md)\n```\n\n"
        "[r1]: guides/details.md#section\n",
        encoding="utf-8",
    )
    (tmp_path / "guides" / "start.md").write_text("# Start\n", encoding="utf-8")
    (tmp_path / "guides" / "details.md").write_text("# Details\n", encoding="utf-8")
    (tmp_path / "orphan" / "unlinked.md").write_text("# Unlinked\n", encoding="utf-8")

    orphans = find_orphan_wiki_pages(
        tmp_path,
        {
            "index.md": "Home",
            "guides/start.md": "Start",
            "guides/details.md": "Details",
            "orphan/unlinked.md": "Unlinked",
        },
    )
    assert len(orphans) == 1
    assert orphans[0]["path"] == "orphan/unlinked.md"
    assert orphans[0]["title"] == "Unlinked"


def test_classify_page_freshness_covers_all_states():
    assert classify_page_freshness({"references": []}) == "untracked"
    assert classify_page_freshness({
        "references": [{"status": "unaffected", "previous_revision": "aaa", "current_revision": "aaa"}],
    }) == "fresh"
    assert classify_page_freshness({
        "references": [{"status": "unaffected", "previous_revision": "aaa", "current_revision": "bbb"}],
    }) == "needs_revision_bump"
    assert classify_page_freshness({
        "references": [{"status": "affected", "impact_kind": "transitive_code_intel"}],
    }) == "stale_transitive"
    assert classify_page_freshness({
        "references": [{"status": "affected", "impact_kind": "direct"}],
    }) == "stale_direct"
    assert classify_page_freshness({
        "references": [{"status": "unknown", "impact_kind": "unknown"}],
    }) == "unknown"


def test_raw_impact_api_reports_line_drift_freshness_and_orphan_pages(tmp_path: Path, monkeypatch):
    import engineer_wiki_web.settings as settings_module

    monkeypatch.setattr(settings_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings_module, "DEFAULT_WORKSPACE_ROOT", Path("."))

    repo = tmp_path / "raw" / "source-a"
    _init_git_repo(repo)
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "boot.py").write_text(
        "def compute_timeout() -> int:\n    return 500\n",
        encoding="utf-8",
    )
    (repo / "src" / "stable.py").write_text(
        "def stable_helper() -> bool:\n    return True\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "v1")
    rev_v1 = _git(repo, "rev-parse", "HEAD")

    wiki = tmp_path / "knowledge" / "wiki"
    (wiki / "orphan").mkdir(parents=True)
    (wiki / "index.md").write_text(
        "# Boot Guide\n\n"
        "The startup calls `compute_timeout()` to configure readiness.[^boot]\n\n"
        "See also [Stable](stable.md).\n\n"
        f"[^boot]: source=source-a; revision={rev_v1}; locator=git.line_range(src/boot.py#L1-L2)\n",
        encoding="utf-8",
    )
    (wiki / "stable.md").write_text(
        "# Stable Helper\n\nUses `stable_helper()` without modification.[^stable]\n\n"
        f"[^stable]: source=source-a; revision={rev_v1}; locator=git.line_range(src/stable.py#L1-L2)\n",
        encoding="utf-8",
    )
    (wiki / "orphan" / "stray.md").write_text(
        "# Stray Page\n\nNot linked from index.md.\n",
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

    username = "diag." + hashlib.sha256(str(tmp_path).encode("utf-8")).hexdigest()[:10]
    client = authenticated_client(tmp_path, username=username, role="producer", raw_access=True)

    # Commit v2 pushes compute_timeout() down by 16 lines while leaving stable.py untouched.
    padding = "".join(f"# header line {i}\n" for i in range(1, 17))
    (repo / "src" / "boot.py").write_text(
        padding + "def compute_timeout() -> int:\n    return 500\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "v2 prepend header comments")

    resp = client.get("/api/v1/knowledge-bases/demo/raw-impact")
    assert resp.status_code == 200, resp.text
    data = resp.json()

    assert data["status"] == "changes_detected"
    assert data["summary"]["line_drift_warning_count"] == 1
    assert data["summary"]["orphan_page_count"] == 1
    assert data["summary"]["needs_revision_bump_page_count"] == 1

    # Impacted page carries exact line_drift suggestion
    ref = data["pages"][0]["references"][0]
    assert ref["line_drift"]["status"] == "drifted"
    assert ref["line_drift"]["suggested_line"] == 17
    assert ref["line_drift"]["line_delta"] == 16

    diag = data["diagnostics"]
    assert diag["freshness_counts"]["stale_direct"] == 1
    assert diag["freshness_counts"]["needs_revision_bump"] == 1
    assert diag["freshness_counts"]["untracked"] == 1
    assert len(diag["line_drift_warnings"]) == 1
    assert diag["line_drift_warnings"][0]["page_path"] == "index.md"
    assert diag["line_drift_warnings"][0]["suggested_line"] == 17
    assert len(diag["orphan_pages"]) == 1
    assert diag["orphan_pages"][0]["path"] == "orphan/stray.md"
