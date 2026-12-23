from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from docx import Document

from engineer_wiki_web.authorization import AuthorizationDenied
from engineer_wiki_web.deepquery_snapshot import PARSER_VERSION, build_raw_catalog, cleanup_raw_snapshot
from engineer_wiki_web.models import KnowledgeBase
from engineer_wiki_web.production_artifacts import (
    _canonical,
    _sha256,
    _source_catalog_digest,
    write_report,
)
from engineer_wiki_web.production_verification import verify_source_evidence
from engineer_wiki_web.snapshot_service import SnapshotService


class _Authorized:
    @staticmethod
    def resolve_active_principal(_owner_id):
        return object()

    @staticmethod
    def require_raw_read(_principal, _knowledge_base_id, _source_id):
        return None


class _Denied:
    @staticmethod
    def resolve_active_principal(_owner_id):
        return object()

    @staticmethod
    def require_raw_read(_principal, _knowledge_base_id, _source_id):
        raise AuthorizationDenied("raw.read")


def _kb(adapter: str, location: str, *, ref: str | None = None) -> KnowledgeBase:
    source = {"id": "source-a", "adapter": adapter, "location": location}
    if ref is not None:
        source["ref"] = ref
    return KnowledgeBase.model_validate({
        "knowledge_base_id": "demo",
        "display_name": "Demo Wiki",
        "path": "knowledge/wiki",
        "raw_sources": [source],
    })


def _catalog_record(
    knowledge_base: KnowledgeBase,
    workspace: Path,
    destination: Path,
    *,
    revision: str | None = None,
) -> tuple[str, str]:
    overrides = {"source-a": revision} if revision is not None else None
    catalog = build_raw_catalog(
        knowledge_base,
        workspace,
        destination,
        revision_overrides=overrides,
    )
    try:
        source = catalog.sources["source-a"]
        return source.revision, _source_catalog_digest(source)
    finally:
        cleanup_raw_snapshot(catalog.root)


def _dependency(
    knowledge_base: KnowledgeBase,
    revision: str,
    catalog_digest: str | None,
    locator: str,
    *,
    file_sha256: str | None = None,
    parser_version: str | None = None,
    catalog_failure_code: str | None = None,
) -> dict:
    record = {
        "source_id": "source-a",
        "adapter": knowledge_base.raw_sources[0].adapter,
        "revision": revision,
        "catalog_manifest_sha256": catalog_digest,
    }
    reference = {
        "source_id": "source-a",
        "revision_id": revision,
        "locator": locator,
    }
    if file_sha256 is not None:
        reference["file_sha256"] = file_sha256
    if parser_version is not None:
        reference["parser_version"] = parser_version
    if catalog_failure_code is not None:
        record["catalog_failure_code"] = catalog_failure_code
    records = [record]
    return {
        "snapshot_id": "sha256:" + "a" * 64,
        "path_dependencies": [{
            "path": "overview.md",
            "classification": "raw_derived",
            "raw_source_ids": ["source-a"],
            "evidence_refs": [reference],
            "revision_refs": [{"source_id": "source-a", "revision_id": revision}],
            "evidence_metadata_conflicts": [],
        }],
        "candidate_evidence_revision_set": records,
        "candidate_evidence_revision_set_id": _sha256(_canonical(records)),
        "source_config_digests": {
            "source-a": SnapshotService._raw_source_config_digest(knowledge_base.raw_sources[0]),
        },
        "unknown_paths": [],
    }


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def test_verifies_filesystem_line_range_against_exact_inventory_revision(tmp_path):
    workspace = tmp_path / "workspace"
    source = workspace / "raw" / "source-a"
    (source / "src").mkdir(parents=True)
    (source / "src" / "boot.cpp").write_text(
        """int boot() {
  return 0;
}
""",
        encoding="utf-8",
    )
    knowledge_base = _kb("filesystem", "raw/source-a")
    revision, catalog_digest = _catalog_record(
        knowledge_base, workspace, tmp_path / "expected-catalog",
    )
    dependency = _dependency(
        knowledge_base,
        revision,
        catalog_digest,
        "filesystem.line_range(src/boot.cpp#L1-L2)",
    )

    report = verify_source_evidence(
        knowledge_base, workspace, dependency, "principal-a", _Authorized(),
    )

    assert report["status"] == "PASS"
    assert report["coverage"] == {
        "total": 1, "verified": 1, "unverified": 0, "contradicted": 0,
    }
    assert report["findings"][0]["status"] == "verified"
    assert report["findings"][0]["failure_code"] is None


def test_filesystem_historical_revision_is_unavailable_not_replaced_by_current(tmp_path):
    workspace = tmp_path / "workspace"
    source = workspace / "raw" / "source-a"
    source.mkdir(parents=True)
    (source / "README.md").write_text("current revision\n", encoding="utf-8")
    knowledge_base = _kb("filesystem", "raw/source-a")
    dependency = _dependency(
        knowledge_base,
        "sha256:" + "0" * 64,
        "sha256:" + "1" * 64,
        "filesystem.line_range(README.md#L1-L1)",
    )

    report = verify_source_evidence(
        knowledge_base, workspace, dependency, "principal-a", _Authorized(),
    )

    assert report["status"] == "BLOCKED"
    assert report["findings"][0]["status"] == "unverified"
    assert report["findings"][0]["failure_code"] == "REVISION_UNAVAILABLE"


def test_reopens_historical_git_commit_by_exact_sha(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    repo = workspace / "code"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Verification Test")
    _git(repo, "config", "user.email", "verification@example.invalid")
    _git(repo, "branch", "-M", "main")
    (repo / "src").mkdir()
    source_file = repo / "src" / "boot.cpp"
    source_file.write_text("int boot_v1() { return 0; }\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "source v1")
    historical_commit = _git(repo, "rev-parse", "HEAD")

    source_file.write_text("int boot_v2() { return 1; }\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "source v2")

    knowledge_base = _kb("git", "code", ref="main")
    revision, catalog_digest = _catalog_record(
        knowledge_base,
        workspace,
        tmp_path / "historical-catalog",
        revision=historical_commit,
    )
    assert revision == historical_commit
    dependency = _dependency(
        knowledge_base,
        historical_commit,
        catalog_digest,
        "git.line_range(src/boot.cpp#L1-L1)",
    )

    report = verify_source_evidence(
        knowledge_base, workspace, dependency, "principal-a", _Authorized(),
    )

    assert report["status"] == "PASS"
    assert report["findings"][0]["status"] == "verified"
    assert report["findings"][0]["revision"] == historical_commit


def test_verifies_docx_block_and_original_file_digest(tmp_path):
    workspace = tmp_path / "workspace"
    source = workspace / "raw" / "source-a" / "specs"
    source.mkdir(parents=True)
    document_path = source / "power.docx"
    document = Document()
    document.add_paragraph("Power management requirements")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Timeout"
    table.cell(0, 1).text = "500 ms"
    document.save(document_path)
    original_sha256 = hashlib.sha256(document_path.read_bytes()).hexdigest()

    knowledge_base = _kb("filesystem", "raw/source-a")
    revision, catalog_digest = _catalog_record(
        knowledge_base, workspace, tmp_path / "docx-catalog",
    )
    dependency = _dependency(
        knowledge_base,
        revision,
        catalog_digest,
        "document.block(specs/power.docx#table:1/row:1/cell:2)",
        file_sha256=original_sha256,
        parser_version=PARSER_VERSION,
    )

    report = verify_source_evidence(
        knowledge_base, workspace, dependency, "principal-a", _Authorized(),
    )

    assert report["status"] == "PASS"
    assert report["findings"][0]["status"] == "verified"
    assert report["findings"][0]["file_sha256"] == original_sha256


def test_rechecks_raw_grant_before_verification(tmp_path):
    workspace = tmp_path / "workspace"
    source = workspace / "raw" / "source-a"
    source.mkdir(parents=True)
    (source / "README.md").write_text("line one\n", encoding="utf-8")
    knowledge_base = _kb("filesystem", "raw/source-a")
    revision, catalog_digest = _catalog_record(
        knowledge_base, workspace, tmp_path / "denied-catalog",
    )
    dependency = _dependency(
        knowledge_base,
        revision,
        catalog_digest,
        "filesystem.line_range(README.md#L1-L1)",
    )

    report = verify_source_evidence(
        knowledge_base, workspace, dependency, "principal-a", _Denied(),
    )

    assert report["status"] == "BLOCKED"
    assert report["findings"][0]["failure_code"] == "RAW_ACCESS_DENIED"


def test_out_of_range_locator_is_contradicted(tmp_path):
    workspace = tmp_path / "workspace"
    source = workspace / "raw" / "source-a"
    source.mkdir(parents=True)
    (source / "README.md").write_text("only one line\n", encoding="utf-8")
    knowledge_base = _kb("filesystem", "raw/source-a")
    revision, catalog_digest = _catalog_record(
        knowledge_base, workspace, tmp_path / "bad-locator-catalog",
    )
    dependency = _dependency(
        knowledge_base,
        revision,
        catalog_digest,
        "filesystem.line_range(README.md#L1-L2)",
    )

    report = verify_source_evidence(
        knowledge_base, workspace, dependency, "principal-a", _Authorized(),
    )

    assert report["status"] == "FAIL"
    assert report["findings"][0]["failure_code"] == "CONTRADICTED"
    assert report["findings"][0]["status"] == "contradicted"


def test_validation_reports_are_immutable_and_carry_the_database_report_id(tmp_path):
    class _ReportService:
        def __init__(self, workspace_root):
            self.workspace_root = workspace_root

        @staticmethod
        def _write_json(path, payload):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    service = _ReportService(tmp_path)
    base_path = tmp_path / "candidates" / "candidate-a" / "reports" / "source-verification.json"
    first_path = write_report(service, base_path, {"report_type": "source_verification", "status": "PASS"})
    first = json.loads((tmp_path / first_path).read_text(encoding="utf-8"))
    second_path = write_report(service, base_path, {"report_type": "source_verification", "status": "BLOCKED"})
    second = json.loads((tmp_path / second_path).read_text(encoding="utf-8"))

    assert first_path != second_path
    assert first["report_id"].startswith("report_")
    assert second["report_id"].startswith("report_")
    assert first["report_id"] != second["report_id"]
    assert first["report_version"] == 1
    assert first["created_at"]


def test_transient_catalog_failure_remains_retryable(tmp_path):
    workspace = tmp_path / "workspace"
    source = workspace / "raw" / "source-a"
    source.mkdir(parents=True)
    (source / "README.md").write_text("line one\n", encoding="utf-8")
    knowledge_base = _kb("filesystem", "raw/source-a")
    revision, _ = _catalog_record(
        knowledge_base, workspace, tmp_path / "retryable-catalog",
    )
    dependency = _dependency(
        knowledge_base,
        revision,
        None,
        "filesystem.line_range(README.md#L1-L1)",
        catalog_failure_code="RETRYABLE_ERROR",
    )

    report = verify_source_evidence(
        knowledge_base, workspace, dependency, "principal-a", _Authorized(),
    )

    assert report["status"] == "BLOCKED"
    assert report["findings"][0]["failure_code"] == "RETRYABLE_ERROR"
    assert report["findings"][0]["status"] == "unverified"


def test_verifies_single_line_locator_shorthand_and_rejects_out_of_range_or_malformed(tmp_path):
    import pytest
    from engineer_wiki_web.production_verification import _parse_locator

    parsed_fs = _parse_locator("filesystem.line_range(src/boot.cpp#L1)")
    assert parsed_fs == {
        "kind": "line_range",
        "adapter": "filesystem",
        "path": "src/boot.cpp",
        "line_start": 1,
        "line_end": 1,
    }
    parsed_git = _parse_locator("git.line_range(src/boot.cpp#L7)")
    assert parsed_git["line_start"] == 7 and parsed_git["line_end"] == 7

    for bad in (
        "filesystem.line_range(src/boot.cpp#L0)",
        "filesystem.line_range(src/boot.cpp#L1-)",
        "filesystem.line_range(src/boot.cpp#L1-2)",
        "filesystem.line_range(src/boot.cpp#L5-L3)",
    ):
        with pytest.raises(ValueError):
            _parse_locator(bad)

    workspace = tmp_path / "workspace"
    source = workspace / "raw" / "source-a"
    (source / "src").mkdir(parents=True)
    (source / "src" / "boot.cpp").write_text("constexpr int kTimeout = 500;\n", encoding="utf-8")
    knowledge_base = _kb("filesystem", "raw/source-a")
    revision, catalog_digest = _catalog_record(
        knowledge_base, workspace, tmp_path / "single-line-catalog",
    )

    ok_dep = _dependency(
        knowledge_base, revision, catalog_digest, "filesystem.line_range(src/boot.cpp#L1)",
    )
    ok_report = verify_source_evidence(
        knowledge_base, workspace, ok_dep, "principal-a", _Authorized(),
    )
    assert ok_report["status"] == "PASS"
    assert ok_report["findings"][0]["status"] == "verified"

    oob_dep = _dependency(
        knowledge_base, revision, catalog_digest, "filesystem.line_range(src/boot.cpp#L2)",
    )
    oob_report = verify_source_evidence(
        knowledge_base, workspace, oob_dep, "principal-a", _Authorized(),
    )
    assert oob_report["status"] == "FAIL"
    assert oob_report["findings"][0]["status"] == "contradicted"
    assert oob_report["findings"][0]["failure_code"] == "CONTRADICTED"

