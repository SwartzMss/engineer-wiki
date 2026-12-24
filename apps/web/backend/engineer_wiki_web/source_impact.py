"""Conservative impact analysis for changes to published Raw Source revisions."""
from __future__ import annotations

from datetime import datetime, timezone
import re
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

from .code_intel_service import (
    CodeIntelError,
    analyze_source_code_intel_impact,
    code_intel_available,
)
from .deepquery_snapshot import (
    RawSnapshotError,
    _read_catalogued_source_bytes,
    build_raw_catalog,
    cleanup_raw_snapshot,
)
from .models import KnowledgeBase
from .production_verification import _parse_locator
from .publication_service import PublicationService
from .run_store import RunStore
from .snapshot_service import SnapshotError, SnapshotService
from .wiki_diagnostics import (
    classify_page_freshness,
    evaluate_line_drift,
    find_orphan_wiki_pages,
)


_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_GIT_REVISION = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_MAX_MARKDOWN_BYTES = 1024 * 1024
_MAX_LINE_DRIFT_FILE_BYTES = 2 * 1024 * 1024
_MAX_HISTORICAL_REVISION_CATALOGS_PER_SOURCE = 20
_DRIFT_WARNING_STATUSES = frozenset({"out_of_bounds", "drifted", "symbol_missing", "shifted"})


class SourceImpactError(RuntimeError):
    def __init__(self, message: str, code: str = "SOURCE_IMPACT_UNAVAILABLE", status_code: int = 409):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _safe_wiki_path(value: object) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value:
        raise SourceImpactError("Published Dependency Manifest 包含无效的 Wiki 页面路径。", "DEPENDENCY_MANIFEST_INVALID", 503)
    path = PurePosixPath(value)
    if path.is_absolute() or path.as_posix() != value or any(part in {"", ".", ".."} for part in path.parts):
        raise SourceImpactError("Published Dependency Manifest 包含不安全的 Wiki 页面路径。", "DEPENDENCY_MANIFEST_INVALID", 503)
    return path


def _parse_fields(body: str) -> dict[str, str] | None:
    fields: dict[str, str] = {}
    for part in body.split(";"):
        if not part.strip():
            continue
        match = re.fullmatch(r"\s*([a-z_][a-z_0-9]*)\s*=\s*(.*?)\s*", part)
        if not match:
            return None
        key, value = match.groups()
        if key in fields:
            return None
        fields[key] = value
    return fields


def _page_evidence_metadata(markdown_path: Path) -> dict[tuple[str, str, str], dict[str, str]]:
    """Read only Evidence footnote metadata; never read Raw Source content."""
    try:
        if markdown_path.stat().st_size > _MAX_MARKDOWN_BYTES:
            return {}
        lines = markdown_path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return {}

    definitions: dict[str, str] = {}
    current_id: str | None = None
    for line in lines:
        definition = re.match(r"^\s{0,3}\[\^([^\]]+)\]:\s*(.*)$", line)
        if definition:
            current_id, body = definition.groups()
            definitions[current_id] = body
        elif current_id and (line.startswith("    ") or line.startswith("\t")):
            definitions[current_id] += " " + line.strip()
        else:
            current_id = None

    result: dict[tuple[str, str, str], dict[str, str]] = {}
    for body in definitions.values():
        fields = _parse_fields(body)
        if fields is None:
            continue
        source_id = fields.get("source")
        revision = fields.get("revision")
        locator = fields.get("locator")
        if source_id and revision and locator:
            result[(source_id, revision, locator)] = fields
    return result


def _statement_paragraph(markdown_path: Path, footnote_id: str | None) -> str | None:
    if not isinstance(footnote_id, str) or not footnote_id:
        return None
    try:
        if markdown_path.stat().st_size > _MAX_MARKDOWN_BYTES:
            return None
        lines = markdown_path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return None

    definition_lines: set[int] = set()
    current_id: str | None = None
    for index, line in enumerate(lines):
        definition = re.match(r"^\s{0,3}\[\^([^\]]+)\]:\s*(.*)$", line)
        if definition:
            current_id = definition.group(1)
            definition_lines.add(index)
        elif current_id and (line.startswith("    ") or line.startswith("\t")):
            definition_lines.add(index)
        else:
            current_id = None

    marker = re.compile(r"\[\^" + re.escape(footnote_id) + r"\]")
    excerpts: list[str] = []
    for index, line in enumerate(lines):
        if index in definition_lines or not marker.search(line):
            continue
        start = end = index
        while start > 0:
            previous = lines[start - 1]
            if (
                not previous.strip()
                or start - 1 in definition_lines
                or re.match(r"^\s{0,3}#{1,6}\s", previous)
            ):
                break
            start -= 1
        while end + 1 < len(lines):
            following = lines[end + 1]
            if (
                not following.strip()
                or end + 1 in definition_lines
                or re.match(r"^\s{0,3}#{1,6}\s", following)
            ):
                break
            end += 1
        paragraph = " ".join(item.strip() for item in lines[start:end + 1] if item.strip())
        if paragraph:
            excerpts.append(paragraph[:600])
        if len(excerpts) >= 3:
            break
    return " … ".join(excerpts) if excerpts else None


def _title(markdown_path: Path, relative: str) -> str:
    try:
        if markdown_path.stat().st_size > _MAX_MARKDOWN_BYTES:
            return PurePosixPath(relative).stem
        markdown = markdown_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return PurePosixPath(relative).stem
    heading = re.search(r"(?m)^#[ \t]+(.+)$", markdown)
    return heading.group(1).strip() if heading else PurePosixPath(relative).stem


def _file_digest(entry: Any, adapter: str) -> str | None:
    value = getattr(entry, "blob_sha", None) if adapter == "git" else getattr(entry, "sha256", None)
    return value if isinstance(value, str) and value else None


def _read_catalogued_lines(
    source_catalog: Any,
    raw_path: str,
    cache: dict[tuple[int, str], list[str] | None],
) -> list[str] | None:
    """Safely read UTF-8 source lines from a pinned RawSourceCatalog with per-run memoization."""
    key = (id(source_catalog), raw_path)
    if key in cache:
        return cache[key]
    entry = source_catalog.files.get(raw_path)
    if entry is None or entry.size > _MAX_LINE_DRIFT_FILE_BYTES:
        cache[key] = None
        return None
    try:
        raw_bytes, _ = _read_catalogued_source_bytes(source_catalog, raw_path, entry, None)
        if b"\x00" in raw_bytes[:4096]:
            cache[key] = None
            return None
        lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
    except (RawSnapshotError, OSError, ValueError):
        lines = None
    cache[key] = lines
    return lines


def _revision_records(dependency: dict) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for item in dependency.get("revision_set", []):
        if not isinstance(item, dict):
            continue
        source_id = item.get("source_id")
        revision_id = item.get("revision_id")
        if isinstance(source_id, str) and source_id and isinstance(revision_id, str) and revision_id:
            result.setdefault(source_id, set()).add(revision_id)
    for page in dependency.get("path_dependencies", []):
        if not isinstance(page, dict):
            continue
        for item in page.get("revision_refs", []):
            if not isinstance(item, dict):
                continue
            source_id = item.get("source_id")
            revision_id = item.get("revision_id")
            if isinstance(source_id, str) and source_id and isinstance(revision_id, str) and revision_id:
                result.setdefault(source_id, set()).add(revision_id)
    return result


def analyze_raw_revision_impact(
    knowledge_base: KnowledgeBase,
    workspace_root: Path,
    run_store: RunStore,
    head: dict,
) -> dict:
    """Compare published Evidence revisions with current authorized Raw Source revisions.

    Git sources are compared using exact historical Commit trees. Filesystem sources
    have no historical archive, so only Evidence with a recorded file_sha256 can be
    compared precisely; otherwise the impact is explicitly unknown.
    """
    dependency = head.get("dependency_manifest")
    if not isinstance(dependency, dict):
        raise SourceImpactError("Published Head 缺少 Dependency Manifest。", "HEAD_CORRUPT", 503)
    raw_source_ids = dependency.get("raw_source_ids")
    path_dependencies = dependency.get("path_dependencies")
    if (
        not isinstance(raw_source_ids, list)
        or any(not isinstance(item, str) or not item for item in raw_source_ids)
        or raw_source_ids != sorted(set(raw_source_ids))
        or not isinstance(path_dependencies, list)
    ):
        raise SourceImpactError("Published Dependency Manifest 结构无效。", "DEPENDENCY_MANIFEST_INVALID", 503)

    if not raw_source_ids:
        snapshot_service = SnapshotService(run_store, workspace_root)
        wiki_relative = snapshot_service.wiki_relative_path(
            knowledge_base.knowledge_base_id, head["current_snapshot_id"]
        )
        wiki_root = workspace_root / Path(wiki_relative)
        no_raw_titles: dict[str, str] = {}
        for item in path_dependencies:
            if not isinstance(item, dict):
                continue
            rel_val = item.get("path")
            if isinstance(rel_val, str) and rel_val.lower().endswith(".md"):
                rel = _safe_wiki_path(rel_val).as_posix()
                page_file = wiki_root.joinpath(*PurePosixPath(rel).parts)
                no_raw_titles[rel] = _title(page_file, rel)
        orphan_pages = find_orphan_wiki_pages(wiki_root, no_raw_titles)
        return {
            "knowledge_base_id": knowledge_base.knowledge_base_id,
            "snapshot_id": head["current_snapshot_id"],
            "release_sequence": head["release_sequence"],
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "status": "no_raw_dependencies",
            "summary": {
                "source_count": 0, "changed_source_count": 0, "unknown_source_count": 0,
                "affected_page_count": 0, "transitive_affected_page_count": 0,
                "unknown_page_count": 0, "unaffected_reference_count": 0,
                "line_drift_warning_count": 0,
                "orphan_page_count": len(orphan_pages),
                "needs_revision_bump_page_count": 0,
                "code_intel_enabled": code_intel_available(),
            },
            "sources": [],
            "pages": [],
            "diagnostics": {
                "freshness_counts": {
                    "fresh": 0,
                    "needs_revision_bump": 0,
                    "stale_direct": 0,
                    "stale_transitive": 0,
                    "unknown": 0,
                    "untracked": len(no_raw_titles),
                },
                "line_drift_warnings": [],
                "orphan_pages": orphan_pages,
            },
            "limitations": ["当前正式 Wiki 没有声明 Raw Source 依赖。"],
        }

    configured = {source.id: source for source in knowledge_base.raw_sources}
    if not set(raw_source_ids).issubset(configured):
        raise SourceImpactError("当前 Raw Source 配置与正式 Wiki 的依赖清单不一致。", "RAW_SOURCE_CONFIG_CHANGED", 409)

    sources_by_page: dict[str, dict] = {}
    references_by_source: dict[str, list[dict]] = {source_id: [] for source_id in raw_source_ids}
    snapshot_service = SnapshotService(run_store, workspace_root)
    wiki_relative = snapshot_service.wiki_relative_path(
        knowledge_base.knowledge_base_id, head["current_snapshot_id"]
    )
    wiki_root = workspace_root / Path(wiki_relative)
    publication = PublicationService(run_store, workspace_root, knowledge_base)
    statement_context = publication._build_evidence_statement_context({
        "artifact_bundle": {"wiki_root": wiki_root},
        "dependency": dependency,
    })

    for item in path_dependencies:
        if not isinstance(item, dict):
            raise SourceImpactError("Published Dependency Manifest 路径记录无效。", "DEPENDENCY_MANIFEST_INVALID", 503)
        relative = _safe_wiki_path(item.get("path")).as_posix()
        if not relative.lower().endswith(".md"):
            continue
        page_file = wiki_root.joinpath(*PurePosixPath(relative).parts)
        try:
            snapshot_service._assert_safe_artifact_path(page_file, expect_directory=False)
        except SnapshotError:
            raise
        page_title = _title(page_file, relative)
        page_entry = sources_by_page.setdefault(relative, {
            "path": relative,
            "title": page_title,
            "classification": item.get("classification", "unknown"),
            "references": [],
        })
        evidence_refs = item.get("evidence_refs", [])
        if not isinstance(evidence_refs, list):
            evidence_refs = []
        metadata = _page_evidence_metadata(page_file)
        seen_source_ids: set[str] = set()
        for reference in evidence_refs:
            if not isinstance(reference, dict):
                continue
            source_id = reference.get("source_id")
            revision_id = reference.get("revision_id")
            locator = reference.get("locator")
            if not all(isinstance(value, str) and value for value in (source_id, revision_id, locator)):
                continue
            if source_id not in references_by_source:
                continue
            seen_source_ids.add(source_id)
            try:
                locator_info = _parse_locator(locator)
                raw_path = locator_info["path"]
            except (TypeError, ValueError, KeyError):
                locator_info = None
                raw_path = None
            fields = metadata.get((source_id, revision_id, locator), {})
            key = (relative, source_id, revision_id, locator)
            context = statement_context.get(key, {})
            record = {
                "page_path": relative,
                "source_id": source_id,
                "previous_revision": revision_id,
                "current_revision": None,
                "locator": locator,
                "raw_path": raw_path,
                "_locator_info": locator_info,
                "footnote_id": context.get("footnote_id"),
                "statement_excerpt": (
                    _statement_paragraph(page_file, context.get("footnote_id"))
                    or context.get("statement_excerpt")
                ),
                "file_sha256": fields.get("file_sha256"),
                "status": "unknown",
                "impact_kind": "unknown",
                "propagation_paths": [],
                "line_drift": None,
                "reason": "尚未完成来源版本比较。",
            }
            references_by_source[source_id].append(record)
            page_entry["references"].append(record)

        declared_sources = item.get("raw_source_ids", [])
        if not isinstance(declared_sources, list):
            declared_sources = []
        for source_id in declared_sources:
            if source_id in references_by_source and source_id not in seen_source_ids:
                record = {
                    "page_path": relative,
                    "source_id": source_id,
                    "previous_revision": None,
                    "current_revision": None,
                    "locator": None,
                    "raw_path": None,
                    "footnote_id": None,
                    "statement_excerpt": None,
                    "status": "unknown",
                    "impact_kind": "unknown",
                    "propagation_paths": [],
                    "line_drift": None,
                    "reason": "页面声明依赖该 Raw Source，但没有可定位的 Evidence Revision / Locator。",
                }
                references_by_source[source_id].append(record)
                page_entry["references"].append(record)

    revision_records = _revision_records(dependency)
    source_results: list[dict] = []
    line_cache: dict[tuple[int, str], list[str] | None] = {}
    temporary = tempfile.TemporaryDirectory(prefix="engineer-wiki-source-impact-")
    temporary_root = Path(temporary.name)
    catalog_roots: list[Path] = []

    try:
        for index, source_id in enumerate(sorted(raw_source_ids)):
            source = configured[source_id]
            source_references = references_by_source.get(source_id, [])
            previous_revisions = sorted({
                item["previous_revision"]
                for item in source_references
                if isinstance(item.get("previous_revision"), str)
            } | revision_records.get(source_id, set()))
            source_summary = {
                "source_id": source_id,
                "adapter": source.adapter,
                "previous_revisions": previous_revisions,
                "current_revision": None,
                "status": "unknown",
                "changed_file_count": None,
                "affected_reference_count": 0,
                "transitive_affected_reference_count": 0,
                "unknown_reference_count": 0,
                "code_intel": {
                    "status": "skipped",
                    "directly_affected_symbol_count": 0,
                    "propagated_caller_count": 0,
                    "propagated_file_count": 0,
                    "affected_concepts": [],
                    "unindexed_or_unknown_files": [],
                },
                "message": None,
            }
            try:
                source_kb = knowledge_base.model_copy(update={"raw_sources": [source]})
                current_root = temporary_root / f"current-{index}"
                current_catalog = build_raw_catalog(source_kb, workspace_root, current_root)
                catalog_roots.append(current_catalog.root)
                current_source = current_catalog.sources[source_id]
                source_summary["current_revision"] = current_source.revision
            except Exception as error:
                source_summary["message"] = f"无法读取当前 Raw Revision（{type(error).__name__}）。"
                for record in source_references:
                    record["status"] = "unknown"
                    record["reason"] = source_summary["message"]
                source_summary["unknown_reference_count"] = len(source_references)
                source_results.append(source_summary)
                continue

            if not previous_revisions or not source_references:
                source_summary["message"] = (
                    "Dependency Manifest 未记录该 Source 的历史 Evidence Revision。"
                    if not previous_revisions
                    else "Source 依赖没有映射到具体 Wiki 页面和 Evidence。"
                )
                for record in source_references:
                    record["status"] = "unknown"
                    record["current_revision"] = current_source.revision
                    record["reason"] = source_summary["message"]
                source_summary["unknown_reference_count"] = len(source_references)
                source_results.append(source_summary)
                continue

            changed_paths: set[str] = set()
            revision_catalogs: dict[str, Any] = {}
            for revision_index, previous_revision in enumerate(previous_revisions):
                if previous_revision == current_source.revision:
                    revision_catalogs[previous_revision] = None
                    continue
                if source.adapter == "filesystem":
                    # Filesystem Adapter records an inventory digest, not historical bytes.
                    revision_catalogs[previous_revision] = None
                    continue
                if not _GIT_REVISION.fullmatch(previous_revision):
                    revision_catalogs[previous_revision] = False
                    continue
                if revision_index >= _MAX_HISTORICAL_REVISION_CATALOGS_PER_SOURCE:
                    revision_catalogs[previous_revision] = "limit"
                    continue
                try:
                    historical_root = temporary_root / f"historical-{index}-{revision_index}"
                    historical_catalog = build_raw_catalog(
                        source_kb,
                        workspace_root,
                        historical_root,
                        revision_overrides={source_id: previous_revision},
                    )
                    catalog_roots.append(historical_catalog.root)
                    historical_source = historical_catalog.sources[source_id]
                    revision_catalogs[previous_revision] = historical_source
                    old_files = historical_source.files
                    current_files = current_source.files
                    changed_paths.update(
                        path for path in (set(old_files) | set(current_files))
                        if _file_digest(old_files.get(path), "git") != _file_digest(current_files.get(path), "git")
                    )
                except Exception:
                    revision_catalogs[previous_revision] = False

            for record in source_references:
                previous_revision = record.get("previous_revision")
                record["current_revision"] = current_source.revision
                if not previous_revision or not record.get("raw_path"):
                    record["status"] = "unknown"
                    record["impact_kind"] = "unknown"
                    record["reason"] = "Evidence 缺少有效 Revision 或 Locator，无法建立来源映射。"
                    continue
                if previous_revision == current_source.revision:
                    current_file = current_source.files.get(record["raw_path"])
                    if current_file is None:
                        record["status"] = "unknown"
                        record["impact_kind"] = "unknown"
                        record["reason"] = "Evidence Locator 在其声明的当前 Revision 中无法定位。"
                    else:
                        record["status"] = "unaffected"
                        record["impact_kind"] = "none"
                        record["reason"] = "引用 Revision 与当前 Raw Source Revision 一致。"
                    continue
                if source.adapter == "git":
                    historical_source = revision_catalogs.get(previous_revision)
                    if historical_source == "limit":
                        record["status"] = "unknown"
                        record["impact_kind"] = "unknown"
                        record["reason"] = "单个 Raw Source 的历史 Revision 比较超过安全上限，影响未知。"
                        continue
                    if historical_source is False or historical_source is None:
                        record["status"] = "unknown"
                        record["impact_kind"] = "unknown"
                        record["reason"] = "无法重新打开 Evidence 对应的历史 Git Commit。"
                        continue
                    old_file = historical_source.files.get(record["raw_path"])
                    current_file = current_source.files.get(record["raw_path"])
                    if old_file is None:
                        record["status"] = "unknown"
                        record["impact_kind"] = "unknown"
                        record["reason"] = "Evidence Locator 在其声明的历史 Revision 中无法定位。"
                    elif current_file is None:
                        record["status"] = "affected"
                        record["impact_kind"] = "direct"
                        record["reason"] = "Evidence 引用的 Raw 文件已从当前 Revision 删除。"
                    elif _file_digest(old_file, "git") != _file_digest(current_file, "git"):
                        record["status"] = "affected"
                        record["impact_kind"] = "direct"
                        record["reason"] = "Evidence 引用的 Raw 文件在新 Revision 中发生变化。"
                    else:
                        record["status"] = "unaffected"
                        record["impact_kind"] = "none"
                        record["reason"] = "Raw Source Revision 已变化，但 Evidence 指向的文件内容保持不变。"
                else:
                    current_file = current_source.files.get(record["raw_path"])
                    if current_file is None:
                        record["status"] = "affected"
                        record["impact_kind"] = "direct"
                        record["reason"] = "Evidence 引用的 Raw 文件已从当前 Revision 删除。"
                        continue
                    expected_file_sha = record.get("file_sha256")
                    if not isinstance(expected_file_sha, str) or not _SHA256.fullmatch(expected_file_sha):
                        record["status"] = "unknown"
                        record["impact_kind"] = "unknown"
                        record["reason"] = "Filesystem 历史内容未归档，且 Evidence 未记录 file_sha256，无法确认文件是否变化。"
                        continue
                    elif current_file.sha256 != expected_file_sha:
                        record["status"] = "affected"
                        record["impact_kind"] = "direct"
                        record["reason"] = "Evidence 引用的 Raw 文件 SHA-256 已变化。"
                    else:
                        record["status"] = "unaffected"
                        record["impact_kind"] = "none"
                        record["reason"] = "Raw Source Revision 已变化，但 Evidence 引用文件的 SHA-256 保持不变。"

            # Line-drift & citation bounds diagnostics on pinned current source lines.
            for record in source_references:
                locator_info = record.get("_locator_info")
                raw_path = record.get("raw_path")
                if (
                    not isinstance(locator_info, dict)
                    or locator_info.get("kind") != "line_range"
                    or not isinstance(raw_path, str)
                    or not raw_path
                    or raw_path not in current_source.files
                ):
                    continue
                current_lines = _read_catalogued_lines(current_source, raw_path, line_cache)
                if current_lines is None:
                    continue
                old_lines: list[str] | None = None
                if source.adapter == "git":
                    hist = revision_catalogs.get(record.get("previous_revision"))
                    if hist not in (None, False, "limit") and raw_path in hist.files:
                        old_lines = _read_catalogued_lines(hist, raw_path, line_cache)
                record["line_drift"] = evaluate_line_drift(
                    current_lines,
                    line_start=int(locator_info["line_start"]),
                    line_end=int(locator_info["line_end"]),
                    statement_excerpt=record.get("statement_excerpt"),
                    old_lines=old_lines,
                    excluded_tokens={source_id, knowledge_base.knowledge_base_id},
                )

            # Optional Code Intelligence call-graph propagation for Git sources with changed files.
            if source.adapter == "git" and changed_paths:
                try:
                    ci_impact = analyze_source_code_intel_impact(
                        run_store.database_path.parent,
                        knowledge_base.knowledge_base_id,
                        current_source,
                        sorted(changed_paths),
                        max_propagation_depth=3,
                    )
                except CodeIntelError as error:
                    ci_impact = {
                        "status": "unavailable",
                        "reason": str(error),
                        "propagated_files": {},
                        "directly_affected_symbol_count": 0,
                        "propagated_caller_count": 0,
                        "affected_concepts": [],
                        "unindexed_or_unknown_files": sorted(changed_paths),
                    }
                propagated_files = ci_impact.get("propagated_files") or {}
                source_summary["code_intel"] = {
                    "status": ci_impact["status"],
                    "index_stats": ci_impact.get("index_stats"),
                    "directly_affected_symbol_count": ci_impact.get("directly_affected_symbol_count", 0),
                    "propagated_caller_count": ci_impact.get("propagated_caller_count", 0),
                    "propagated_file_count": len(propagated_files),
                    "affected_concepts": ci_impact.get("affected_concepts", []),
                    "unindexed_or_unknown_files": ci_impact.get("unindexed_or_unknown_files", []),
                }
                if ci_impact["status"] == "analyzed" and propagated_files:
                    for record in source_references:
                        if (
                            record["status"] == "unaffected"
                            and record.get("previous_revision") != current_source.revision
                            and record.get("raw_path") in propagated_files
                        ):
                            paths = propagated_files[record["raw_path"]][:10]
                            record["status"] = "affected"
                            record["impact_kind"] = "transitive_code_intel"
                            record["propagation_paths"] = paths
                            record["reason"] = (
                                "直接引用的 Raw 文件内容未变，但代码调用图传播显示其调用或导入了本次变更的符号/文件（间接影响）。"
                            )
            elif source.adapter == "filesystem":
                source_summary["code_intel"] = {
                    "status": "skipped_no_historical_diff",
                    "reason": "Filesystem 来源不保存历史文件树，无法计算跨文件调用链传播。",
                    "directly_affected_symbol_count": 0,
                    "propagated_caller_count": 0,
                    "propagated_file_count": 0,
                    "affected_concepts": [],
                    "unindexed_or_unknown_files": [],
                }
            else:
                source_summary["code_intel"] = {
                    "status": "skipped_no_changed_files",
                    "directly_affected_symbol_count": 0,
                    "propagated_caller_count": 0,
                    "propagated_file_count": 0,
                    "affected_concepts": [],
                    "unindexed_or_unknown_files": [],
                }

            affected_count = sum(item["status"] == "affected" for item in source_references)
            transitive_affected_count = sum(
                item["status"] == "affected" and item.get("impact_kind") == "transitive_code_intel"
                for item in source_references
            )
            unknown_count = sum(item["status"] == "unknown" for item in source_references)
            source_summary["affected_reference_count"] = affected_count
            source_summary["transitive_affected_reference_count"] = transitive_affected_count
            source_summary["unknown_reference_count"] = unknown_count
            source_summary["changed_file_count"] = (
                None if source.adapter == "git" and any(value is False or value == "limit" for value in revision_catalogs.values())
                else len(changed_paths) if source.adapter == "git"
                else None if unknown_count and current_source.revision not in previous_revisions
                else len({item["raw_path"] for item in source_references if item["status"] == "affected"})
                if current_source.revision not in previous_revisions else 0
            )
            if affected_count:
                source_summary["status"] = "changed"
                if affected_count == transitive_affected_count:
                    source_summary["message"] = "直接引用文件未变，但代码调用图传播命中至少一条间接关联的 Evidence。"
                elif transitive_affected_count:
                    source_summary["message"] = "存在直接变更的 Evidence 文件及通过代码调用图传播命中的间接关联 Evidence。"
                else:
                    source_summary["message"] = "至少一条已引用 Evidence 的 Raw 文件发生变化。"
            elif unknown_count:
                source_summary["status"] = "unknown"
                source_summary["message"] = "部分 Evidence 无法与当前来源内容可靠比较。"
            elif current_source.revision not in previous_revisions:
                source_summary["status"] = "changed_unreferenced"
                source_summary["message"] = "Source Revision 已变化，但所有可定位 Evidence 文件内容保持不变。"
            else:
                source_summary["status"] = "unchanged"
                source_summary["message"] = "Raw Source Revision 未变化。"
            source_results.append(source_summary)
    finally:
        for root in reversed(catalog_roots):
            try:
                cleanup_raw_snapshot(root)
            except OSError:
                pass
        temporary.cleanup()

    # Pages with incomplete classification cannot be safely mapped to one Source.
    any_source_changed = any(
        not isinstance(source.get("current_revision"), str)
        or any(
            revision != source["current_revision"]
            for revision in source.get("previous_revisions", [])
        )
        for source in source_results
    )
    if any_source_changed:
        for item in path_dependencies:
            if not isinstance(item, dict) or item.get("classification") != "unknown":
                continue
            relative = item.get("path")
            if not isinstance(relative, str) or relative not in sources_by_page:
                continue
            page_entry = sources_by_page[relative]
            if not page_entry["references"]:
                page_entry["references"].append({
                    "page_path": relative,
                    "source_id": None,
                    "previous_revision": None,
                    "current_revision": None,
                    "locator": None,
                    "raw_path": None,
                    "footnote_id": None,
                    "statement_excerpt": None,
                    "status": "unknown",
                    "impact_kind": "unknown",
                    "propagation_paths": [],
                    "line_drift": None,
                    "reason": "页面依赖分类未知；存在 Raw Source Revision 变化，无法判断该页面是否受影响。",
                })

    # Strip internal helper keys and collect freshness + line-drift + orphan diagnostics.
    freshness_counts: dict[str, int] = {
        "fresh": 0,
        "needs_revision_bump": 0,
        "stale_direct": 0,
        "stale_transitive": 0,
        "unknown": 0,
        "untracked": 0,
    }
    line_drift_warnings: list[dict[str, Any]] = []
    all_page_titles: dict[str, str] = {}

    for page in sources_by_page.values():
        all_page_titles[page["path"]] = page["title"]
        for ref in page["references"]:
            ref.pop("_locator_info", None)
            drift = ref.get("line_drift")
            if isinstance(drift, dict) and drift.get("status") in _DRIFT_WARNING_STATUSES:
                line_drift_warnings.append({
                    "page_path": page["path"],
                    "page_title": page["title"],
                    "source_id": ref.get("source_id"),
                    "locator": ref.get("locator"),
                    "status": drift["status"],
                    "missing_symbols": drift.get("missing_symbols", []),
                    "suggested_line": drift.get("suggested_line"),
                    "line_delta": drift.get("line_delta"),
                    "message": drift.get("message"),
                })
        freshness = classify_page_freshness(page)
        page["freshness"] = freshness
        freshness_counts[freshness] = freshness_counts.get(freshness, 0) + 1

    orphan_pages = find_orphan_wiki_pages(wiki_root, all_page_titles)

    impacted_pages: list[dict] = []
    unaffected_reference_count = 0
    for page in sources_by_page.values():
        affected = [item for item in page["references"] if item["status"] == "affected"]
        direct_affected = [item for item in affected if item.get("impact_kind") != "transitive_code_intel"]
        transitive_affected = [item for item in affected if item.get("impact_kind") == "transitive_code_intel"]
        unknown = [item for item in page["references"] if item["status"] == "unknown"]
        unaffected_reference_count += sum(item["status"] == "unaffected" for item in page["references"])
        if affected:
            status = "affected"
        elif unknown:
            status = "unknown"
        else:
            continue
        impacted_pages.append({
            **page,
            "status": status,
            "affected_reference_count": len(affected),
            "direct_affected_reference_count": len(direct_affected),
            "transitive_affected_reference_count": len(transitive_affected),
            "unknown_reference_count": len(unknown),
        })
    impacted_pages.sort(key=lambda item: (item["status"] != "affected", item["path"]))

    affected_page_count = sum(item["status"] == "affected" for item in impacted_pages)
    transitive_affected_page_count = sum(
        item["status"] == "affected" and item["transitive_affected_reference_count"] > 0
        for item in impacted_pages
    )
    unknown_page_count = sum(item["status"] == "unknown" for item in impacted_pages)
    changed_source_count = sum(
        isinstance(item.get("current_revision"), str)
        and any(
            revision != item["current_revision"]
            for revision in item.get("previous_revisions", [])
        )
        for item in source_results
    )
    unknown_source_count = sum(
        item["status"] == "unknown" or item["unknown_reference_count"] > 0
        for item in source_results
    )
    if changed_source_count == 0 and unknown_source_count == 0:
        status = "up_to_date"
    elif affected_page_count:
        status = "changes_detected"
    elif unknown_page_count or unknown_source_count:
        status = "impact_unknown"
    else:
        status = "no_linked_evidence_changed"

    limitations = [
        "影响分析只根据已记录的 Evidence Source / Revision / Locator 建立映射，不推断未声明的语义依赖。",
        "Git 以文件级 Blob SHA 比较；文件发生变化即标记引用受影响，不声称已证明具体行或段落的语义变化。",
        "Git 来源的代码调用图传播仅覆盖静态可解析的 Python / TypeScript / JavaScript / C / C++ 符号与导入关系；未入图谱的文件或动态分发保留在 code_intel.unindexed_or_unknown_files，不声称无间接影响。",
        "行号漂移诊断仅针对文本行范围 Locator 与陈述中的代码标识符做启发式定位提示，不替代人工语义审核，也不将受影响或未知引用降级为未受影响。",
        "Filesystem 不保存历史文件内容；Revision 变化后仅能用 Evidence 的 file_sha256 比较，缺少摘要时标记未知，也不执行跨文件调用链传播。",
        "当前 Revision 取自本地已配置的 Raw Source；分析不会自动 fetch 远程 Git 更新。",
        f"每个 Git Raw Source 最多重开 {_MAX_HISTORICAL_REVISION_CATALOGS_PER_SOURCE} 个历史 Revision；超出部分标记为未知。",
    ]
    return {
        "knowledge_base_id": knowledge_base.knowledge_base_id,
        "snapshot_id": head["current_snapshot_id"],
        "release_sequence": head["release_sequence"],
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "status": status,
        "summary": {
            "source_count": len(source_results),
            "changed_source_count": changed_source_count,
            "unknown_source_count": unknown_source_count,
            "affected_page_count": affected_page_count,
            "transitive_affected_page_count": transitive_affected_page_count,
            "unknown_page_count": unknown_page_count,
            "unaffected_reference_count": unaffected_reference_count,
            "line_drift_warning_count": len(line_drift_warnings),
            "orphan_page_count": len(orphan_pages),
            "needs_revision_bump_page_count": freshness_counts["needs_revision_bump"],
            "code_intel_enabled": code_intel_available(),
        },
        "sources": source_results,
        "pages": impacted_pages,
        "diagnostics": {
            "freshness_counts": freshness_counts,
            "line_drift_warnings": line_drift_warnings,
            "orphan_pages": orphan_pages,
        },
        "limitations": limitations,
    }
