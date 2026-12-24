"""Deterministic Web-side Knowledge Base initialization (`wiki-init` parity).

Provides read-only preflight discovery (`init-preview`) and one-click cold-start
initialization (`init`) for Knowledge Bases already whitelisted in `config.yaml`:
- Never discovers or mutates arbitrary disk paths outside `config.yaml`.
- Never reads unauthorized Raw Sources (enforces `raw.read` before opening Git/FS).
- Never overwrites existing user-edited Wiki pages on disk: `scaffold` mode builds
  a deterministic, Lint-PASS starter `index.md` in an isolated Artifact staging
  directory and freezes Snapshot #1 via `SnapshotService.import_initial`.
- Preserves existing Markdown directories cleanly via `mode="existing"`.
"""
from __future__ import annotations

import json
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .agent_runtime import default_runtime_id
from .authorization import AuthorizationStore, Principal
from .code_intel_service import CODE_INTEL_SUPPORTED_EXTENSIONS, code_intel_available
from .deepquery_snapshot import (
    PARSER_VERSION,
    UNSUPPORTED_DOCUMENT_EXTENSIONS,
    RawSnapshotError,
    _is_document_path,
    build_raw_catalog,
    cleanup_raw_snapshot,
)
from .models import KnowledgeBase
from .run_store import RunStore
from .skill_discovery import discover_skill
from .snapshot_service import InitialImportRequest, SnapshotError, SnapshotService

_MAX_PREVIEW_EXISTING_FILES = 500
_MAX_UNSUPPORTED_SAMPLES = 5


class KnowledgeBaseInitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    contract_version: Literal["1"] = "1"
    idempotency_key: str = Field(
        min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$",
    )
    mode: Literal["scaffold", "existing"] = "scaffold"
    reason: str = Field(default="Web 控制台初始化知识库", min_length=1, max_length=1000)
    selected_source_ids: list[str] | None = None
    file_classifications: dict[str, list[str]] = Field(default_factory=dict)
    ignore_existing: bool = False

    @field_validator("reason")
    @classmethod
    def check_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("初始化原因不能为空")
        return value.strip()


def _require_import_actor(
    acl: AuthorizationStore,
    actor: Principal,
    knowledge_base_id: str,
) -> None:
    if not actor.is_system_admin and not acl.has_kb_permission(
        actor, knowledge_base_id, "kb.import"
    ):
        raise SnapshotError("缺少知识库初始化/导入权限。", "PERMISSION_DENIED", 403)


def _inspect_existing_wiki(
    snapshot_service: SnapshotService,
    knowledge_base: KnowledgeBase,
) -> dict[str, Any]:
    try:
        source_root = snapshot_service.resolve_import_source(knowledge_base)
    except SnapshotError as error:
        if error.code == "IMPORT_SOURCE_UNAVAILABLE":
            return {
                "directory_exists": False,
                "markdown_count": 0,
                "total_file_count": 0,
                "files": [],
                "truncated": False,
                "error": None,
            }
        return {
            "directory_exists": False,
            "markdown_count": 0,
            "total_file_count": 0,
            "files": [],
            "truncated": False,
            "error": str(error),
        }

    try:
        _, inventory, _, _, _ = snapshot_service._inventory(source_root)
    except SnapshotError as error:
        return {
            "directory_exists": True,
            "markdown_count": 0,
            "total_file_count": 0,
            "files": [],
            "truncated": False,
            "error": str(error),
        }

    all_paths = sorted(inventory)
    md_count = sum(1 for path in all_paths if path.lower().endswith(".md"))
    return {
        "directory_exists": True,
        "markdown_count": md_count,
        "total_file_count": len(all_paths),
        "files": all_paths[:_MAX_PREVIEW_EXISTING_FILES],
        "truncated": len(all_paths) > _MAX_PREVIEW_EXISTING_FILES,
        "error": None,
    }


def _discover_single_raw_source(
    knowledge_base: KnowledgeBase,
    source,
    workspace_root: Path,
) -> dict[str, Any]:
    single_kb = knowledge_base.model_copy(update={"raw_sources": [source]})
    raw_catalog = None
    with tempfile.TemporaryDirectory(prefix="engineer-wiki-init-discover-") as temp_dir:
        try:
            raw_catalog = build_raw_catalog(
                single_kb,
                workspace_root,
                Path(temp_dir) / "catalog",
            )
            captured = raw_catalog.sources[source.id]
            docx_count = 0
            code_intel_count = 0
            unsupported_buckets: dict[str, list[str]] = {}

            for rel_path in sorted(captured.files):
                suffix = Path(rel_path).suffix.lower()
                if _is_document_path(rel_path):
                    docx_count += 1
                if suffix in CODE_INTEL_SUPPORTED_EXTENSIONS:
                    code_intel_count += 1
                if suffix in UNSUPPORTED_DOCUMENT_EXTENSIONS:
                    unsupported_buckets.setdefault(suffix, []).append(rel_path)

            unsupported_formats = [
                {
                    "extension": ext,
                    "count": len(paths),
                    "sample_paths": paths[:_MAX_UNSUPPORTED_SAMPLES],
                }
                for ext, paths in sorted(unsupported_buckets.items())
            ]
            return {
                "id": captured.source_id,
                "adapter": captured.adapter,
                "ref": source.ref,
                "status": "ready",
                "has_raw_read": True,
                "revision": captured.revision,
                "requested_ref": captured.requested_ref if captured.adapter == "git" else None,
                "ref_resolution": captured.ref_resolution if captured.adapter == "git" else None,
                "file_count": captured.file_count,
                "total_bytes": captured.total_bytes,
                "docx_count": docx_count,
                "code_intel_file_count": code_intel_count,
                "unsupported_formats": unsupported_formats,
                "message": "来源已就绪，已轻量固定当前版本。",
            }
        except RawSnapshotError as error:
            return {
                "id": source.id,
                "adapter": source.adapter,
                "ref": source.ref,
                "status": "error",
                "has_raw_read": True,
                "revision": None,
                "requested_ref": source.ref if source.adapter == "git" else None,
                "ref_resolution": None,
                "file_count": 0,
                "total_bytes": 0,
                "docx_count": 0,
                "code_intel_file_count": 0,
                "unsupported_formats": [],
                "message": str(error),
            }
        finally:
            if raw_catalog is not None:
                try:
                    cleanup_raw_snapshot(raw_catalog.root)
                except Exception:
                    pass


def _render_scaffold_index_markdown(
    knowledge_base: KnowledgeBase,
    pinned_sources: list[dict[str, Any]],
) -> str:
    """Build deterministic, Lint-PASS starter index.md without timestamps or host paths."""
    title = knowledge_base.display_name.replace("\r", " ").replace("\n", " ").strip()
    lines = [
        f"# {title}",
        "",
        "本知识库已通过 Web Init 完成冷启动初始化，当前仅登记授权来源清单与基线入口，尚未执行首次知识摄取（Ingest）。",
        "",
    ]

    if pinned_sources:
        lines.extend([
            "## 已接入的授权来源",
            "",
            "| Source ID | Adapter | 固定 Revision | 文件数 |",
            "| --- | --- | --- | --- |",
        ])
        for item in sorted(pinned_sources, key=lambda entry: entry["id"]):
            rev_display = str(item["revision"] or "")
            if len(rev_display) > 40:
                rev_display = rev_display[:20] + "…"
            lines.append(
                f"| `{item['id']}` | `{item['adapter']}` | `{rev_display}` | {item['file_count']} |"
            )
        lines.append("")

        unsupported_rows: list[str] = []
        for item in sorted(pinned_sources, key=lambda entry: entry["id"]):
            for fmt in item.get("unsupported_formats", []):
                samples = "、".join(f"`{p}`" for p in fmt.get("sample_paths", [])[:3])
                unsupported_rows.append(
                    f"- 来源 `{item['id']}` 轻量发现 {fmt['count']} 个暂不支持的 `{fmt['extension']}` 文件"
                    + (f"（代表路径：{samples}）" if samples else "")
                    + "。"
                )
        if unsupported_rows:
            lines.extend([
                "## 暂不支持的格式提醒（轻量发现）",
                "",
                *unsupported_rows,
                "",
            ])
    else:
        lines.extend([
            "## 来源说明",
            "",
            "当前知识库未配置外部 Raw Source，可作为独立工程知识库通过审核与发布流程维护页面。",
            "",
        ])

    lines.extend([
        "## 下一步",
        "",
        "- 前往「知识生产」发起首次 **Ingest**，基于已授权来源生成结构化工程文档。",
        "- 所有后续知识变更均会先冻结为 Candidate，经确定性 Lint、来源核验与审核后再发布为正式版本。",
        "",
    ])
    return "\n".join(lines)


def preview_knowledge_base_init(
    knowledge_base: KnowledgeBase,
    actor: Principal,
    workspace_root: Path,
    store: RunStore,
) -> dict[str, Any]:
    """Perform read-only `wiki-init` preflight discovery for one configured KB."""
    acl = AuthorizationStore(store)
    _require_import_actor(acl, actor, knowledge_base.knowledge_base_id)

    snapshot_service = SnapshotService(store, workspace_root)
    head = snapshot_service.get_head(knowledge_base.knowledge_base_id)
    existing_wiki = _inspect_existing_wiki(snapshot_service, knowledge_base)

    raw_source_reports: list[dict[str, Any]] = []
    missing_raw_read: list[str] = []
    warnings: list[str] = []

    for source in knowledge_base.raw_sources:
        if not acl.has_raw_read(actor, knowledge_base.knowledge_base_id, source.id):
            missing_raw_read.append(source.id)
            raw_source_reports.append({
                "id": source.id,
                "adapter": source.adapter,
                "ref": source.ref,
                "status": "unauthorized",
                "has_raw_read": False,
                "revision": None,
                "requested_ref": source.ref if source.adapter == "git" else None,
                "ref_resolution": None,
                "file_count": 0,
                "total_bytes": 0,
                "docx_count": 0,
                "code_intel_file_count": 0,
                "unsupported_formats": [],
                "message": "当前账号缺少该来源的 raw.read 授权，跳过读取。",
            })
            continue
        report = _discover_single_raw_source(knowledge_base, source, workspace_root)
        raw_source_reports.append(report)
        if report["unsupported_formats"]:
            exts = ", ".join(item["extension"] for item in report["unsupported_formats"])
            warnings.append(
                f"来源 {source.id} 轻量发现暂不支持的格式（{exts}），不会阻断初始化，但不会参与内容解析。"
            )

    can_declassify = acl.has_kb_permission(
        actor, knowledge_base.knowledge_base_id, "kb.declassify"
    )
    has_docx = any(item["docx_count"] > 0 for item in raw_source_reports)
    has_code = any(item["code_intel_file_count"] > 0 for item in raw_source_reports)
    doc_parser_available = PARSER_VERSION != "unavailable"
    ci_available = code_intel_available()
    git_available = bool(shutil.which("git"))
    needs_git = any(source.adapter == "git" for source in knowledge_base.raw_sources)

    if has_docx and not doc_parser_available:
        warnings.append(
            "检测到 .docx 文档但 engineer-wiki-document 未安装，请运行 python apps/web/scripts/install.py。"
        )
    if has_code and not ci_available:
        warnings.append(
            "检测到代码文件但 engineer-wiki-code-intel 未安装，代码图谱加速暂不可用。"
        )
    if needs_git and not git_available:
        warnings.append("配置了 Git 来源但当前环境找不到 git 可执行文件。")

    skills_info = {}
    for skill_name in ("wiki-ingest", "wiki-update", "wiki-query", "wiki-deepquery"):
        found = discover_skill(skill_name)
        skills_info[skill_name] = {
            "status": found["status"],
            "installed": found["installed"],
            "message": found["message"],
        }

    recommended_mode = "existing" if existing_wiki["markdown_count"] > 0 else "scaffold"
    blocking_reasons: list[str] = []
    if head is not None:
        blocking_reasons.append("知识库已完成初始化（Published Head 已存在），后续变更请走知识生产与审核流程。")
    if missing_raw_read:
        blocking_reasons.append(
            "当前账号缺少以下 Raw Source 的 raw.read 授权：" + ", ".join(missing_raw_read)
        )
    error_sources = [item["id"] for item in raw_source_reports if item["status"] == "error"]
    if error_sources:
        blocking_reasons.append(
            "以下 Raw Source 预检失败，请先修复配置或路径：" + ", ".join(error_sources)
        )
    if not knowledge_base.raw_sources and not can_declassify:
        blocking_reasons.append(
            "无 Raw Source 知识库初始化为全员可读（kb_readers）需要 kb.declassify 权限。"
        )

    head_summary = None
    if head is not None:
        head_summary = {
            "current_snapshot_id": head["current_snapshot_id"],
            "status": head["status"],
            "release_sequence": head["release_sequence"],
            "visibility_mode": head["visibility_manifest"].get("visibility_mode"),
        }

    return {
        "knowledge_base_id": knowledge_base.knowledge_base_id,
        "display_name": knowledge_base.display_name,
        "configured_path": knowledge_base.path,
        "initialized": head is not None,
        "head": head_summary,
        "recommended_mode": recommended_mode,
        "can_initialize": len(blocking_reasons) == 0,
        "blocking_reasons": blocking_reasons,
        "permissions": {
            "can_import": True,
            "can_declassify": can_declassify,
            "missing_raw_read_sources": missing_raw_read,
        },
        "existing_wiki": existing_wiki,
        "raw_sources": raw_source_reports,
        "capabilities": {
            "git": {
                "available": git_available,
                "needed": needs_git,
                "message": "Git 可用" if git_available else "未检测到 git 可执行文件",
            },
            "document_parser": {
                "available": doc_parser_available,
                "version": PARSER_VERSION,
                "needed": has_docx,
                "message": "DOCX 解析器已就绪" if doc_parser_available else "DOCX 解析器未安装",
            },
            "code_intel": {
                "available": ci_available,
                "needed": has_code,
                "message": "代码图谱引擎已就绪" if ci_available else "代码图谱引擎未安装",
            },
            "skills": skills_info,
            "default_runtime": default_runtime_id(),
        },
        "warnings": warnings,
    }


def initialize_knowledge_base(
    knowledge_base: KnowledgeBase,
    actor: Principal,
    workspace_root: Path,
    store: RunStore,
    payload: KnowledgeBaseInitRequest,
) -> dict[str, Any]:
    """Execute deterministic Web-side Knowledge Base initialization (`scaffold` or `existing`)."""
    acl = AuthorizationStore(store)
    _require_import_actor(acl, actor, knowledge_base.knowledge_base_id)

    snapshot_service = SnapshotService(store, workspace_root)
    head = snapshot_service.get_head(knowledge_base.knowledge_base_id)
    if head is not None:
        with store._connection() as connection:
            previous_req = connection.execute(
                """SELECT result_json FROM initial_import_requests
                   WHERE knowledge_base_id=? AND idempotency_key=?""",
                (knowledge_base.knowledge_base_id, payload.idempotency_key),
            ).fetchone()
        if previous_req is None:
            raise SnapshotError(
                "知识库已经初始化；后续目录变更必须进入 Candidate / Review 流程，不能覆盖正式 Head。",
                "KB_ALREADY_IMPORTED",
                409,
            )
        if payload.mode == "scaffold":
            # Scaffold mode embeds a fresh generation timestamp, so re-rendering
            # would change the snapshot digest and fail idempotency replay.
            stored = json.loads(previous_req["result_json"])
            return {
                **stored,
                "created": False,
                "no_op": True,
                "mode": "scaffold",
            }

    if payload.mode == "existing":
        import_req = InitialImportRequest(
            contract_version=payload.contract_version,
            idempotency_key=payload.idempotency_key,
            reason=payload.reason,
            file_classifications=payload.file_classifications,
        )
        result = snapshot_service.import_initial(knowledge_base, actor, import_req)
        return {**result, "mode": "existing"}

    # mode == "scaffold": protect existing Markdown files unless explicitly acknowledged.
    existing_wiki = _inspect_existing_wiki(snapshot_service, knowledge_base)
    if existing_wiki.get("error") and not payload.ignore_existing:
        raise SnapshotError(
            f"配置目录预检失败，无法确认是否存在人工 Wiki 页面：{existing_wiki['error']}",
            "INIT_EXISTING_WIKI_CHECK_FAILED",
            409,
        )
    if existing_wiki["markdown_count"] > 0 and not payload.ignore_existing:
        raise SnapshotError(
            "配置目录中已存在 Markdown 页面；为保护人工内容，请改用「导入已有 Wiki 目录」模式，或显式确认忽略现有目录。",
            "INIT_EXISTING_WIKI_DETECTED",
            409,
        )

    configured_by_id = {source.id: source for source in knowledge_base.raw_sources}
    if payload.selected_source_ids is None:
        selected_ids = sorted(configured_by_id)
    else:
        if len(payload.selected_source_ids) != len(set(payload.selected_source_ids)):
            raise SnapshotError("selected_source_ids 包含重复来源。", "INIT_SOURCES_INVALID", 422)
        unknown = set(payload.selected_source_ids) - set(configured_by_id)
        if unknown:
            raise SnapshotError(
                "selected_source_ids 包含未配置的 Raw Source：" + ", ".join(sorted(unknown)),
                "INIT_SOURCES_INVALID",
                422,
            )
        selected_ids = sorted(payload.selected_source_ids)

    for source_id in selected_ids:
        if not acl.has_raw_read(actor, knowledge_base.knowledge_base_id, source_id):
            raise SnapshotError(
                f"初始化需要 Raw Source 读取授权：{source_id}",
                "RAW_ACCESS_DENIED",
                403,
            )

    pinned_sources: list[dict[str, Any]] = []
    unsupported_formats: list[dict[str, Any]] = []
    for source_id in selected_ids:
        report = _discover_single_raw_source(
            knowledge_base, configured_by_id[source_id], workspace_root,
        )
        if report["status"] != "ready":
            raise SnapshotError(
                f"Raw Source {source_id} 预检失败，无法完成初始化：{report['message']}",
                "INIT_SOURCE_UNAVAILABLE",
                422,
            )
        pinned_sources.append({
            "id": report["id"],
            "adapter": report["adapter"],
            "revision": report["revision"],
            "file_count": report["file_count"],
            "docx_count": report["docx_count"],
            "unsupported_formats": report["unsupported_formats"],
        })
        for fmt in report["unsupported_formats"]:
            unsupported_formats.append({"source_id": source_id, **fmt})

    staging_parent = snapshot_service._ensure_directory(
        snapshot_service.artifact_root / ".staging"
    )
    scaffold_dir = staging_parent / ("init-scaffold-" + uuid.uuid4().hex)
    scaffold_dir.mkdir(mode=0o700)
    scaffold_dir = scaffold_dir.resolve(strict=True)
    try:
        index_markdown = _render_scaffold_index_markdown(knowledge_base, pinned_sources)
        (scaffold_dir / "index.md").write_text(index_markdown, encoding="utf-8")
        import_req = InitialImportRequest(
            contract_version=payload.contract_version,
            idempotency_key=payload.idempotency_key,
            reason=payload.reason,
            file_classifications={"index.md": selected_ids},
        )
        result = snapshot_service.import_initial(
            knowledge_base,
            actor,
            import_req,
            source_root_override=scaffold_dir,
        )
        return {
            **result,
            "mode": "scaffold",
            "pinned_sources": [
                {
                    "id": item["id"],
                    "adapter": item["adapter"],
                    "revision": item["revision"],
                    "file_count": item["file_count"],
                    "docx_count": item["docx_count"],
                }
                for item in pinned_sources
            ],
            "unsupported_formats": unsupported_formats,
        }
    finally:
        shutil.rmtree(scaffold_dir, ignore_errors=True)
