"""Read-only Model Context Protocol (MCP) server for Engineer Wiki over stdio.

Exposes Published Wiki snapshots, FTS search, link graph, revision-pinned
``wiki-code-intel`` symbol/call-graph navigation, bounded pinned Raw Source
evidence (text lines and DOCX structured blocks), and Raw Revision impact
diagnostics to any local MCP-capable coding agent (Antigravity, Claude Code,
Codex, Cursor, etc.).

Security & Provenance invariants:
- Pure Python stdlib JSON-RPC 2.0 over stdio; zero third-party MCP SDK deps.
- Strictly read-only: never writes Published Heads, Candidates, Jobs, or Runs.
- Fail-closed local identity: requires an explicit enabled local user via
  ``--principal`` or ``ENGINEER_WIKI_MCP_PRINCIPAL``; live ACL checks
  (``kb.read``, ``raw.read``, ``kb.produce``, ``source_intersection``,
  ``raw_source_config_drift``) are re-verified on every single tool call.
- Revision-pinned source access: Git sources are read exclusively via
  ``RawCatalog`` + ``git cat-file blob`` (never unpinned working trees).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterator, TextIO
from urllib.parse import quote_from_bytes

from pydantic import ValidationError

from .authorization import AuthorizationDenied, AuthorizationStore, Principal
from .code_intel_service import CodeIntelBatch, CodeIntelError, execute_code_intel_batch
from .config import load_config
from .deepquery_snapshot import (
    GIT_READ_TIMEOUT_SECONDS,
    MAX_MATERIALIZED_FILE_BYTES,
    UNSUPPORTED_DOCUMENT_EXTENSIONS,
    RawSnapshotError,
    _git_env,
    _git_revision,
    _is_document_path,
    _read_catalogued_source_bytes,
    build_raw_catalog,
    cleanup_raw_snapshot,
    parse_document_bytes,
    DocumentParserError,
)
from .graph import GraphError, build_graph
from .local_auth import LocalAuthStore
from .models import KnowledgeBase
from .reader import ReaderError, load_snapshot_data
from .run_store import RunStore, RunStoreError
from .search import SearchError, search_snapshot
from .settings import Settings
from .snapshot_service import SnapshotError, SnapshotService
from .source_impact import SourceImpactError, analyze_raw_revision_impact

SERVER_NAME = "engineer-wiki-mcp"
SERVER_VERSION = "0.1.0"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")


def _locator_path(rel_path: str) -> str:
    """Canonical RFC 3986 Locator path, identical to wiki-lint validate.py."""
    return quote_from_bytes(rel_path.encode("utf-8"), safe="/-._~")
ENV_MCP_PRINCIPAL = "ENGINEER_WIKI_MCP_PRINCIPAL"
ENV_MCP_CONFIG = "ENGINEER_WIKI_CONFIG"

_KB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_SOURCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_MAX_EVIDENCE_LINES = 200
_MAX_EVIDENCE_BYTES = 32 * 1024
_MAX_DOC_BLOCKS_PREVIEW = 50

logger = logging.getLogger(__name__)


class McpError(RuntimeError):
    """Safe structured tool error returned to MCP clients without stack traces."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _require_str(args: dict[str, Any], key: str, *, max_len: int = 1024) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise McpError("INVALID_PARAMS", f"参数 `{key}` 必须是非空字符串（≤{max_len} 字符）")
    if "\x00" in value or any(ord(ch) < 32 and ch not in {"\t"} for ch in value):
        raise McpError("INVALID_PARAMS", f"参数 `{key}` 包含非法控制字符")
    return value.strip()


def _optional_str(args: dict[str, Any], key: str, *, max_len: int = 1024) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > max_len:
        raise McpError("INVALID_PARAMS", f"参数 `{key}` 必须是字符串（≤{max_len} 字符）")
    if "\x00" in value or any(ord(ch) < 32 and ch not in {"\t"} for ch in value):
        raise McpError("INVALID_PARAMS", f"参数 `{key}` 包含非法控制字符")
    stripped = value.strip()
    return stripped or None


def _optional_int(
    args: dict[str, Any],
    key: str,
    *,
    default: int | None = None,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int | None:
    value = args.get(key)
    if value is None:
        return default
    if type(value) is not int:
        raise McpError("INVALID_PARAMS", f"参数 `{key}` 必须是整数")
    if minimum is not None and value < minimum:
        raise McpError("INVALID_PARAMS", f"参数 `{key}` 不能小于 {minimum}")
    if maximum is not None and value > maximum:
        raise McpError("INVALID_PARAMS", f"参数 `{key}` 不能大于 {maximum}")
    return value


def _validate_safe_rel_path(value: str, field: str = "path") -> str:
    if not value or len(value) > 1024 or "\\" in value or "\x00" in value:
        raise McpError("INVALID_PARAMS", f"参数 `{field}` 必须是安全的 POSIX 相对路径")
    path = PurePosixPath(value)
    win = PureWindowsPath(value)
    if (
        value.startswith("/")
        or path.is_absolute()
        or win.is_absolute()
        or bool(win.drive)
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise McpError("INVALID_PARAMS", f"参数 `{field}` 包含路径穿越或绝对路径")
    return "/".join(path.parts)


_READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "wiki_list_kbs",
        "description": (
            "List configured Engineer Wiki knowledge bases readable by the active local principal, "
            "including publication status, snapshot ID, visibility mode, and authorized raw sources."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "wiki_list_pages",
        "description": (
            "List visible Markdown pages in a Published Knowledge Base snapshot, "
            "optionally filtered by a POSIX path prefix."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "knowledge_base_id": {"type": "string", "description": "Knowledge Base ID"},
                "path_prefix": {
                    "type": "string",
                    "description": "Optional POSIX path prefix filter (e.g. 'architecture/').",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 200},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
            "required": ["knowledge_base_id"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "wiki_read_page",
        "description": (
            "Read a single visible Markdown page from a Published Knowledge Base snapshot "
            "by page_id or POSIX relative path."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "knowledge_base_id": {"type": "string", "description": "Knowledge Base ID"},
                "page_id": {"type": "string", "description": "Canonical page_id from wiki_list_pages/wiki_search"},
                "path": {"type": "string", "description": "POSIX relative Markdown path (e.g. 'index.md')"},
            },
            "required": ["knowledge_base_id"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "wiki_search",
        "description": (
            "Full-text search (FTS5 trigram / substring) across visible pages of a Published Knowledge Base snapshot."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "knowledge_base_id": {"type": "string", "description": "Knowledge Base ID"},
                "query": {"type": "string", "minLength": 1, "maxLength": 200, "description": "Search query text"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
            "required": ["knowledge_base_id", "query"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "wiki_graph",
        "description": (
            "Inspect the derived Markdown link graph of a Published Knowledge Base snapshot "
            "(full bounded graph or neighborhood around one page_id)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "knowledge_base_id": {"type": "string", "description": "Knowledge Base ID"},
                "page_id": {"type": "string", "description": "Optional center page_id for neighborhood traversal"},
                "direction": {
                    "type": "string",
                    "enum": ["outgoing", "incoming", "both"],
                    "default": "both",
                },
                "depth": {"type": "integer", "minimum": 1, "maximum": 2, "default": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100},
            },
            "required": ["knowledge_base_id"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "wiki_code_intel",
        "description": (
            "Query revision-pinned symbol definitions, callers, callees, multi-hop call chains, "
            "changed-file impact, or architecture concepts from wiki-code-intel for an authorized Raw Source. "
            "Requires raw.read on the requested source_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "knowledge_base_id": {"type": "string"},
                "source_id": {"type": "string"},
                "op": {
                    "type": "string",
                    "enum": [
                        "find_symbol",
                        "get_callers",
                        "get_callees",
                        "trace",
                        "impact",
                        "list_concepts",
                    ],
                },
                "query": {"type": "string", "description": "Symbol query string (for find_symbol)"},
                "symbol_id": {"type": "string", "description": "Symbol ID (for get_callers/get_callees/trace)"},
                "direction": {
                    "type": "string",
                    "enum": ["callees", "callers"],
                    "default": "callees",
                },
                "changed_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "POSIX relative file paths (for impact)",
                },
                "max_depth": {"type": "integer", "minimum": 1, "maximum": 6, "default": 3},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                "revision": {
                    "type": "string",
                    "description": "Optional pinned Git commit SHA override.",
                },
            },
            "required": ["knowledge_base_id", "source_id", "op"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "wiki_read_raw_evidence",
        "description": (
            "Read bounded, revision-pinned raw source lines (1..200 lines) or parsed DOCX document blocks "
            "from an authorized Raw Source, returning exact revision, file_sha256, and canonical Evidence locator. "
            "Requires raw.read on the requested source_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "knowledge_base_id": {"type": "string"},
                "source_id": {"type": "string"},
                "path": {"type": "string", "description": "POSIX relative file path inside the Raw Source"},
                "line_start": {"type": "integer", "minimum": 1, "description": "1-based start line for text files"},
                "line_end": {"type": "integer", "minimum": 1, "description": "1-based inclusive end line (<= line_start + 199)"},
                "locator": {"type": "string", "description": "DOCX block locator (e.g. 'paragraph:12' or 'table:1/row:2/cell:1')"},
                "revision": {"type": "string", "description": "Optional pinned Git commit SHA override."},
            },
            "required": ["knowledge_base_id", "source_id", "path"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "wiki_raw_impact",
        "description": (
            "Run Published Wiki vs current Raw Revision impact and health diagnostics "
            "(stale sources, direct & transitive call-graph affected pages, line drift, freshness, orphan pages). "
            "Requires kb.produce and raw.read on all dependent sources."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "knowledge_base_id": {"type": "string"},
            },
            "required": ["knowledge_base_id"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY_ANNOTATIONS,
    },
]

_TOOL_NAMES = frozenset(tool["name"] for tool in TOOL_DEFINITIONS)


class EngineerWikiMcpServer:
    """Read-only, ACL-enforced MCP server bound to one local Engineer Wiki workspace."""

    def __init__(self, settings: Settings, principal_username: str) -> None:
        self.settings = settings
        self.principal_username = principal_username.strip()
        if not self.principal_username:
            raise ValueError("principal_username 不能为空")

    def _open_store(self) -> RunStore:
        return RunStore.for_workspace(self.settings.workspace_root)

    def _resolve_principal(self, store: RunStore) -> Principal:
        username_key = LocalAuthStore._username_key(self.principal_username)
        if not username_key:
            raise McpError("PRINCIPAL_REQUIRED", "缺少本地用户身份")
        with store._connection() as connection:
            row = connection.execute(
                "SELECT user_id, username, display_name, is_admin, enabled FROM users WHERE username_key=?",
                (username_key,),
            ).fetchone()
        if row is None or not row["enabled"]:
            raise McpError("PRINCIPAL_UNAVAILABLE", "本地账号不存在或已停用，拒绝 MCP 访问")
        return Principal.from_user(dict(row))

    def _load_config_kbs(self) -> list[KnowledgeBase]:
        loaded = load_config(self.settings)
        if loaded.config is None:
            detail = "；".join(loaded.errors) or "知识库配置无效"
            raise McpError("CONFIG_UNAVAILABLE", detail)
        return list(loaded.config.knowledge_bases)

    def _check_head_visibility(
        self,
        service: SnapshotService,
        acl: AuthorizationStore,
        principal: Principal,
        configured: KnowledgeBase,
        head: dict[str, Any],
    ) -> None:
        kb_id = configured.knowledge_base_id
        if head["status"] != "published":
            raise McpError("KB_QUARANTINED", "知识库处于隔离状态，普通读取已关闭")
        visibility = head["visibility_manifest"]
        mode = visibility.get("visibility_mode")
        if mode == "source_intersection":
            dep_source_ids = set(head["dependency_manifest"].get("raw_source_ids", []))
            configured_ids = {source.id for source in configured.raw_sources}
            drifted = service.raw_source_config_drift(head, configured.raw_sources)
            for source_id in sorted(dep_source_ids):
                if (
                    source_id not in configured_ids
                    or source_id in drifted
                    or not acl.has_raw_read(principal, kb_id, source_id)
                ):
                    raise McpError(
                        "RAW_ACCESS_DENIED",
                        f"缺少读取该知识库所需的 Raw Source 授权或来源配置已漂移：{source_id}",
                    )
        elif mode != "kb_readers":
            raise McpError("KB_QUARANTINED", "知识库可见性状态不受支持")

    def _load_published_kb(
        self,
        kb_id: str,
        store: RunStore,
        principal: Principal,
    ) -> tuple[KnowledgeBase, KnowledgeBase, dict[str, Any], dict[str, Any]]:
        if not _KB_ID_RE.fullmatch(kb_id):
            raise McpError("INVALID_PARAMS", "knowledge_base_id 格式无效")
        configured = next(
            (item for item in self._load_config_kbs() if item.knowledge_base_id == kb_id),
            None,
        )
        if configured is None:
            raise McpError("KB_NOT_FOUND", f"Knowledge Base 不存在：{kb_id}")
        acl = AuthorizationStore(store)
        try:
            acl.require_kb_permission(principal, kb_id, "kb.read")
        except AuthorizationDenied as error:
            raise McpError("PERMISSION_DENIED", str(error)) from error

        service = SnapshotService(store, self.settings.workspace_root)
        try:
            head = service.get_head(kb_id)
        except SnapshotError as error:
            raise McpError(error.code, str(error)) from error
        if head is None:
            raise McpError("KB_NOT_IMPORTED", "知识库尚未显式导入并发布，普通读取已关闭")
        self._check_head_visibility(service, acl, principal, configured, head)

        try:
            published_path = service.wiki_relative_path(kb_id, head["current_snapshot_id"])
        except SnapshotError as error:
            raise McpError(error.code, str(error)) from error
        published_kb = configured.model_copy(update={"path": published_path})
        try:
            snapshot = load_snapshot_data(published_kb, self.settings.workspace_root)
        except ReaderError as error:
            raise McpError(error.code, str(error)) from error
        return configured, published_kb, head, snapshot

    @contextmanager
    def _pinned_raw_source(
        self,
        configured: KnowledgeBase,
        source_id: str,
        store: RunStore,
        principal: Principal,
        *,
        revision: str | None = None,
    ) -> Iterator[tuple[Any, Any]]:
        if not _SOURCE_ID_RE.fullmatch(source_id):
            raise McpError("INVALID_PARAMS", "source_id 格式无效")
        source = next((item for item in configured.raw_sources if item.id == source_id), None)
        if source is None:
            raise McpError("RAW_SOURCE_NOT_FOUND", f"Raw Source 不存在：{source_id}")
        acl = AuthorizationStore(store)
        try:
            acl.require_raw_read(principal, configured.knowledge_base_id, source_id)
        except AuthorizationDenied as error:
            raise McpError("RAW_ACCESS_DENIED", f"缺少 Raw Source 读取授权：{source_id}") from error

        if revision is not None:
            if source.adapter == "git":
                if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision):
                    raise McpError(
                        "INVALID_PARAMS",
                        "Git revision 必须为 40 或 64 位小写 Commit SHA（不允许传分支名或 Tag）",
                    )
            elif source.adapter == "filesystem":
                if not re.fullmatch(r"sha256:[0-9a-f]{64}", revision):
                    raise McpError(
                        "INVALID_PARAMS",
                        "Filesystem revision 必须为 sha256:<64位小写十六进制>",
                    )

        single_kb = configured.model_copy(update={"raw_sources": [source]})
        overrides = {source_id: revision} if revision is not None else None
        raw_catalog = None
        with tempfile.TemporaryDirectory(prefix="engineer-wiki-mcp-raw-") as temp_dir:
            try:
                raw_catalog = build_raw_catalog(
                    single_kb,
                    self.settings.workspace_root,
                    Path(temp_dir) / "catalog",
                    revision_overrides=overrides,
                )
            except RawSnapshotError as error:
                raise McpError("RAW_SNAPSHOT_ERROR", str(error)) from error
            try:
                pinned_source = raw_catalog.sources[source_id]
                if revision is not None and source.adapter == "git":
                    root_repo = pinned_source.git_repositories.get("")
                    if root_repo is None:
                        raise McpError("RAW_SNAPSHOT_ERROR", "Git 仓库上下文缺失")
                    try:
                        allowed_tip = _git_revision(root_repo.path, source.ref)
                        ancestor = subprocess.run(
                            [
                                "git",
                                "-C",
                                str(root_repo.path),
                                "merge-base",
                                "--is-ancestor",
                                revision,
                                allowed_tip,
                            ],
                            check=False,
                            capture_output=True,
                            timeout=GIT_READ_TIMEOUT_SECONDS,
                            env=_git_env(),
                        )
                    except (RawSnapshotError, OSError, subprocess.SubprocessError) as error:
                        raise McpError("RAW_SNAPSHOT_ERROR", str(error)) from error
                    if ancestor.returncode != 0:
                        raise McpError(
                            "RAW_ACCESS_DENIED",
                            "指定的 revision 不在配置允许的 Git Ref 祖先范围内",
                        )
                yield raw_catalog, pinned_source
            finally:
                if raw_catalog is not None:
                    try:
                        cleanup_raw_snapshot(raw_catalog.root)
                    except Exception:
                        logger.warning("Failed to clean up temporary MCP RawCatalog")

    # ---- Tool implementations ----

    def _tool_list_kbs(self, args: dict[str, Any], store: RunStore, principal: Principal) -> dict[str, Any]:
        _ = args
        acl = AuthorizationStore(store)
        service = SnapshotService(store, self.settings.workspace_root)
        items = []
        for kb in self._load_config_kbs():
            kb_id = kb.knowledge_base_id
            if not acl.has_kb_permission(principal, kb_id, "kb.read"):
                continue
            head = None
            try:
                head = service.get_head(kb_id)
            except SnapshotError:
                head = None
            readable = False
            pub_status = "not_imported"
            snapshot_id = None
            release_sequence = None
            visibility_mode = None
            if head is not None:
                visibility_mode = head["visibility_manifest"].get("visibility_mode")
                if head["status"] != "published":
                    pub_status = "quarantined"
                else:
                    try:
                        self._check_head_visibility(service, acl, principal, kb, head)
                        readable = True
                        pub_status = "published"
                        snapshot_id = head["current_snapshot_id"]
                        release_sequence = head["release_sequence"]
                    except McpError:
                        pub_status = "restricted"

            authorized_raw_sources = [
                {
                    "id": source.id,
                    "adapter": source.adapter,
                    "ref": source.ref,
                }
                for source in kb.raw_sources
                if acl.has_raw_read(principal, kb_id, source.id)
            ]
            items.append({
                "knowledge_base_id": kb_id,
                "display_name": kb.display_name,
                "publication_status": pub_status,
                "readable": readable,
                "current_snapshot_id": snapshot_id,
                "release_sequence": release_sequence,
                "visibility_mode": visibility_mode,
                "authorized_raw_sources": authorized_raw_sources,
            })
        return {
            "principal": principal.display_name,
            "knowledge_bases": items,
        }

    def _tool_list_pages(self, args: dict[str, Any], store: RunStore, principal: Principal) -> dict[str, Any]:
        kb_id = _require_str(args, "knowledge_base_id", max_len=64)
        path_prefix = _optional_str(args, "path_prefix", max_len=512)
        if path_prefix is not None:
            normalized_prefix = path_prefix.lstrip("/")
            if "\\" in normalized_prefix or ".." in PurePosixPath(normalized_prefix).parts:
                raise McpError("INVALID_PARAMS", "path_prefix 必须是安全的 POSIX 相对前缀")
        else:
            normalized_prefix = None
        limit = _optional_int(args, "limit", default=200, minimum=1, maximum=500)
        offset = _optional_int(args, "offset", default=0, minimum=0)
        assert limit is not None and offset is not None

        _, _, head, snapshot = self._load_published_kb(kb_id, store, principal)
        all_pages = sorted(
            snapshot["page_details"].values(),
            key=lambda item: (item["path"], item["page_id"]),
        )
        if normalized_prefix:
            all_pages = [item for item in all_pages if item["path"].startswith(normalized_prefix)]
        sliced = all_pages[offset:offset + limit]
        return {
            "knowledge_base_id": kb_id,
            "snapshot_id": snapshot["snapshot_id"],
            "release_sequence": head["release_sequence"],
            "total": len(all_pages),
            "limit": limit,
            "offset": offset,
            "pages": [
                {
                    "page_id": item["page_id"],
                    "path": item["path"],
                    "title": item["title"],
                    "content_status": item.get("content_status"),
                }
                for item in sliced
            ],
        }

    def _tool_read_page(self, args: dict[str, Any], store: RunStore, principal: Principal) -> dict[str, Any]:
        kb_id = _require_str(args, "knowledge_base_id", max_len=64)
        page_id = _optional_str(args, "page_id", max_len=128)
        rel_path = _optional_str(args, "path", max_len=1024)
        if not page_id and not rel_path:
            raise McpError("INVALID_PARAMS", "必须提供 page_id 或 path")
        if rel_path is not None:
            rel_path = _validate_safe_rel_path(rel_path, "path")

        _, _, head, snapshot = self._load_published_kb(kb_id, store, principal)
        pages = snapshot["page_details"]
        page = None
        if page_id is not None:
            page = pages.get(page_id)
            if page is None:
                raise McpError("PAGE_NOT_FOUND", f"页面不存在或不可见：{page_id}")
            if rel_path is not None and page["path"] != rel_path:
                raise McpError("INVALID_PARAMS", "page_id 与 path 指向不同页面")
        else:
            page = next((item for item in pages.values() if item["path"] == rel_path), None)
            if page is None:
                raise McpError("PAGE_NOT_FOUND", f"页面不存在或不可见：{rel_path}")
        return {
            "knowledge_base_id": kb_id,
            "snapshot_id": snapshot["snapshot_id"],
            "release_sequence": head["release_sequence"],
            "page_id": page["page_id"],
            "path": page["path"],
            "title": page["title"],
            "content_status": page.get("content_status"),
            "markdown": page["markdown"],
        }

    def _tool_search(self, args: dict[str, Any], store: RunStore, principal: Principal) -> dict[str, Any]:
        kb_id = _require_str(args, "knowledge_base_id", max_len=64)
        query = _require_str(args, "query", max_len=200)
        limit = _optional_int(args, "limit", default=20, minimum=1, maximum=100)
        offset = _optional_int(args, "offset", default=0, minimum=0)
        assert limit is not None and offset is not None

        _, published_kb, _, snapshot = self._load_published_kb(kb_id, store, principal)
        try:
            return search_snapshot(
                published_kb,
                self.settings.workspace_root,
                snapshot,
                query=query,
                limit=limit,
                offset=offset,
            )
        except SearchError as error:
            raise McpError(error.code, str(error)) from error

    def _tool_graph(self, args: dict[str, Any], store: RunStore, principal: Principal) -> dict[str, Any]:
        kb_id = _require_str(args, "knowledge_base_id", max_len=64)
        page_id = _optional_str(args, "page_id", max_len=128)
        direction = _optional_str(args, "direction", max_len=16) or "both"
        depth = _optional_int(args, "depth", default=1, minimum=1, maximum=2)
        limit = _optional_int(args, "limit", default=100, minimum=1, maximum=200)
        assert depth is not None and limit is not None

        _, published_kb, _, snapshot = self._load_published_kb(kb_id, store, principal)
        try:
            return build_graph(
                published_kb,
                snapshot,
                page_id=page_id,
                direction=direction,
                depth=depth,
                limit=limit,
            )
        except GraphError as error:
            raise McpError(error.code, str(error)) from error

    def _tool_code_intel(self, args: dict[str, Any], store: RunStore, principal: Principal) -> dict[str, Any]:
        kb_id = _require_str(args, "knowledge_base_id", max_len=64)
        source_id = _require_str(args, "source_id", max_len=64)
        op = _require_str(args, "op", max_len=32)
        revision = _optional_str(args, "revision", max_len=128)

        query_payload: dict[str, Any] = {"source_id": source_id, "op": op}
        for key in ("query", "symbol_id", "direction", "changed_files", "max_depth", "limit"):
            if key in args and args[key] is not None:
                query_payload[key] = args[key]
        try:
            batch = CodeIntelBatch.model_validate({"status": "code_intel", "queries": [query_payload]})
        except ValidationError as error:
            raise McpError("INVALID_PARAMS", f"code_intel 参数无效：{error.errors()[0]['msg']}") from error

        configured, _, _, _ = self._load_published_kb(kb_id, store, principal)
        with self._pinned_raw_source(
            configured, source_id, store, principal, revision=revision,
        ) as (raw_catalog, _source_catalog):
            try:
                results = execute_code_intel_batch(
                    raw_catalog,
                    store.database_path.parent,
                    kb_id,
                    batch,
                    allowed_source_ids={source_id},
                )
            except CodeIntelError as error:
                raise McpError("CODE_INTEL_ERROR", str(error)) from error
        return {
            "knowledge_base_id": kb_id,
            **results[0],
        }

    def _tool_read_raw_evidence(self, args: dict[str, Any], store: RunStore, principal: Principal) -> dict[str, Any]:
        kb_id = _require_str(args, "knowledge_base_id", max_len=64)
        source_id = _require_str(args, "source_id", max_len=64)
        rel_path = _validate_safe_rel_path(_require_str(args, "path", max_len=1024), "path")
        line_start = _optional_int(args, "line_start", default=None, minimum=1)
        line_end = _optional_int(args, "line_end", default=None, minimum=1)
        locator = _optional_str(args, "locator", max_len=512)
        revision = _optional_str(args, "revision", max_len=128)

        configured, _, _, _ = self._load_published_kb(kb_id, store, principal)
        with self._pinned_raw_source(
            configured, source_id, store, principal, revision=revision,
        ) as (_raw_catalog, source_catalog):
            entry = source_catalog.files.get(rel_path)
            if entry is None:
                raise McpError("RAW_FILE_NOT_FOUND", f"文件不在固定 Raw Catalog 中：{source_id}/{rel_path}")
            if Path(rel_path).suffix.lower() in UNSUPPORTED_DOCUMENT_EXTENSIONS:
                raise McpError("UNSUPPORTED_DOCUMENT", f"暂不支持读取 .doc 或 .pdf 文档：{rel_path}")
            if entry.size > MAX_MATERIALIZED_FILE_BYTES:
                raise McpError("FILE_TOO_LARGE", f"文件超过单文件读取上限：{rel_path}")

            try:
                raw_bytes, raw_sha256 = _read_catalogued_source_bytes(
                    source_catalog, rel_path, entry, None,
                )
            except RawSnapshotError as error:
                raise McpError("RAW_READ_ERROR", str(error)) from error

            if _is_document_path(rel_path):
                if line_start is not None or line_end is not None:
                    raise McpError("INVALID_PARAMS", "DOCX 文档证据必须使用 locator，不接受 line_start/line_end")
                try:
                    parsed = parse_document_bytes(raw_bytes, rel_path)
                except DocumentParserError as error:
                    raise McpError("DOCUMENT_PARSE_ERROR", str(error)) from error
                blocks = parsed.get("blocks", [])
                if locator is not None:
                    matched = [
                        blk for blk in blocks
                        if isinstance(blk, dict) and blk.get("locator") == locator
                    ]
                    if len(matched) != 1:
                        raise McpError("LOCATOR_NOT_FOUND", f"文档 Locator 不存在或不唯一：{rel_path}#{locator}")
                    block = matched[0]
                    block_text = str(block.get("text") or "")
                    truncated = False
                    if len(block_text.encode("utf-8")) > _MAX_EVIDENCE_BYTES:
                        block_text = block_text[:8000]
                        truncated = True
                    return {
                        "knowledge_base_id": kb_id,
                        "source_id": source_id,
                        "adapter": source_catalog.adapter,
                        "revision": source_catalog.revision,
                        "path": rel_path,
                        "content_type": "document",
                        "file_sha256": raw_sha256,
                        "parser_version": parsed.get("parser_version"),
                        "locator": locator,
                        "block_kind": block.get("kind"),
                        "text": block_text,
                        "truncated": truncated,
                        "evidence_locator": f"document.block({_locator_path(rel_path)}#{locator})",
                    }
                preview_blocks = []
                total_bytes = 0
                truncated = len(blocks) > _MAX_DOC_BLOCKS_PREVIEW
                for blk in blocks[:_MAX_DOC_BLOCKS_PREVIEW]:
                    if not isinstance(blk, dict):
                        continue
                    text = str(blk.get("text") or "")[:2000]
                    size = len(text.encode("utf-8"))
                    if total_bytes + size > _MAX_EVIDENCE_BYTES:
                        truncated = True
                        break
                    preview_blocks.append({
                        "locator": blk.get("locator"),
                        "kind": blk.get("kind"),
                        "text": text,
                    })
                    total_bytes += size
                return {
                    "knowledge_base_id": kb_id,
                    "source_id": source_id,
                    "adapter": source_catalog.adapter,
                    "revision": source_catalog.revision,
                    "path": rel_path,
                    "content_type": "document",
                    "file_sha256": raw_sha256,
                    "parser_version": parsed.get("parser_version"),
                    "total_blocks": len(blocks),
                    "returned_blocks": len(preview_blocks),
                    "truncated": truncated,
                    "blocks": preview_blocks,
                }

            if locator is not None:
                raise McpError("INVALID_PARAMS", "普通文本文件不能使用文档 locator，请使用 line_start/line_end")
            try:
                text = raw_bytes.decode("utf-8-sig")
            except UnicodeDecodeError as error:
                raise McpError("BINARY_OR_NON_UTF8", f"文件不是有效的 UTF-8 文本：{rel_path}") from error
            if "\x00" in text:
                raise McpError("BINARY_OR_NON_UTF8", f"文件包含二进制 NUL 字节：{rel_path}")

            lines = text.splitlines()
            line_count = len(lines)
            if line_count == 0:
                if line_start is not None or line_end is not None:
                    raise McpError("LINE_OUT_OF_RANGE", f"空文件无可读行号：{rel_path}")
                return {
                    "knowledge_base_id": kb_id,
                    "source_id": source_id,
                    "adapter": source_catalog.adapter,
                    "revision": source_catalog.revision,
                    "path": rel_path,
                    "content_type": "text",
                    "file_sha256": raw_sha256,
                    "line_count": 0,
                    "line_start": None,
                    "line_end": None,
                    "truncated": False,
                    "lines": [],
                    "numbered_excerpt": "",
                    # No line can be cited; never emit an unsupported `{adapter}.file(...)` Locator.
                    "evidence_locator": None,
                }

            start = line_start if line_start is not None else 1
            if line_end is not None:
                end = line_end
            else:
                end = min(line_count, start + _MAX_EVIDENCE_LINES - 1)
            if end < start:
                raise McpError("INVALID_PARAMS", "line_end 不能小于 line_start")
            if start > line_count or end > line_count:
                raise McpError(
                    "LINE_OUT_OF_RANGE",
                    f"请求行号 {start}-{end} 超出文件总行数 {line_count}：{rel_path}",
                )
            if end - start + 1 > _MAX_EVIDENCE_LINES:
                raise McpError(
                    "LINE_RANGE_TOO_LARGE",
                    f"单次最多读取 {_MAX_EVIDENCE_LINES} 行源码证据",
                )

            bounded_lines: list[str] = []
            numbered: list[str] = []
            total_bytes = 0
            truncated = False
            for idx, line in enumerate(lines[start - 1:end], start=start):
                clipped = line[:2000]
                if len(clipped) != len(line):
                    truncated = True
                encoded = len(clipped.encode("utf-8"))
                if total_bytes + encoded > _MAX_EVIDENCE_BYTES:
                    truncated = True
                    break
                bounded_lines.append(clipped)
                numbered.append(f"{idx}: {clipped}")
                total_bytes += encoded
            actual_end = start + len(bounded_lines) - 1 if bounded_lines else start
            return {
                "knowledge_base_id": kb_id,
                "source_id": source_id,
                "adapter": source_catalog.adapter,
                "revision": source_catalog.revision,
                "path": rel_path,
                "content_type": "text",
                "file_sha256": raw_sha256,
                "line_count": line_count,
                "line_start": start,
                "line_end": actual_end,
                "truncated": truncated,
                "lines": bounded_lines,
                "numbered_excerpt": "\n".join(numbered),
                "evidence_locator": f"{source_catalog.adapter}.line_range({_locator_path(rel_path)}#L{start}-L{actual_end})",
            }

    def _tool_raw_impact(self, args: dict[str, Any], store: RunStore, principal: Principal) -> dict[str, Any]:
        kb_id = _require_str(args, "knowledge_base_id", max_len=64)
        _, published_kb, head, _ = self._load_published_kb(kb_id, store, principal)
        acl = AuthorizationStore(store)
        try:
            acl.require_kb_permission(principal, kb_id, "kb.produce")
        except AuthorizationDenied as error:
            raise McpError("PERMISSION_DENIED", str(error)) from error
        for source_id in sorted(set(head["dependency_manifest"].get("raw_source_ids", []))):
            try:
                acl.require_raw_read(principal, kb_id, source_id)
            except AuthorizationDenied as error:
                raise McpError("RAW_ACCESS_DENIED", f"缺少 Raw Source 读取授权：{source_id}") from error
        try:
            return analyze_raw_revision_impact(
                published_kb,
                self.settings.workspace_root,
                store,
                head,
            )
        except (SourceImpactError, SnapshotError) as error:
            raise McpError(error.code, str(error)) from error

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        if name not in _TOOL_NAMES:
            raise McpError("UNKNOWN_TOOL", f"未知 MCP 工具：{name}")
        args = arguments if arguments is not None else {}
        if not isinstance(args, dict):
            raise McpError("INVALID_PARAMS", "tools/call arguments 必须是 JSON 对象")

        try:
            store = self._open_store()
            principal = self._resolve_principal(store)
        except (OSError, sqlite3.Error, RunStoreError) as error:
            raise McpError("STORE_UNAVAILABLE", "Engineer Wiki 状态库暂不可用") from error

        handlers = {
            "wiki_list_kbs": self._tool_list_kbs,
            "wiki_list_pages": self._tool_list_pages,
            "wiki_read_page": self._tool_read_page,
            "wiki_search": self._tool_search,
            "wiki_graph": self._tool_graph,
            "wiki_code_intel": self._tool_code_intel,
            "wiki_read_raw_evidence": self._tool_read_raw_evidence,
            "wiki_raw_impact": self._tool_raw_impact,
        }
        try:
            return handlers[name](args, store, principal)
        except McpError:
            raise
        except (OSError, sqlite3.Error, RunStoreError) as error:
            raise McpError("BACKEND_UNAVAILABLE", "底层读取服务暂不可用") from error

    # ---- JSON-RPC 2.0 dispatch ----

    @staticmethod
    def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def handle_message(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return self._jsonrpc_error(None, -32600, "Invalid Request")
        method = message.get("method")
        if not isinstance(method, str) or not method:
            return self._jsonrpc_error(message.get("id"), -32600, "Invalid Request")
        has_id = "id" in message
        req_id = message.get("id")
        params = message.get("params")
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            return self._jsonrpc_error(req_id, -32602, "Invalid params") if has_id else None

        # Notifications do not receive a JSON-RPC response.
        if not has_id or method.startswith("notifications/"):
            return None

        if method == "initialize":
            client_version = params.get("protocolVersion")
            negotiated = (
                client_version
                if isinstance(client_version, str) and client_version in SUPPORTED_PROTOCOL_VERSIONS
                else SUPPORTED_PROTOCOL_VERSIONS[0]
            )
            return self._jsonrpc_result(req_id, {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    "Read-only Engineer Wiki MCP server. All Wiki reads are served strictly from "
                    "Published Snapshots under live Principal ACL enforcement. Raw source code-intel "
                    "and evidence reads require raw.read and always read revision-pinned artifacts."
                ),
            })

        if method == "ping":
            return self._jsonrpc_result(req_id, {})

        if method == "tools/list":
            return self._jsonrpc_result(req_id, {"tools": TOOL_DEFINITIONS})

        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                return self._jsonrpc_error(req_id, -32602, "tools/call requires non-empty string 'name'")
            arguments = params.get("arguments")
            try:
                payload = self.call_tool(tool_name, arguments)
                return self._jsonrpc_result(req_id, {
                    "content": [{
                        "type": "text",
                        "text": json.dumps(payload, ensure_ascii=False, indent=2),
                    }],
                    "isError": False,
                })
            except McpError as error:
                return self._jsonrpc_result(req_id, {
                    "content": [{
                        "type": "text",
                        "text": json.dumps(
                            {"error": {"code": error.code, "message": error.message}},
                            ensure_ascii=False,
                            indent=2,
                        ),
                    }],
                    "isError": True,
                })

        return self._jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    def serve_stdio(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
        in_stream = stdin if stdin is not None else sys.stdin
        out_stream = stdout if stdout is not None else sys.stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                response = self._jsonrpc_error(None, -32700, "Parse error")
            else:
                response = self.handle_message(message)
            if response is not None:
                out_stream.write(json.dumps(response, ensure_ascii=False) + "\n")
                out_stream.flush()
        return 0


def _resolve_settings(config_arg: str | None) -> Settings:
    raw = (config_arg or "").strip() or os.environ.get(ENV_MCP_CONFIG, "").strip()
    if raw:
        return Settings.from_config_path(Path(raw))
    return Settings.from_project()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.WARNING,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    parser = argparse.ArgumentParser(
        description="Read-only Engineer Wiki MCP server (JSON-RPC 2.0 over stdio)",
    )
    parser.add_argument(
        "--principal",
        default=None,
        help=f"启用的本地用户名（也可通过环境变量 {ENV_MCP_PRINCIPAL} 指定）",
    )
    parser.add_argument(
        "--config",
        default=None,
        help=f"可选 config.yaml 路径（也可通过环境变量 {ENV_MCP_CONFIG} 指定；默认使用项目根目录配置）",
    )
    args = parser.parse_args(argv)
    principal = (args.principal or "").strip() or os.environ.get(ENV_MCP_PRINCIPAL, "").strip()
    if not principal:
        parser.error(
            f"必须通过 --principal 或环境变量 {ENV_MCP_PRINCIPAL} 指定启用的本地账号用户名"
        )
    settings = _resolve_settings(args.config)
    server = EngineerWikiMcpServer(settings, principal)
    # Ensure UTF-8 stdio on Windows so Chinese Wiki titles/content never garble.
    if hasattr(sys.stdin, "reconfigure"):
        try:
            sys.stdin.reconfigure(encoding="utf-8")
        except OSError:
            pass
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except OSError:
            pass
    return server.serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
