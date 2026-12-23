"""Content-level verification for immutable Candidate Evidence revisions."""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable
from urllib.parse import quote_from_bytes, unquote_to_bytes

from .acp_client import HostStopUnconfirmed, QueryCancelled
from .authorization import AuthorizationDenied, AuthorizationStore
from .deepquery_snapshot import (
    DocumentParserError,
    PARSER_VERSION,
    RawSnapshotError,
    _read_catalogued_source_bytes,
    build_raw_catalog,
    cleanup_raw_snapshot,
    parse_document_bytes,
)
from .models import KnowledgeBase
from .production_artifacts import _canonical, _sha256, _source_catalog_digest
from .snapshot_service import SnapshotService


_LINE_LOCATOR = re.compile(
    r"^(git|filesystem)\.line_range\((.+)#L([1-9][0-9]*)(?:-L([1-9][0-9]*))?\)$"
)
_DOCUMENT_LOCATOR = re.compile(
    r"^document\.block\((.+)#(paragraph:[1-9][0-9]*|"
    r"table:[1-9][0-9]*/row:[1-9][0-9]*/cell:[1-9][0-9]*|"
    r"section:[1-9][0-9]*/(?:header|footer)/(?:paragraph:[1-9][0-9]*|"
    r"table:[1-9][0-9]*/row:[1-9][0-9]*/cell:[1-9][0-9]*))\)$"
)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_CATALOG_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")


class _VerificationFailure(RuntimeError):
    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code
        self.reason = reason


def _parse_locator(locator: str) -> dict:
    if not isinstance(locator, str):
        raise ValueError("Evidence Locator 必须是字符串")
    line = _LINE_LOCATOR.fullmatch(locator)
    if line:
        adapter, encoded_path, start, end = line.groups()
        start_line = int(start)
        end_line = int(end) if end is not None else start_line
        if start_line > end_line:
            raise ValueError("Evidence Locator 起始行大于结束行")
        return {
            "kind": "line_range",
            "adapter": adapter,
            "path": _decode_locator_path(encoded_path),
            "line_start": start_line,
            "line_end": end_line,
        }
    document = _DOCUMENT_LOCATOR.fullmatch(locator)
    if document:
        encoded_path, block_locator = document.groups()
        return {
            "kind": "document_block",
            "adapter": None,
            "path": _decode_locator_path(encoded_path),
            "block_locator": block_locator,
        }
    raise ValueError("Evidence Locator 类型或格式不受支持")


def _decode_locator_path(encoded_path: str) -> str:
    raw = unquote_to_bytes(encoded_path)
    decoded = raw.decode("utf-8", errors="strict")
    if (
        not decoded
        or decoded.startswith("/")
        or "\\" in decoded
        or any(part in {"", ".", ".."} for part in decoded.split("/"))
        or quote_from_bytes(raw, safe="/-._~") != encoded_path
    ):
        raise ValueError("Evidence Locator 路径不是规范的 POSIX 相对路径")
    return decoded


def _require_raw_read(
    authorization: AuthorizationStore,
    owner_id: str,
    knowledge_base_id: str,
    source_id: str,
) -> None:
    principal = authorization.resolve_active_principal(owner_id)
    if principal is None:
        raise AuthorizationDenied("raw.read")
    authorization.require_raw_read(principal, knowledge_base_id, source_id)


def _catalog_failure(error: Exception) -> tuple[str, str]:
    if isinstance(error, AuthorizationDenied):
        return "RAW_ACCESS_DENIED", "当前 Principal 缺少该 Raw Source 的 raw.read Grant。"
    if isinstance(error, PermissionError):
        return "RAW_ACCESS_DENIED", "当前运行身份无法访问该 Raw Source。"
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        return "RETRYABLE_ERROR", "读取固定 Raw Revision 超时，必须重试核验。"
    if isinstance(error, FileNotFoundError):
        return "REVISION_UNAVAILABLE", "固定 Raw Revision 或其来源目录已无法读取。"
    if isinstance(error, RawSnapshotError):
        cause = error.__cause__
        if isinstance(cause, (TimeoutError, subprocess.TimeoutExpired)):
            return "RETRYABLE_ERROR", "读取固定 Raw Revision 超时，必须重试核验。"
        if isinstance(cause, PermissionError):
            return "RAW_ACCESS_DENIED", "当前运行身份无法读取固定 Raw Revision。"
        if isinstance(error.__cause__, subprocess.SubprocessError):
            return "RETRYABLE_ERROR", "Raw Adapter 执行失败，必须重试核验。"
        message = str(error)
        if any(token in message for token in ("符号链接", "挂载点", "路径不安全", "路径超出", "不允许跨越")):
            return "RAW_ACCESS_DENIED", "Raw Source 路径未通过安全边界检查。"
        if any(token in message for token in ("摘要校验失败", "SHA-256 与固定索引不一致", "Blob 对象摘要校验失败")):
            return "CONTRADICTED", "Raw Revision Catalog 与实际来源内容不一致。"
        return "REVISION_UNAVAILABLE", "精确历史 Raw Revision 不存在或无法恢复。"
    if isinstance(error, OSError):
        return "RETRYABLE_ERROR", "读取 Raw Revision 时发生操作系统错误，必须重试核验。"
    return "RETRYABLE_ERROR", f"来源核验运行失败（{type(error).__name__}），必须重试。"


def _finding(
    path: str | None,
    reference: dict,
    *,
    status: str,
    failure_code: str | None,
    reason: str,
    revision_record: dict | None = None,
    actual_file_sha256: str | None = None,
) -> dict:
    return {
        "path": path,
        "source_id": reference.get("source_id"),
        "adapter": (revision_record or {}).get("adapter"),
        "revision": reference.get("revision_id"),
        "locator": reference.get("locator"),
        "file_sha256": actual_file_sha256 or reference.get("file_sha256"),
        "parser_version": reference.get("parser_version"),
        "catalog_manifest_sha256": (revision_record or {}).get("catalog_manifest_sha256"),
        "status": status,
        "failure_code": failure_code,
        "criticality": "unclassified",
        "reason": reason,
    }


def _verify_locator(
    source_catalog,
    adapter: str,
    reference: dict,
    locator_info: dict,
    checkpoint: Callable[[], None] | None,
) -> tuple[str, str | None, str, str | None]:
    if locator_info["adapter"] is not None and locator_info["adapter"] != adapter:
        return "unverified", "RAW_ACCESS_DENIED", "Locator Adapter 与当前 Source allow-list 绑定不一致。", None

    relative_path = locator_info["path"]
    entry = source_catalog.files.get(relative_path)
    if entry is None:
        return "contradicted", "CONTRADICTED", "固定 Revision 中不存在 Locator 指向的文件。", None

    try:
        raw_data, actual_sha256 = _read_catalogued_source_bytes(
            source_catalog, relative_path, entry, checkpoint,
        )
    except (QueryCancelled, HostStopUnconfirmed):
        raise
    except Exception as error:
        code, reason = _catalog_failure(error)
        status = "contradicted" if code == "CONTRADICTED" else "unverified"
        return status, code, reason, None

    expected_file_sha256 = reference.get("file_sha256")
    if expected_file_sha256 is not None:
        if not isinstance(expected_file_sha256, str) or not _SHA256.fullmatch(expected_file_sha256):
            return "contradicted", "CONTRADICTED", "Evidence file_sha256 格式无效。", actual_sha256
        if actual_sha256 != expected_file_sha256:
            return "contradicted", "CONTRADICTED", "原始文件 SHA-256 与 Evidence 声明不一致。", actual_sha256

    if locator_info["kind"] == "line_range":
        try:
            text = raw_data.decode("utf-8-sig", errors="strict")
        except UnicodeError:
            return "contradicted", "CONTRADICTED", "行范围 Locator 指向的文件不是有效 UTF-8 文本。", actual_sha256
        lines = text.splitlines()
        if locator_info["line_end"] > len(lines):
            return "contradicted", "CONTRADICTED", "Evidence 行范围超出固定 Revision 的实际文件行数。", actual_sha256
        return "verified", None, "固定 Revision 中的文件摘要和行范围均可复现。", actual_sha256

    expected_parser = reference.get("parser_version")
    if not isinstance(reference.get("file_sha256"), str):
        return "contradicted", "CONTRADICTED", "DOCX Evidence 缺少 file_sha256。", actual_sha256
    if not isinstance(expected_parser, str) or not expected_parser:
        return "contradicted", "CONTRADICTED", "DOCX Evidence 缺少 parser_version。", actual_sha256
    if PARSER_VERSION == "unavailable" or expected_parser != PARSER_VERSION:
        return "unverified", "REVISION_UNAVAILABLE", "当前环境无法使用 Evidence 绑定的 Parser 版本重放该 DOCX。", actual_sha256
    try:
        parsed = parse_document_bytes(raw_data, relative_path)
    except DocumentParserError:
        return "contradicted", "CONTRADICTED", "固定 Revision 的 DOCX 无法按声明的 Parser 重新解析。", actual_sha256
    blocks = parsed.get("blocks")
    if not isinstance(blocks, list) or not any(
        isinstance(block, dict) and block.get("locator") == locator_info["block_locator"]
        for block in blocks
    ):
        return "contradicted", "CONTRADICTED", "DOCX block Locator 在固定 Revision 中不存在。", actual_sha256
    return "verified", None, "固定 Revision 中的原始文件摘要和 DOCX block Locator 均可复现。", actual_sha256


def verify_source_evidence(
    knowledge_base: KnowledgeBase,
    workspace_root: Path,
    dependency_manifest: dict,
    owner_id: str,
    authorization: AuthorizationStore,
    *,
    expected_revision_set_id: str | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> dict:
    """Verify every Candidate Evidence against its exact immutable Raw Revision.

    Git revisions are reopened by exact Commit SHA from the local object database.
    Filesystem revisions are verifiable only while the live inventory still matches;
    the adapter does not pretend that an inventory digest is a historical archive.
    """
    records = dependency_manifest.get("candidate_evidence_revision_set")
    revision_set_id = dependency_manifest.get("candidate_evidence_revision_set_id")
    if not isinstance(records, list) or not isinstance(revision_set_id, str):
        return {
            "status": "BLOCKED",
            "summary": "Candidate 缺少完整的 Evidence Revision Set，不能进行来源核验。",
            "coverage": {"total": 0, "verified": 0, "unverified": 1, "contradicted": 0},
            "verified_count": 0,
            "unverified_count": 1,
            "contradicted_count": 0,
            "blocked_count": 1,
            "findings": [{
                "path": None,
                "status": "unverified",
                "failure_code": "REVISION_UNAVAILABLE",
                "criticality": "unclassified",
                "reason": "Candidate Evidence Revision Set 缺失；需要重新生成 Candidate。",
            }],
            "unknown_paths": dependency_manifest.get("unknown_paths", []),
            "approval_blocked": True,
        }

    actual_set_id = _sha256(_canonical(records))
    if (
        actual_set_id != revision_set_id
        or (expected_revision_set_id is not None and expected_revision_set_id != revision_set_id)
    ):
        return {
            "status": "FAIL",
            "summary": "Candidate Evidence Revision Set 与冻结候选绑定不一致。",
            "coverage": {"total": 1, "verified": 0, "unverified": 0, "contradicted": 1},
            "verified_count": 0,
            "unverified_count": 0,
            "contradicted_count": 1,
            "blocked_count": 1,
            "findings": [{
                "path": None,
                "status": "contradicted",
                "failure_code": "CONTRADICTED",
                "criticality": "unclassified",
                "reason": "Revision Set 摘要或 Candidate 绑定 ID 不匹配。",
            }],
            "unknown_paths": dependency_manifest.get("unknown_paths", []),
            "approval_blocked": True,
        }

    configured = {source.id: source for source in knowledge_base.raw_sources}
    source_config_digests = dependency_manifest.get("source_config_digests", {})
    revision_records: dict[tuple[str, str, str], dict] = {}
    catalog_sources: dict[tuple[str, str, str], object] = {}
    catalog_failures: dict[tuple[str, str, str], tuple[str, str]] = {}
    temporary_catalogs: list[tuple[object, Path]] = []

    try:
        for record in records:
            if not isinstance(record, dict):
                continue
            source_id = record.get("source_id")
            adapter = record.get("adapter")
            revision = record.get("revision")
            key = (source_id, adapter, revision)
            if not all(isinstance(value, str) and value for value in key):
                continue
            if key in revision_records:
                catalog_failures[key] = (
                    "CONTRADICTED", "Candidate Evidence Revision Set 包含重复 Revision 记录。",
                )
                continue
            revision_records[key] = record
            source_config = configured.get(source_id)
            if source_config is None or source_config.adapter != adapter:
                catalog_failures[key] = (
                    "RAW_ACCESS_DENIED", "Evidence Source 不在当前 Knowledge Base allow-list，或 Adapter 绑定不一致。",
                )
                continue
            expected_config_digest = source_config_digests.get(source_id)
            if (
                not isinstance(expected_config_digest, str)
                or expected_config_digest != SnapshotService._raw_source_config_digest(source_config)
            ):
                catalog_failures[key] = (
                    "RAW_ACCESS_DENIED", "Raw Source 配置与 Candidate 冻结时的来源绑定不一致。",
                )
                continue
            expected_catalog_digest = record.get("catalog_manifest_sha256")
            if not isinstance(expected_catalog_digest, str) or not _CATALOG_SHA256.fullmatch(expected_catalog_digest):
                failure_code = record.get("catalog_failure_code")
                if failure_code not in {
                    "RAW_ACCESS_DENIED", "REVISION_UNAVAILABLE", "RETRYABLE_ERROR", "CONTRADICTED",
                }:
                    failure_code = "REVISION_UNAVAILABLE"
                failure_reasons = {
                    "RAW_ACCESS_DENIED": "当前 Principal 无权读取该历史 Raw Revision，或来源绑定不匹配。",
                    "REVISION_UNAVAILABLE": "精确历史 Raw Revision 无法恢复；不能用当前版本替代。",
                    "RETRYABLE_ERROR": "固定 Revision 的 Catalog 构建发生临时错误，必须重试核验。",
                    "CONTRADICTED": "固定 Revision 的 Catalog 元数据与实际来源内容矛盾。",
                }
                catalog_failures[key] = (failure_code, failure_reasons[failure_code])
                continue
            try:
                if checkpoint is not None:
                    checkpoint()
                _require_raw_read(authorization, owner_id, knowledge_base.knowledge_base_id, source_id)
                temporary_root = Path(tempfile.mkdtemp(prefix="engineer-wiki-source-verify-"))
                catalog = None
                try:
                    single_source_kb = knowledge_base.model_copy(update={"raw_sources": [source_config]})
                    catalog = build_raw_catalog(
                        single_source_kb,
                        workspace_root,
                        temporary_root / "catalog",
                        checkpoint=checkpoint,
                        revision_overrides={source_id: revision},
                    )
                    source_catalog = catalog.sources.get(source_id)
                    if source_catalog is None or source_catalog.revision != revision:
                        raise _VerificationFailure(
                            "REVISION_UNAVAILABLE", "Adapter 未能重建 Evidence 声明的精确 Revision。",
                        )
                    actual_catalog_digest = _source_catalog_digest(source_catalog)
                    if actual_catalog_digest != expected_catalog_digest:
                        raise _VerificationFailure(
                            "CONTRADICTED", "重建的 Raw Catalog Manifest 摘要与 Candidate Revision Set 不一致。",
                        )
                    catalog_sources[key] = source_catalog
                    temporary_catalogs.append((catalog, temporary_root))
                    catalog = None
                    temporary_root = None
                finally:
                    if catalog is not None:
                        try:
                            cleanup_raw_snapshot(catalog.root)
                        except Exception:
                            pass
                    if temporary_root is not None:
                        shutil.rmtree(temporary_root, ignore_errors=True)
            except (QueryCancelled, HostStopUnconfirmed):
                raise
            except _VerificationFailure as error:
                catalog_failures[key] = (error.code, error.reason)
            except Exception as error:
                catalog_failures[key] = _catalog_failure(error)

        findings = []
        path_dependencies = dependency_manifest.get("path_dependencies", [])
        if not isinstance(path_dependencies, list):
            path_dependencies = []
        referenced_revision_keys = set()
        for path_item in path_dependencies:
            if not isinstance(path_item, dict):
                continue
            for reference in path_item.get("evidence_refs", []):
                if not isinstance(reference, dict):
                    continue
                source_id = reference.get("source_id")
                revision = reference.get("revision_id")
                source_config = configured.get(source_id)
                adapter = source_config.adapter if source_config is not None else "unknown"
                key = (source_id, adapter, revision)
                if all(isinstance(value, str) and value for value in key):
                    referenced_revision_keys.add(key)
        for source_id, adapter, revision in sorted(set(revision_records) - referenced_revision_keys):
            findings.append({
                "path": None,
                "source_id": source_id,
                "adapter": adapter,
                "revision": revision,
                "status": "contradicted",
                "failure_code": "CONTRADICTED",
                "criticality": "unclassified",
                "reason": "Candidate Evidence Revision Set 包含未被 Candidate Evidence 引用的多余 Revision。",
            })
        if len(revision_records) != len(records):
            findings.append({
                "path": None,
                "status": "contradicted",
                "failure_code": "CONTRADICTED",
                "criticality": "unclassified",
                "reason": "Candidate Evidence Revision Set 包含格式无效或重复的记录。",
            })
        for path_item in path_dependencies:
            if not isinstance(path_item, dict):
                continue
            wiki_path = path_item.get("path")
            for conflict in path_item.get("evidence_metadata_conflicts", []):
                findings.append({
                    "path": wiki_path,
                    "source_id": conflict.get("source_id") if isinstance(conflict, dict) else None,
                    "revision": conflict.get("revision_id") if isinstance(conflict, dict) else None,
                    "locator": conflict.get("locator") if isinstance(conflict, dict) else None,
                    "status": "contradicted",
                    "failure_code": "CONTRADICTED",
                    "criticality": "unclassified",
                    "reason": "同一 Evidence Locator 的 file_sha256、parser_version 或 kind 元数据发生冲突。",
                })
            references = path_item.get("evidence_refs", [])
            if not isinstance(references, list):
                continue
            for reference in references:
                if not isinstance(reference, dict):
                    continue
                source_id = reference.get("source_id")
                revision = reference.get("revision_id")
                source_config = configured.get(source_id)
                adapter = source_config.adapter if source_config is not None else "unknown"
                key = (source_id, adapter, revision)
                revision_record = revision_records.get(key)
                if source_config is None:
                    findings.append(_finding(
                        wiki_path, reference, status="unverified",
                        failure_code="RAW_ACCESS_DENIED",
                        reason="Evidence Source 不在当前 Knowledge Base allow-list。",
                        revision_record=revision_record,
                    ))
                    continue
                if revision_record is None:
                    findings.append(_finding(
                        wiki_path, reference, status="contradicted",
                        failure_code="CONTRADICTED",
                        reason="Evidence 引用的 Source / Revision 未包含在 Candidate Evidence Revision Set。",
                    ))
                    continue
                catalog_failure = catalog_failures.get(key)
                if catalog_failure is not None:
                    code, reason = catalog_failure
                    findings.append(_finding(
                        wiki_path, reference,
                        status="contradicted" if code == "CONTRADICTED" else "unverified",
                        failure_code=code, reason=reason, revision_record=revision_record,
                    ))
                    continue
                source_catalog = catalog_sources.get(key)
                if source_catalog is None:
                    findings.append(_finding(
                        wiki_path, reference, status="unverified",
                        failure_code="REVISION_UNAVAILABLE",
                        reason="精确 Raw Revision Catalog 未能恢复。",
                        revision_record=revision_record,
                    ))
                    continue
                try:
                    if checkpoint is not None:
                        checkpoint()
                    # Authorization is checked again immediately before each Evidence read.
                    _require_raw_read(
                        authorization, owner_id, knowledge_base.knowledge_base_id, source_id,
                    )
                    locator_info = _parse_locator(reference.get("locator"))
                except (QueryCancelled, HostStopUnconfirmed):
                    raise
                except AuthorizationDenied:
                    findings.append(_finding(
                        wiki_path, reference, status="unverified",
                        failure_code="RAW_ACCESS_DENIED",
                        reason="核验时当前 Principal 已不再拥有该 Raw Source 的 raw.read Grant。",
                        revision_record=revision_record,
                    ))
                    continue
                except (TypeError, ValueError, UnicodeError) as error:
                    findings.append(_finding(
                        wiki_path, reference, status="contradicted",
                        failure_code="CONTRADICTED",
                        reason=f"Evidence Locator 无法解析：{error}",
                        revision_record=revision_record,
                    ))
                    continue
                status, code, reason, actual_sha256 = _verify_locator(
                    source_catalog, adapter, reference, locator_info, checkpoint,
                )
                findings.append(_finding(
                    wiki_path, reference, status=status, failure_code=code,
                    reason=reason, revision_record=revision_record,
                    actual_file_sha256=actual_sha256,
                ))

        verified_count = sum(item.get("status") == "verified" for item in findings)
        contradicted_count = sum(item.get("status") == "contradicted" for item in findings)
        unverified_count = sum(item.get("status") == "unverified" for item in findings)
        unknown_paths = dependency_manifest.get("unknown_paths", [])
        if not isinstance(unknown_paths, list):
            unknown_paths = []
        if contradicted_count:
            status = "FAIL"
            summary = f"发现 {contradicted_count} 条 Evidence 与固定来源内容矛盾。"
        elif unverified_count or unknown_paths:
            status = "BLOCKED"
            summary = (
                f"已核验 {verified_count} 条 Evidence，另有 {unverified_count} 条未核验；"
                f"未分类文件 {len(unknown_paths)} 个。未核验 Evidence 按 unclassified / critical 阻断批准。"
            )
        else:
            status = "PASS"
            summary = f"全部 {verified_count} 条 Evidence 均已按精确 Raw Revision 和 Locator 重放核验。"

        return {
            "status": status,
            "summary": summary,
            "coverage": {
                "total": len(findings),
                "verified": verified_count,
                "unverified": unverified_count,
                "contradicted": contradicted_count,
            },
            "verified_count": verified_count,
            "unverified_count": unverified_count,
            "contradicted_count": contradicted_count,
            "blocked_count": unverified_count + contradicted_count,
            "findings": findings,
            "unknown_paths": unknown_paths,
            "approval_blocked": status != "PASS",
        }
    finally:
        for catalog, temporary_root in temporary_catalogs:
            try:
                cleanup_raw_snapshot(catalog.root)
            except Exception:
                pass
            shutil.rmtree(temporary_root, ignore_errors=True)
