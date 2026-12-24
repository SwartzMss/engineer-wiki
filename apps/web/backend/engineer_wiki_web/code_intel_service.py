"""Revision-pinned, cached Code Intelligence service for Web Workers and Source Impact.

Strictly preserves Engineer Wiki's security and provenance boundaries:
- Reads ONLY authorized files from an already-pinned RawCatalog via
  `_read_catalogued_source_bytes` (Git commits via `git cat-file blob`,
  Filesystem sources via verified stat/SHA-256). Never reads unpinned
  working trees or unauthorized paths.
- Persists rebuildable SQLite Code Graph caches under
  `<workspace>/runtime/state/code-intel/<kb_id>/<key>.sqlite3`, completely
  separate from RunStore v15.
- Exposes read-only symbol / call-graph / concept navigation results to ACP
  agents; results are navigation aids only and NEVER replace `need_files`
  materialization for verified source Evidence.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
import tempfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .deepquery_snapshot import (
    RawCatalog,
    RawSourceCatalog,
    RawSnapshotError,
    _read_catalogued_source_bytes,
)
from .paths import is_mount_point
from .production_artifacts import _source_catalog_digest

try:
    from engineer_wiki_code_intel import (
        SUPPORTED_EXTENSIONS as CODE_INTEL_SUPPORTED_EXTENSIONS,
        CodeGraphStore,
        CodeInvestigationSession,
        SourceRevision,
        analyze_changed_files_impact,
        discover_concepts,
        extract_code_graph_from_blobs,
    )
    _CODE_INTEL_IMPORT_ERROR: Exception | None = None
except ImportError as error:
    _CODE_INTEL_IMPORT_ERROR = error
    CODE_INTEL_SUPPORTED_EXTENSIONS = frozenset()
    CodeGraphStore = None  # type: ignore[assignment]
    CodeInvestigationSession = None  # type: ignore[assignment]
    SourceRevision = None  # type: ignore[assignment]
    analyze_changed_files_impact = None  # type: ignore[assignment]
    discover_concepts = None  # type: ignore[assignment]
    extract_code_graph_from_blobs = None  # type: ignore[assignment]


MAX_CODE_INTEL_ROUNDS = 6
MAX_CODE_INTEL_QUERIES_PER_TURN = 10
MAX_CODE_INTEL_FILES = 10_000
MAX_CODE_INTEL_FILE_BYTES = 2 * 1024 * 1024
MAX_CODE_INTEL_TOTAL_BYTES = 64 * 1024 * 1024
_SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_KB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_CACHE_VERSION = "code-intel-v1"


class CodeIntelError(RuntimeError):
    """Safe operator/worker error for Code Intelligence indexing or querying."""


def code_intel_available() -> bool:
    return _CODE_INTEL_IMPORT_ERROR is None


def _validate_safe_rel_path(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise ValueError("changed_files 路径无效")
    if "\x00" in value or "\\" in value:
        raise ValueError("changed_files 必须使用 POSIX 相对路径")
    path = PurePosixPath(value)
    win = PureWindowsPath(value)
    if (
        path.is_absolute()
        or win.is_absolute()
        or bool(win.drive)
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise ValueError("changed_files 路径包含不安全片段")
    return path.as_posix()


class CodeIntelQueryItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(min_length=1, max_length=128)
    op: Literal[
        "find_symbol",
        "get_callers",
        "get_callees",
        "trace",
        "impact",
        "list_concepts",
    ]
    query: str | None = Field(default=None, max_length=256)
    symbol_id: str | None = Field(default=None, max_length=512)
    direction: Literal["callees", "callers"] = "callees"
    changed_files: list[str] = Field(default_factory=list, max_length=100)
    max_depth: int = Field(default=3, ge=1, le=6)
    limit: int = Field(default=20, ge=1, le=50)

    @field_validator("source_id")
    @classmethod
    def check_source_id(cls, value: str) -> str:
        if not _SOURCE_ID_RE.fullmatch(value):
            raise ValueError("source_id 格式无效")
        return value

    @field_validator("changed_files")
    @classmethod
    def check_changed_files(cls, values: list[str]) -> list[str]:
        return [_validate_safe_rel_path(item) for item in values]

    @model_validator(mode="after")
    def check_op_fields(self) -> "CodeIntelQueryItem":
        if self.op == "find_symbol":
            if not self.query or not self.query.strip():
                raise ValueError("find_symbol 需要非空 query")
        elif self.op in {"get_callers", "get_callees", "trace"}:
            if not self.symbol_id or not self.symbol_id.strip():
                raise ValueError(f"{self.op} 需要非空 symbol_id")
        elif self.op == "impact":
            if not self.changed_files:
                raise ValueError("impact 需要至少一个 changed_files 相对路径")
        return self


class CodeIntelBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["code_intel"]
    queries: list[CodeIntelQueryItem] = Field(
        min_length=1, max_length=MAX_CODE_INTEL_QUERIES_PER_TURN
    )


def _safe_cache_dir(state_dir: Path, knowledge_base_id: str) -> Path:
    if not _KB_ID_RE.fullmatch(knowledge_base_id):
        raise CodeIntelError("Knowledge Base ID 无效，拒绝访问 Code Intel 缓存")
    resolved_state = state_dir.resolve(strict=True)
    parent = resolved_state / "code-intel"
    parent.mkdir(mode=0o700, exist_ok=True)
    parent_info = parent.lstat()
    if (
        stat.S_ISLNK(parent_info.st_mode)
        or not stat.S_ISDIR(parent_info.st_mode)
        or is_mount_point(parent)
        or parent.resolve(strict=True) != parent
    ):
        raise CodeIntelError("Code Intel 缓存根目录不安全")
    kb_dir = parent / knowledge_base_id
    kb_dir.mkdir(mode=0o700, exist_ok=True)
    kb_info = kb_dir.lstat()
    if (
        stat.S_ISLNK(kb_info.st_mode)
        or not stat.S_ISDIR(kb_info.st_mode)
        or is_mount_point(kb_dir)
        or kb_dir.resolve(strict=True) != kb_dir
    ):
        raise CodeIntelError("Knowledge Base Code Intel 缓存目录不安全")
    return kb_dir


def _cache_key(source: RawSourceCatalog) -> str:
    catalog_digest = _source_catalog_digest(source)
    payload = f"{_CACHE_VERSION}\0{source.source_id}\0{source.adapter}\0{source.revision}\0{catalog_digest}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _try_open_valid_cache(db_path: Path, source: RawSourceCatalog) -> tuple[Any, dict[str, Any]] | None:
    if not db_path.is_file() or db_path.is_symlink():
        return None
    try:
        store = CodeGraphStore(db_path)
        meta = store.metadata()
        if (
            meta.source_id == source.source_id
            and meta.adapter == source.adapter
            and meta.revision == source.revision
        ):
            stats = store.stats()
            stats["cache_hit"] = True
            return store, stats
    except (OSError, sqlite3.Error, KeyError, ValueError):
        return None
    return None


def load_or_build_code_graph(
    state_dir: Path,
    knowledge_base_id: str,
    source: RawSourceCatalog,
    *,
    checkpoint: Callable[[], None] | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Return a cached or freshly-built CodeGraphStore pinned to `source.revision`."""
    if not code_intel_available():
        raise CodeIntelError(
            "engineer-wiki-code-intel 未安装；请运行 python apps/web/scripts/install.py"
        )
    if source.adapter not in {"git", "filesystem"}:
        raise CodeIntelError(f"不支持的 Raw Source Adapter：{source.adapter}")

    kb_dir = _safe_cache_dir(state_dir, knowledge_base_id)
    db_path = kb_dir / f"{_cache_key(source)}.sqlite3"
    cached = _try_open_valid_cache(db_path, source)
    if cached is not None:
        return cached

    blobs: list[tuple[str, bytes]] = []
    indexed_bytes = 0
    skipped_unsupported = 0
    skipped_oversized = 0
    skipped_budget = 0
    skipped_unreadable = 0

    for rel_path in sorted(source.files):
        if checkpoint is not None:
            checkpoint()
        entry = source.files[rel_path]
        ext = PurePosixPath(rel_path).suffix.lower()
        if ext not in CODE_INTEL_SUPPORTED_EXTENSIONS:
            skipped_unsupported += 1
            continue
        if entry.size > MAX_CODE_INTEL_FILE_BYTES:
            skipped_oversized += 1
            continue
        if len(blobs) >= MAX_CODE_INTEL_FILES or indexed_bytes + entry.size > MAX_CODE_INTEL_TOTAL_BYTES:
            skipped_budget += 1
            continue
        try:
            raw_bytes, _ = _read_catalogued_source_bytes(source, rel_path, entry, checkpoint)
        except RawSnapshotError:
            skipped_unreadable += 1
            continue
        blobs.append((rel_path, raw_bytes))
        indexed_bytes += len(raw_bytes)

    source_rev = SourceRevision(
        source_id=source.source_id,
        adapter=source.adapter,  # type: ignore[arg-type]
        revision=source.revision,
        root_path="",
        is_dirty=False,
    )
    try:
        snapshot = extract_code_graph_from_blobs(source_rev, blobs)
        concepts = discover_concepts(snapshot)

        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-ci-", suffix=".sqlite3", dir=str(kb_dir))
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            tmp_store = CodeGraphStore(tmp_path)
            stats = tmp_store.write_snapshot(snapshot, concepts)
            try:
                os.replace(tmp_path, db_path)
            except OSError:
                # Another concurrent reader/worker may have published the identical immutable cache.
                existing = _try_open_valid_cache(db_path, source)
                if existing is not None:
                    return existing
                raise
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

        store = CodeGraphStore(db_path)
        stats = store.stats()
    except CodeIntelError:
        raise
    except (sqlite3.Error, OSError, ValueError) as error:
        raise CodeIntelError(f"构建或读取代码图谱索引失败：{error}") from error
    stats.update({
        "cache_hit": False,
        "skipped_unsupported_files": skipped_unsupported,
        "skipped_oversized_files": skipped_oversized,
        "skipped_budget_files": skipped_budget,
        "skipped_unreadable_files": skipped_unreadable,
    })
    return store, stats


def execute_code_intel_batch(
    raw_catalog: RawCatalog,
    state_dir: Path,
    knowledge_base_id: str,
    batch: CodeIntelBatch,
    *,
    allowed_source_ids: set[str] | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> list[dict[str, Any]]:
    """Execute validated read-only code intelligence queries on a pinned RawCatalog."""
    if not code_intel_available():
        raise CodeIntelError("Code Intelligence 引擎当前不可用")

    loaded_stores: dict[str, tuple[Any, dict[str, Any]]] = {}
    results: list[dict[str, Any]] = []

    for item in batch.queries:
        if checkpoint is not None:
            checkpoint()
        if allowed_source_ids is not None and item.source_id not in allowed_source_ids:
            raise CodeIntelError(f"请求查询未授权的 Raw Source：{item.source_id}")
        source = raw_catalog.sources.get(item.source_id)
        if source is None:
            raise CodeIntelError(f"Raw Source 不在本轮固定目录中：{item.source_id}")

        if item.source_id not in loaded_stores:
            loaded_stores[item.source_id] = load_or_build_code_graph(
                state_dir, knowledge_base_id, source, checkpoint=checkpoint,
            )
        store, stats = loaded_stores[item.source_id]
        session = CodeInvestigationSession(store)

        if item.op == "find_symbol":
            payload: Any = session.find_symbol(item.query or "", limit=item.limit)
        elif item.op == "get_callers":
            payload = session.get_callers(item.symbol_id or "", limit=item.limit)
        elif item.op == "get_callees":
            payload = session.get_callees(
                item.symbol_id or "", include_unresolved=True, limit=item.limit,
            )
        elif item.op == "trace":
            payload = session.trace_call_chain(
                item.symbol_id or "",
                direction=item.direction,
                max_depth=item.max_depth,
                max_nodes=min(item.limit * 2, 60),
            )
        elif item.op == "impact":
            payload = analyze_changed_files_impact(
                store,
                item.changed_files,
                wiki_root=None,
                max_propagation_depth=min(item.max_depth, 4),
            )
        else:  # list_concepts
            payload = session.list_concepts()[: item.limit]

        results.append({
            "source_id": source.source_id,
            "revision": source.revision,
            "op": item.op,
            "index_stats": {
                "files": stats.get("files", 0),
                "symbols": stats.get("symbols", 0),
                "call_edges_resolved": stats.get("call_edges_resolved", 0),
                "call_edges_unresolved": max(
                    0,
                    stats.get("call_edges_total", 0) - stats.get("call_edges_resolved", 0),
                ),
                "concepts": stats.get("concepts", 0),
                "cache_hit": bool(stats.get("cache_hit", False)),
            },
            "result": payload,
            "note": (
                "代码图谱仅提供本轮固定 Revision 下的符号与调用链导航，不是最终已验证 Evidence；"
                "引用具体源码或写入 Wiki 前仍必须通过 need_files 按需物化并阅读原文件。"
            ),
        })
    return results


def analyze_source_code_intel_impact(
    state_dir: Path,
    knowledge_base_id: str,
    current_source: RawSourceCatalog,
    changed_paths: list[str],
    *,
    max_propagation_depth: int = 3,
) -> dict[str, Any]:
    """Compute conservative call-graph / import propagation for changed files of a pinned source."""
    if not code_intel_available():
        return {
            "status": "unavailable",
            "reason": "engineer-wiki-code-intel 未安装。",
            "propagated_files": {},
            "directly_affected_symbol_count": 0,
            "propagated_caller_count": 0,
            "affected_concepts": [],
            "unindexed_or_unknown_files": sorted(set(changed_paths)),
        }
    if not changed_paths:
        return {
            "status": "skipped_no_changed_files",
            "reason": "当前无已识别变更文件。",
            "propagated_files": {},
            "directly_affected_symbol_count": 0,
            "propagated_caller_count": 0,
            "affected_concepts": [],
            "unindexed_or_unknown_files": [],
        }

    store, stats = load_or_build_code_graph(state_dir, knowledge_base_id, current_source)
    impact = analyze_changed_files_impact(
        store,
        changed_paths,
        wiki_root=None,
        max_propagation_depth=max_propagation_depth,
    )

    changed_set = set(impact["changed_files"])
    propagated_files: dict[str, list[dict[str, Any]]] = {}

    # 1. Propagated callers (transitive call graph)
    for caller in impact["propagated_callers"]:
        fpath = caller["file_path"]
        if fpath in changed_set:
            continue
        propagated_files.setdefault(fpath, []).append({
            "kind": "caller",
            "symbol_id": caller["symbol_id"],
            "name": caller["name"],
            "distance": caller["distance"],
            "call_site_locator": caller["call_site_locator"],
        })

    # 2. Direct file-level importers of changed files (even if call expression was dynamic/unresolved)
    for changed in impact["changed_files"]:
        deps = store.get_file_dependencies(changed)
        for imp in deps.get("imported_by", []):
            src_file = imp["source_file"]
            if src_file in changed_set:
                continue
            existing_entries = propagated_files.setdefault(src_file, [])
            if not any(
                e.get("kind") == "importer" and e.get("target_file") == changed
                for e in existing_entries
            ):
                existing_entries.append({
                    "kind": "importer",
                    "target_file": changed,
                    "import_expr": imp.get("import_expr"),
                    "distance": 1,
                    "call_site_locator": imp.get("locator"),
                })

    return {
        "status": "analyzed",
        "revision": current_source.revision,
        "index_stats": {
            "files": stats.get("files", 0),
            "symbols": stats.get("symbols", 0),
            "call_edges_resolved": stats.get("call_edges_resolved", 0),
            "call_edges_unresolved": stats.get("call_edges_unresolved", 0),
            "cache_hit": bool(stats.get("cache_hit", False)),
        },
        "propagated_files": propagated_files,
        "directly_affected_symbol_count": len(impact["directly_affected_symbols"]),
        "propagated_caller_count": len(impact["propagated_callers"]),
        "affected_concepts": [
            {
                "concept_id": c["concept_id"],
                "name": c["name"],
                "status": c["status"],
                "matched_files": c["matched_files"],
            }
            for c in impact["affected_concepts"][:20]
        ],
        "unindexed_or_unknown_files": impact["unindexed_or_unknown_files"],
    }
