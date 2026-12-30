from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import secrets
import tempfile
import time
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from starlette.responses import JSONResponse
from urllib.parse import urlsplit

from .agent_runtime import describe_runtimes
from .config import load_config
from .settings import Settings
from .skill_discovery import discover_skill, discover_skills
from .deepquery import deepquery_status
from .validation import validate_knowledge_base
from .reader import (
    ReaderError,
    load_snapshot_data,
    read_asset,
    read_page,
    read_snapshot,
)
from .graph import GraphError, build_graph
from .search import SearchError, search_snapshot
from .run_models import ChatCreateRequest, DeepQueryRunCreateRequest, RunCreateRequest
from .production_models import ProductionJobCreateRequest, ProductionJobRetryRequest, ReimportRequest
from .publication_models import PublishRequest, ReviewDecisionRequest, RollbackRequest
from .publication_service import PublicationService
from .production_store import ProductionJobStore
from .process_supervisor import ProductionProcessSupervisor
from .production_artifacts import (
    _read_snapshot_manifest,
    build_candidate_manifests,
    find_dependency_reductions,
    freeze_candidate_snapshot,
)
from .production_inputs import job_input_revision_set_id
from .deepquery_snapshot import RawSnapshotError, build_raw_catalog, cleanup_raw_snapshot
from .local_auth import (
    AuthenticationError,
    LocalAuthStore,
    LoginRateLimited,
    LoginRequest,
    CreateUserRequest,
    PasswordResetRequest,
    UserEnabledRequest,
)
from .authorization import (AuthorizationDenied, AuthorizationStore, Principal, RawGrantRequest, RoleAssignmentRequest, SpecialPermissionRequest)
from .run_store import (
    IdempotencyConflict,
    RunNotFound,
    RunStateConflict,
    RunStore,
    web_run_store,
    RunStoreError,
)
from .snapshot_service import InitialImportRequest, SnapshotError, SnapshotService
from .kb_init_service import (
    KnowledgeBaseInitRequest,
    initialize_knowledge_base,
    preview_knowledge_base_init,
)
from .source_impact import SourceImpactError, analyze_raw_revision_impact

app = FastAPI(
    title="Engineer Wiki Web API",
    version="0.1.0",
    description="工程知识浏览、问答与生产任务 API",
)


def _principal_dependency(request: Request) -> Principal:
    """Late-bound dependency so routes declared before auth helpers can use it."""
    return _authenticated_principal(request)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "X-CSRF-Token"],
)


@app.get("/api/v1/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "engineer-wiki-web"}


@app.get("/api/v1/skills")
def get_skill_status(principal: Principal = Depends(_principal_dependency)) -> dict:
    """Return user-level TRAE Skill file discovery; ACP load state is not observable."""
    _ = principal
    return discover_skills()


@app.get("/api/v1/runtimes")
def get_agent_runtimes(principal: Principal = Depends(_principal_dependency)) -> dict:
    """Return registered ACP agent runtimes and safe readiness metadata."""
    _ = principal
    return describe_runtimes()


def _load_catalog():
    settings = Settings.from_project()
    result = load_config(settings)
    if result.config is None:
        return settings, result, []

    entries = []
    for knowledge_base in result.config.knowledge_bases:
        validation = validate_knowledge_base(knowledge_base, settings.workspace_root)
        entries.append(
            {
                "knowledge_base": knowledge_base.model_dump(mode="json"),
                "validation": validation.model_dump(mode="json"),
            }
        )
    return settings, result, entries


@app.get("/api/v1/knowledge-bases")
def list_knowledge_bases(principal: Principal = Depends(_principal_dependency)) -> dict:
    settings, result, entries = _load_catalog()
    acl = _authorization_store()
    visible_entries = []
    for entry in entries:
        knowledge_base = entry["knowledge_base"]
        knowledge_base_id = knowledge_base["knowledge_base_id"]
        if not acl.has_kb_permission(principal, knowledge_base_id, "kb.read"):
            continue
        visible_knowledge_base = dict(knowledge_base)
        visible_knowledge_base.pop("mcp_servers", None)
        visible_knowledge_base["raw_sources"] = [
            source for source in knowledge_base.get("raw_sources", [])
            if isinstance(source, dict)
            and isinstance(source.get("id"), str)
            and acl.has_raw_read(principal, knowledge_base_id, source["id"])
        ]
        visible_entries.append({
            **entry,
            "knowledge_base": visible_knowledge_base,
        })
    return {
        "config_status": result.status,
        "config_file": settings.config_display_path,
        "errors": result.errors,
        "knowledge_bases": [
            {
                **entry["knowledge_base"],
                "validation": entry["validation"],
            }
            for entry in visible_entries
        ],
    }


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}")
def get_knowledge_base(
    knowledge_base_id: str,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings, result, entries = _load_catalog()
    if result.config is None:
        raise HTTPException(
            status_code=503,
            detail={"config_status": result.status, "errors": result.errors},
        )

    for entry in entries:
        if entry["knowledge_base"]["knowledge_base_id"] == knowledge_base_id:
            _require_kb_permission(principal, knowledge_base_id)
            knowledge_base = dict(entry["knowledge_base"])
            knowledge_base.pop("mcp_servers", None)
            acl = _authorization_store()
            knowledge_base["raw_sources"] = [
                source for source in knowledge_base.get("raw_sources", [])
                if isinstance(source, dict)
                and isinstance(source.get("id"), str)
                and acl.has_raw_read(principal, knowledge_base_id, source["id"])
            ]
            return {
                "config_file": settings.config_display_path,
                "knowledge_base": knowledge_base,
                "validation": entry["validation"],
            }
    raise HTTPException(status_code=404, detail="Knowledge Base 不存在")


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/deepquery-status")
def get_deepquery_status(
    knowledge_base_id: str,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    """Report readiness only to readers authorized for every configured Raw Source."""
    settings, knowledge_base = _load_reader_knowledge_base(knowledge_base_id, principal)
    _require_kb_permission(principal, knowledge_base_id)
    _require_raw_source_grants(principal, knowledge_base)
    return deepquery_status(knowledge_base, settings.workspace_root)


def _load_configured_knowledge_base(knowledge_base_id: str):
    settings = Settings.from_project()
    result = load_config(settings)
    if result.config is None:
        raise HTTPException(
            status_code=503,
            detail={"config_status": result.status, "errors": result.errors},
        )
    for knowledge_base in result.config.knowledge_bases:
        if knowledge_base.knowledge_base_id == knowledge_base_id:
            return settings, knowledge_base
    raise HTTPException(status_code=404, detail="Knowledge Base 不存在")


def _load_reader_knowledge_base(
    knowledge_base_id: str,
    principal: Principal | None = None,
    *,
    include_head: bool = False,
    include_configured: bool = False,
):
    settings, configured = _load_configured_knowledge_base(knowledge_base_id)
    if principal is not None:
        _require_kb_permission(principal, knowledge_base_id)
    # Snapshot reads use the durable store even when a route's Query / Run
    # adapter is replaced by a test double.
    service = SnapshotService(web_run_store(settings.workspace_root), settings.workspace_root)
    try:
        head = service.get_head(knowledge_base_id)
    except SnapshotError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": str(error)},
        ) from error
    if head is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "KB_NOT_IMPORTED", "message": "知识库尚未显式导入，普通读取已关闭。"},
        )
    if head["status"] != "published":
        raise HTTPException(
            status_code=423,
            detail={"code": "KB_QUARANTINED", "message": "知识库存在未分类内容，普通读取已隔离。"},
        )
    if principal is not None:
        visibility = head["visibility_manifest"]
        if visibility.get("visibility_mode") == "source_intersection":
            source_ids = set(head["dependency_manifest"].get("raw_source_ids", []))
            configured_source_ids = {source.id for source in configured.raw_sources}
            drifted_source_ids = service.raw_source_config_drift(head, configured.raw_sources)
            for source_id in sorted(source_ids):
                if (
                    source_id not in configured_source_ids
                    or source_id in drifted_source_ids
                    or not _authorization_store().has_raw_read(principal, knowledge_base_id, source_id)
                ):
                    raise HTTPException(
                        status_code=403,
                        detail={"code": "RAW_ACCESS_DENIED", "permission": "raw.read",
                                "raw_source_id": source_id},
                    )
        elif visibility.get("visibility_mode") != "kb_readers":
            raise HTTPException(
                status_code=423,
                detail={"code": "KB_QUARANTINED", "message": "知识库可见性状态不受支持。"},
            )
    try:
        published_path = service.wiki_relative_path(knowledge_base_id, head["current_snapshot_id"])
    except SnapshotError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": str(error)},
        ) from error
    knowledge_base = configured.model_copy(update={"path": published_path})
    if include_head:
        return settings, knowledge_base, head
    if include_configured:
        return settings, knowledge_base, configured
    return settings, knowledge_base


def _reader_error(error: ReaderError) -> HTTPException:
    status_code = {
        "page_not_found": 404,
        "asset_not_found": 404,
        "invalid_page_id": 404,
        "invalid_asset_path": 422,
        "unsupported_asset_type": 415,
        "asset_too_large": 413,
        "snapshot_changed": 409,
        "snapshot_manifest_invalid": 503,
    }.get(error.code, 409)
    return HTTPException(
        status_code=status_code,
        detail={"code": error.code, "message": str(error)},
    )


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/raw-impact")
def get_raw_revision_impact(
    knowledge_base_id: str,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    """Compare published Evidence references with the current authorized Raw Revisions."""
    settings, knowledge_base, head = _load_reader_knowledge_base(
        knowledge_base_id, principal, include_head=True
    )
    _require_kb_permission(principal, knowledge_base_id, "kb.produce")
    source_ids = set(head["dependency_manifest"].get("raw_source_ids", []))
    _require_raw_source_grants(principal, knowledge_base, source_ids)
    run_store = _load_run_store(settings)
    try:
        return analyze_raw_revision_impact(
            knowledge_base,
            settings.workspace_root,
            run_store,
            head,
        )
    except SourceImpactError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": str(error)},
        ) from error
    except SnapshotError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": str(error)},
        ) from error
    except (OSError, sqlite3.Error, RunStoreError) as error:
        raise HTTPException(
            status_code=503,
            detail={"code": "SOURCE_IMPACT_UNAVAILABLE", "message": "Raw Revision 影响分析暂不可用。"},
        ) from error


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/snapshot")
def get_snapshot(
    knowledge_base_id: str,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings, knowledge_base, head = _load_reader_knowledge_base(
        knowledge_base_id, principal, include_head=True
    )
    _require_kb_permission(principal, knowledge_base_id)
    try:
        snapshot = read_snapshot(knowledge_base, settings.workspace_root)
        return {
            **snapshot,
            "visibility_manifest_id": head["current_visibility_manifest_id"],
            "release_sequence": head["release_sequence"],
        }
    except ReaderError as error:
        raise _reader_error(error) from error


def _search_error(error: SearchError) -> HTTPException:
    status_code = {
        "invalid_query": 422,
        "snapshot_changed": 409,
    }.get(error.code, 503)
    return HTTPException(
        status_code=status_code,
        detail={"code": error.code, "message": str(error)},
    )


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/search")
def search_pages(
    knowledge_base_id: str,
    q: str = Query(...),
    limit: int = 20,
    offset: int = 0,
    snapshot_id: str | None = None,
    visibility_manifest_id: str | None = Query(None, max_length=128),
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings, knowledge_base, head = _load_reader_knowledge_base(
        knowledge_base_id, principal, include_head=True
    )
    _require_kb_permission(principal, knowledge_base_id)
    try:
        if snapshot_id is not None and (
            not snapshot_id.strip()
            or len(snapshot_id) > 128
            or any(ord(char) < 32 for char in snapshot_id)
        ):
            raise SearchError("snapshot_id 参数无效", "invalid_query")
        snapshot = load_snapshot_data(knowledge_base, settings.workspace_root)
        if (
            visibility_manifest_id is not None
            and visibility_manifest_id != head["current_visibility_manifest_id"]
        ):
            raise SearchError("Wiki 可见性版本已变化，请刷新后重新搜索", "snapshot_changed")
        if snapshot_id is not None and snapshot_id != snapshot["snapshot_id"]:
            raise SearchError(
                "Wiki 快照已变化，请刷新后重新搜索",
                "snapshot_changed",
            )
        result = search_snapshot(
            knowledge_base,
            settings.workspace_root,
            snapshot,
            query=q,
            limit=limit,
            offset=offset,
        )
        return {
            **result,
            "visibility_manifest_id": head["current_visibility_manifest_id"],
            "release_sequence": head["release_sequence"],
        }
    except ReaderError as error:
        raise _reader_error(error) from error
    except SearchError as error:
        raise _search_error(error) from error


def _graph_error(error: GraphError) -> HTTPException:
    status_code = {
        "invalid_query": 422,
        "page_not_found": 404,
        "snapshot_changed": 409,
    }.get(error.code, 503)
    return HTTPException(
        status_code=status_code,
        detail={"code": error.code, "message": str(error)},
    )


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/graph")
def graph_pages(
    knowledge_base_id: str,
    page_id: str | None = Query(None, max_length=128),
    direction: str = "both",
    depth: int = Query(1, ge=1, le=2),
    limit: int = Query(100, ge=1, le=200),
    snapshot_id: str | None = Query(None, max_length=128),
    visibility_manifest_id: str | None = Query(None, max_length=128),
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings, knowledge_base, head = _load_reader_knowledge_base(
        knowledge_base_id, principal, include_head=True
    )
    _require_kb_permission(principal, knowledge_base_id)
    try:
        if snapshot_id is not None and (
            not snapshot_id.strip()
            or len(snapshot_id) > 128
            or any(ord(char) < 32 for char in snapshot_id)
        ):
            raise GraphError("snapshot_id 参数无效", "invalid_query")
        snapshot = load_snapshot_data(knowledge_base, settings.workspace_root)
        if (
            visibility_manifest_id is not None
            and visibility_manifest_id != head["current_visibility_manifest_id"]
        ):
            raise GraphError("Wiki 可见性版本已变化，请刷新后重新获取图谱", "snapshot_changed")
        if snapshot_id is not None and snapshot_id != snapshot["snapshot_id"]:
            raise GraphError(
                "Wiki 快照 已变化，请刷新快照后重新获取图谱",
                "snapshot_changed",
            )
        result = build_graph(
            knowledge_base,
            snapshot,
            page_id=page_id,
            direction=direction,
            depth=depth,
            limit=limit,
        )
        return {
            **result,
            "visibility_manifest_id": head["current_visibility_manifest_id"],
            "release_sequence": head["release_sequence"],
        }
    except ReaderError as error:
        raise _reader_error(error) from error
    except GraphError as error:
        raise _graph_error(error) from error


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/pages/{page_id}")
def get_page(
    knowledge_base_id: str,
    page_id: str,
    snapshot_id: str | None = Query(None, max_length=128),
    visibility_manifest_id: str | None = Query(None, max_length=128),
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings, knowledge_base, head = _load_reader_knowledge_base(
        knowledge_base_id, principal, include_head=True
    )
    _require_kb_permission(principal, knowledge_base_id)
    try:
        page = read_page(knowledge_base, settings.workspace_root, page_id)
        if (
            (snapshot_id is not None and snapshot_id != head["current_snapshot_id"])
            or (
                visibility_manifest_id is not None
                and visibility_manifest_id != head["current_visibility_manifest_id"]
            )
        ):
            raise ReaderError("Wiki 发布版本已变化，请刷新后重新打开页面", "snapshot_changed")
        return {
            **page,
            "visibility_manifest_id": head["current_visibility_manifest_id"],
            "release_sequence": head["release_sequence"],
        }
    except ReaderError as error:
        raise _reader_error(error) from error


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/assets")
def get_asset(
    knowledge_base_id: str,
    page_id: str = Query(..., max_length=128),
    path: str = Query(..., min_length=1, max_length=1024),
    snapshot_id: str = Query(..., max_length=128),
    visibility_manifest_id: str | None = Query(None, max_length=128),
    root_relative: bool = False,
    principal: Principal = Depends(_principal_dependency),
) -> Response:
    settings, knowledge_base, head = _load_reader_knowledge_base(
        knowledge_base_id, principal, include_head=True
    )
    _require_kb_permission(principal, knowledge_base_id)
    try:
        if (
            snapshot_id != head["current_snapshot_id"]
            or (
                visibility_manifest_id is not None
                and visibility_manifest_id != head["current_visibility_manifest_id"]
            )
        ):
            raise ReaderError("Wiki 发布版本已变化，请刷新后重新加载图片", "snapshot_changed")
        content, media_type = read_asset(
            knowledge_base,
            settings.workspace_root,
            page_id=page_id,
            asset_path=path,
            snapshot_id=snapshot_id,
            root_relative=root_relative,
        )
        return Response(
            content=content,
            media_type=media_type,
            headers={
                "Cache-Control": "no-store",
                "X-Wiki-Snapshot-ID": head["current_snapshot_id"],
                "X-Wiki-Visibility-Manifest-ID": head["current_visibility_manifest_id"],
                "X-Wiki-Release-Sequence": str(head["release_sequence"]),
                "X-Content-Type-Options": "nosniff",
                "Cross-Origin-Resource-Policy": "same-origin",
            },
        )
    except ReaderError as error:
        raise _reader_error(error) from error


def _load_run_store(settings: Settings) -> RunStore:
    try:
        return web_run_store(settings.workspace_root)
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "RUN_STORE_UNAVAILABLE",
                "message": "Run Store 不可用，请检查授权工作区的 runtime/state 目录及数据库权限。",
            },
        ) from error


def _run_store_http_error(error: Exception) -> HTTPException:
    if isinstance(error, RunNotFound):
        return HTTPException(
            status_code=404,
            detail={"code": "RUN_NOT_FOUND", "message": str(error)},
        )
    if isinstance(error, IdempotencyConflict):
        return HTTPException(
            status_code=409,
            detail={"code": "IDEMPOTENCY_CONFLICT", "message": str(error)},
        )
    if isinstance(error, RunStateConflict):
        return HTTPException(
            status_code=409,
            detail={"code": error.code, "message": str(error)},
        )
    return HTTPException(
        status_code=503,
        detail={
            "code": "RUN_STORE_UNAVAILABLE",
            "message": "Run Store 不可用，请检查授权工作区的 runtime/state 目录及数据库权限。",
        },
    )


_RUNNER_NOT_CONNECTED_MESSAGE = (
    "TRAE ACP Query Worker 由管理员独立启动；runner_available 仅表示近期心跳。"
)
_DEEPQUERY_RUNNER_MESSAGE = (
    "TRAE ACP DeepQuery Worker 由管理员独立启动；runner_available 仅表示近期心跳。"
)


_SESSION_COOKIE = "__Host-ewid"
_DEV_COOKIE = "ewid_dev"
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
_SESSION_SECONDS = 180 * 24 * 60 * 60


def _cookie_name(request: Request) -> str:
    if request.url.scheme == "https":
        return _SESSION_COOKIE
    # Only loopback development uses a non-Secure cookie. Production reverse
    # proxies must preserve Host and forward the trusted HTTPS scheme.
    if request.url.hostname in _LOOPBACK and request.client and request.client.host in _LOOPBACK:
        return _DEV_COOKIE
    raise HTTPException(status_code=403, detail={"code": "HTTPS_REQUIRED", "message": "会话服务需要 HTTPS"})


def _check_origin(request: Request) -> None:
    if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
        raise HTTPException(status_code=403, detail={"code": "ORIGIN_DENIED", "message": "不允许跨站会话请求"})
    origin = request.headers.get("origin")
    if not origin:
        return
    expected = f"{request.url.scheme}://{request.url.netloc}"
    if origin == expected:
        return
    # Vite's local dev proxy may rewrite Host to the loopback backend port.
    parsed = urlsplit(origin)
    if (_cookie_name(request) == _DEV_COOKIE and parsed.scheme == "http"
            and parsed.hostname in _LOOPBACK and not parsed.username and not parsed.password):
        return
    raise HTTPException(status_code=403, detail={"code": "ORIGIN_DENIED", "message": "不允许跨站会话请求"})


def _browser_owner(request: Request) -> str:
    name = _cookie_name(request)
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        _check_origin(request)
    store = _load_run_store(Settings.from_project())
    try:
        owner = store.browser_owner(request.cookies.get(name))
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error
    if owner is None:
        raise HTTPException(status_code=401, detail={"code": "SESSION_REQUIRED", "message": "浏览器身份已失效，请刷新页面"})
    return owner


@app.get("/api/v1/session")
def open_session(
    request: Request,
    principal: Principal = Depends(_principal_dependency),
) -> Response:
    _ = principal
    name = _cookie_name(request)
    _check_origin(request)
    store = _load_run_store(Settings.from_project())
    try:
        token = store.open_browser_identity(request.cookies.get(name))
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error
    response = JSONResponse({"status": "ready"}, headers={"Cache-Control": "no-store"})
    response.set_cookie(name, token, max_age=_SESSION_SECONDS, httponly=True,
                        secure=name == _SESSION_COOKIE, samesite="lax", path="/")
    return response


_AUTH_COOKIE = "__Host-ewauth"
_AUTH_CSRF_COOKIE = "__Host-ewauth-csrf"
_AUTH_DEV_COOKIE = "ewauth_dev"
_AUTH_DEV_CSRF_COOKIE = "ewauth_csrf_dev"


def _auth_cookie_names(request: Request) -> tuple[str, str]:
    if request.url.scheme == "https":
        return _AUTH_COOKIE, _AUTH_CSRF_COOKIE
    if request.url.hostname in _LOOPBACK and request.client and request.client.host in _LOOPBACK:
        return _AUTH_DEV_COOKIE, _AUTH_DEV_CSRF_COOKIE
    raise HTTPException(status_code=403, detail={"code": "HTTPS_REQUIRED", "message": "账号会话需要 HTTPS"})


def _auth_store() -> LocalAuthStore:
    return LocalAuthStore(_load_run_store(Settings.from_project()))


def _auth_user(request: Request) -> dict | None:
    cookie_name, _ = _auth_cookie_names(request)
    return _auth_store().get_session(request.cookies.get(cookie_name))


def _authenticated_principal(request: Request) -> Principal:
    cookie_name, csrf_cookie_name = _auth_cookie_names(request)
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        _check_auth_csrf(request, csrf_cookie_name)
    try:
        principal = _auth_store().resolve_principal(request.cookies.get(cookie_name))
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error
    if principal is None:
        raise HTTPException(status_code=401, detail={"code": "AUTHENTICATION_REQUIRED", "message": "请先登录"})
    return principal


def _authorization_store() -> AuthorizationStore:
    return AuthorizationStore(_load_run_store(Settings.from_project()))


def _authorization_error(error: AuthorizationDenied) -> HTTPException:
    return HTTPException(
        status_code=403,
        detail={"code": "PERMISSION_DENIED", "permission": error.permission},
    )


def _require_kb_permission(
    principal: Principal, knowledge_base_id: str, permission: str = "kb.read"
) -> None:
    try:
        _authorization_store().require_kb_permission(principal, knowledge_base_id, permission)
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error


def _require_production_jobs_permission(principal: Principal, knowledge_base_id: str) -> None:
    acl = _authorization_store()
    if not (
        acl.has_kb_permission(principal, knowledge_base_id, "kb.produce")
        or acl.has_kb_permission(principal, knowledge_base_id, "kb.import")
    ):
        raise _authorization_error(AuthorizationDenied("kb.produce"))


def _require_production_job_permission(principal: Principal, job: dict) -> None:
    permission = "kb.import" if job.get("operation") == "import" else "kb.produce"
    _require_kb_permission(principal, job["knowledge_base_id"], permission)


def _require_raw_source_grants(
    principal: Principal,
    knowledge_base,
    source_ids: set[str] | list[str] | tuple[str, ...] | None = None,
) -> None:
    configured = {source.id for source in knowledge_base.raw_sources}
    required = configured if source_ids is None else set(source_ids)
    if not required.issubset(configured):
        raise HTTPException(
            status_code=403,
            detail={"code": "RAW_ACCESS_DENIED", "permission": "raw.read"},
        )
    acl = _authorization_store()
    for source_id in sorted(required):
        try:
            acl.require_raw_read(principal, knowledge_base.knowledge_base_id, source_id)
        except AuthorizationDenied as error:
            raise _authorization_error(error) from error


def _pinned_run_raw_source_ids(config: dict, principal: Principal) -> set[str]:
    """Validate the immutable Raw allowlist stored with a DeepQuery Run."""
    raw_sources = config.get("raw_sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        raise HTTPException(
            status_code=403,
            detail={"code": "RAW_ACCESS_DENIED", "permission": "raw.read"},
        )
    source_ids_list = []
    for item in raw_sources:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
            raise HTTPException(
                status_code=403,
                detail={"code": "RAW_ACCESS_DENIED", "permission": "raw.read"},
            )
        source_ids_list.append(item["id"])
    source_ids = set(source_ids_list)
    if len(source_ids) != len(source_ids_list):
        raise HTTPException(
            status_code=403,
            detail={"code": "RAW_ACCESS_DENIED", "permission": "raw.read"},
        )

    authorization = config.get("_authorization")
    pinned_ids = authorization.get("raw_source_ids") if isinstance(authorization, dict) else None
    if (
        not isinstance(authorization, dict)
        or authorization.get("principal_id") != principal.principal_id
        or not isinstance(pinned_ids, list)
        or not pinned_ids
        or not all(isinstance(item, str) and item for item in pinned_ids)
        or len(set(pinned_ids)) != len(pinned_ids)
        or set(pinned_ids) != source_ids
    ):
        raise HTTPException(
            status_code=403,
            detail={"code": "RAW_ACCESS_DENIED", "permission": "raw.read"},
        )
    return source_ids


def _require_snapshot_access(
    principal: Principal,
    settings: Settings,
    knowledge_base,
    store: RunStore,
    snapshot_id: str | None,
    visibility_manifest_id: str | None,
    *,
    allow_unbound_raw_intersection: bool = False,
) -> None:
    """Re-authorize an immutable historical Wiki version against current grants."""
    if not snapshot_id or not visibility_manifest_id:
        # Unpublished DeepQuery retains the older conservative contract: the
        # Principal must hold raw.read for every currently configured Raw Source.
        # Published snapshots never use this fallback.
        if knowledge_base.raw_sources and allow_unbound_raw_intersection:
            _require_raw_source_grants(
                principal, knowledge_base,
                {source.id for source in knowledge_base.raw_sources},
            )
            return
        if knowledge_base.raw_sources:
            raise HTTPException(
                status_code=403,
                detail={"code": "HISTORICAL_VISIBILITY_UNAVAILABLE", "message": "历史记录缺少可验证的 Wiki 可见性版本绑定。"},
            )
        return
    try:
        service = SnapshotService(store, settings.workspace_root)
        bundle = service.get_visibility_bundle(
            knowledge_base.knowledge_base_id, snapshot_id, visibility_manifest_id
        )
    except SnapshotError as error:
        raise HTTPException(
            status_code=403,
            detail={"code": "HISTORICAL_VISIBILITY_INVALID", "message": "历史 Wiki 可见性版本无法验证。"},
        ) from error
    visibility = bundle["visibility_manifest"]
    dependency = bundle["dependency_manifest"]
    if visibility.get("visibility_mode") == "quarantined":
        raise HTTPException(
            status_code=403,
            detail={"code": "KB_QUARANTINED", "message": "历史 Wiki 版本处于隔离状态。"},
        )
    if visibility.get("visibility_mode") == "source_intersection":
        if service.raw_source_config_drift(
            {"dependency_manifest": dependency}, knowledge_base.raw_sources
        ):
            raise HTTPException(
                status_code=403,
                detail={"code": "RAW_ACCESS_DENIED", "permission": "raw.read"},
            )
        source_ids = set(dependency.get("raw_source_ids", []))
        _require_raw_source_grants(principal, knowledge_base, source_ids)


def _require_run_access(principal: Principal, store: RunStore, run: dict) -> None:
    knowledge_base_id = run["knowledge_base_id"]
    _require_kb_permission(principal, knowledge_base_id)
    settings, current_kb = _load_reader_knowledge_base(knowledge_base_id, principal)
    _require_snapshot_access(
        principal, settings, current_kb, store,
        run.get("wiki_snapshot_id"), run.get("visibility_manifest_id"),
        allow_unbound_raw_intersection=run["operation"] == "deepquery",
    )
    if run["operation"] != "deepquery":
        return
    config = store.get_run_config_snapshot(run["run_id"], owner_id=principal.principal_id)
    source_ids = _pinned_run_raw_source_ids(config, principal)
    raw_sources = config["raw_sources"]
    current_sources = {
        source.id: source.model_dump(mode="json") for source in current_kb.raw_sources
    }
    if any(current_sources.get(item["id"]) != item for item in raw_sources):
        raise HTTPException(
            status_code=403,
            detail={"code": "RAW_ACCESS_DENIED", "permission": "raw.read"},
        )
    result = run.get("query_result")
    if result is not None:
        if not isinstance(result, dict):
            raise HTTPException(
                status_code=403,
                detail={"code": "RAW_ACCESS_DENIED", "permission": "raw.read"},
            )
        for collection_name in ("raw_sources", "citations"):
            collection = result.get(collection_name, [])
            if not isinstance(collection, list):
                raise HTTPException(
                    status_code=403,
                    detail={"code": "RAW_ACCESS_DENIED", "permission": "raw.read"},
                )
            for item in collection:
                source_id = item.get("source_id") if isinstance(item, dict) else None
                if not isinstance(source_id, str) or source_id not in source_ids:
                    raise HTTPException(
                        status_code=403,
                        detail={"code": "RAW_ACCESS_DENIED", "permission": "raw.read"},
                    )
    _require_raw_source_grants(principal, current_kb, source_ids)


def _require_deepquery_session_access(
    principal: Principal, store: RunStore, session: dict
) -> None:
    for run in session.get("runs", []):
        _require_run_access(principal, store, run)


def _check_auth_origin(request: Request) -> None:
    if not request.headers.get("origin"):
        raise HTTPException(status_code=403, detail={"code": "ORIGIN_REQUIRED", "message": "账号操作必须提供 Origin"})
    _check_origin(request)


def _check_auth_csrf(request: Request, csrf_cookie_name: str) -> None:
    _check_auth_origin(request)
    cookie_token = request.cookies.get(csrf_cookie_name)
    header_token = request.headers.get("x-csrf-token")
    if not cookie_token or not header_token or not secrets.compare_digest(cookie_token, header_token):
        raise HTTPException(status_code=403, detail={"code": "CSRF_INVALID", "message": "CSRF 校验失败"})


def _login_client_key(request: Request) -> str:
    # ASGI server owns the proxy trust boundary. Never parse request headers here.
    try:
        address = ipaddress.ip_address(request.client.host) if request.client else None
    except ValueError:
        return "unknown"
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return str(address) if address is not None else "unknown"


@app.post("/api/v1/auth/login")
def login(payload: LoginRequest, request: Request) -> Response:
    _check_auth_origin(request)
    cookie_name, csrf_cookie_name = _auth_cookie_names(request)
    try:
        auth_store = _auth_store()
        session = auth_store.authenticate(
            payload.username, payload.password,
            _login_client_key(request),
        )
        previous_token = request.cookies.get(cookie_name)
        if previous_token and previous_token != session.session_token:
            auth_store.revoke_session(previous_token)
    except LoginRateLimited as error:
        raise HTTPException(
            status_code=429,
            detail={"code": "LOGIN_RATE_LIMITED", "message": str(error)},
            headers={"Retry-After": str(error.retry_after)},
        ) from error
    except AuthenticationError as error:
        raise HTTPException(
            status_code=401,
            detail={"code": "INVALID_CREDENTIALS", "message": "用户名或密码错误"},
        ) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error
    response = JSONResponse(
        {"authenticated": True, "user": session.user, "csrf_token": session.csrf_token},
        headers={"Cache-Control": "no-store"},
    )
    secure = cookie_name == _AUTH_COOKIE
    response.set_cookie(
        cookie_name, session.session_token, max_age=30 * 24 * 60 * 60,
        httponly=True, secure=secure, samesite="lax", path="/",
    )
    response.set_cookie(
        csrf_cookie_name, session.csrf_token, max_age=30 * 24 * 60 * 60,
        httponly=False, secure=secure, samesite="strict", path="/",
    )
    return response


@app.get("/api/v1/auth/session")
def auth_session(request: Request) -> Response:
    cookie_name, csrf_cookie_name = _auth_cookie_names(request)
    try:
        user = _auth_store().get_session(request.cookies.get(cookie_name))
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error
    if user is None:
        response = JSONResponse({"authenticated": False}, headers={"Cache-Control": "no-store"})
        secure = cookie_name == _AUTH_COOKIE
        response.delete_cookie(cookie_name, path="/", secure=secure, httponly=True, samesite="lax")
        response.delete_cookie(csrf_cookie_name, path="/", secure=secure, samesite="strict")
        return response
    csrf_token = request.cookies.get(csrf_cookie_name) or secrets.token_urlsafe(32)
    response = JSONResponse(
        {"authenticated": True, "user": user, "csrf_token": csrf_token},
        headers={"Cache-Control": "no-store"},
    )
    if not request.cookies.get(csrf_cookie_name):
        response.set_cookie(
            csrf_cookie_name, csrf_token, max_age=30 * 24 * 60 * 60,
            httponly=False, secure=cookie_name == _AUTH_COOKIE, samesite="strict", path="/",
        )
    return response


@app.post("/api/v1/auth/logout")
def auth_logout(request: Request) -> Response:
    cookie_name, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    try:
        _auth_store().revoke_session(request.cookies.get(cookie_name))
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error
    response = JSONResponse({"authenticated": False}, headers={"Cache-Control": "no-store"})
    response.delete_cookie(cookie_name, path="/", secure=cookie_name == _AUTH_COOKIE, httponly=True, samesite="lax")
    response.delete_cookie(csrf_cookie_name, path="/", secure=cookie_name == _AUTH_COOKIE, samesite="strict")
    return response


@app.get("/api/v1/auth/principal")
def get_authenticated_principal(
    request: Request,
    knowledge_base_id: str | None = Query(default=None, pattern=r"^[a-z0-9][a-z0-9-]{0,62}$"),
) -> dict:
    principal = _authenticated_principal(request)
    roles = []
    if knowledge_base_id:
        _load_configured_knowledge_base(knowledge_base_id)
        roles = _authorization_store().roles_for(principal, knowledge_base_id)
    return {"principal": principal.public_dict(), "knowledge_base_id": knowledge_base_id,
            "roles": roles}



def _require_system_admin(principal: Principal) -> None:
    if not principal.is_system_admin:
        raise HTTPException(
            status_code=403,
            detail={"code": "PERMISSION_DENIED", "permission": "system.admin"},
        )


@app.get("/api/v1/admin/knowledge-bases/{knowledge_base_id}/init-preview")
def preview_init_knowledge_base(
    knowledge_base_id: str,
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    """Read-only `wiki-init` preflight discovery for one configured Knowledge Base."""
    settings, knowledge_base = _load_configured_knowledge_base(knowledge_base_id)
    if not actor.is_system_admin:
        _require_kb_permission(actor, knowledge_base_id, "kb.import")
    try:
        return preview_knowledge_base_init(
            knowledge_base,
            actor,
            settings.workspace_root,
            _load_run_store(settings),
        )
    except SnapshotError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": str(error)},
        ) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.post("/api/v1/admin/knowledge-bases/{knowledge_base_id}/init", status_code=201)
def init_knowledge_base(
    knowledge_base_id: str,
    payload: KnowledgeBaseInitRequest,
    request: Request,
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    """Deterministically initialize an unimported Knowledge Base (`scaffold` or `existing`)."""
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    settings, knowledge_base = _load_configured_knowledge_base(knowledge_base_id)
    if not actor.is_system_admin:
        _require_kb_permission(actor, knowledge_base_id, "kb.import")
    try:
        return initialize_knowledge_base(
            knowledge_base,
            actor,
            settings.workspace_root,
            _load_run_store(settings),
            payload,
        )
    except IdempotencyConflict as error:
        raise HTTPException(
            status_code=409,
            detail={"code": "IDEMPOTENCY_CONFLICT", "message": str(error)},
        ) from error
    except SnapshotError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": str(error)},
        ) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.post("/api/v1/admin/knowledge-bases/{knowledge_base_id}/initial-import", status_code=201)
def initial_import_knowledge_base(
    knowledge_base_id: str,
    payload: InitialImportRequest,
    request: Request,
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    settings, knowledge_base = _load_configured_knowledge_base(knowledge_base_id)
    if not actor.is_system_admin:
        _require_kb_permission(actor, knowledge_base_id, "kb.import")
    try:
        service = SnapshotService(_load_run_store(settings), settings.workspace_root)
        return service.import_initial(knowledge_base, actor, payload)
    except IdempotencyConflict as error:
        raise HTTPException(
            status_code=409,
            detail={"code": "IDEMPOTENCY_CONFLICT", "message": str(error)},
        ) from error
    except SnapshotError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": str(error)},
        ) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.post("/api/v1/knowledge-bases/{knowledge_base_id}/reimport", status_code=202)
def reimport_knowledge_base(
    knowledge_base_id: str,
    payload: ReimportRequest,
    request: Request,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    """Freeze the current manually edited Wiki as an immutable Candidate; never publish it."""
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    settings, knowledge_base = _load_configured_knowledge_base(knowledge_base_id)
    _require_kb_permission(principal, knowledge_base_id, "kb.import")
    _require_raw_source_grants(principal, knowledge_base)
    run_store = _load_run_store(settings)
    snapshot_service = SnapshotService(run_store, settings.workspace_root)
    jobs = ProductionJobStore(run_store)

    try:
        head = snapshot_service.get_head(knowledge_base_id)
        if head is None:
            raise HTTPException(
                status_code=409,
                detail={"code": "KB_NOT_IMPORTED", "message": "知识库尚未完成 Initial Import。"},
            )
        if head["status"] != "published":
            raise HTTPException(
                status_code=423,
                detail={"code": "KB_QUARANTINED", "message": "知识库处于隔离状态，不能执行 Re-import。"},
            )
        drifted = snapshot_service.raw_source_config_drift(head, knowledge_base.raw_sources)
        if drifted:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "RAW_SOURCE_CONFIG_CHANGED",
                    "message": "Raw Source 配置与当前正式版本不一致；请先处理来源配置变化。",
                },
            )

        source_root = snapshot_service.resolve_import_source(knowledge_base)
        _, source_inventory, source_snapshot_id, _, _ = snapshot_service._inventory(source_root)
        if not any(path.lower().endswith(".md") for path in source_inventory):
            raise SnapshotError("Re-import Source 至少需要一个 Markdown 页面。", "IMPORT_EMPTY_WIKI", 422)
        configured_source_ids = {item.id for item in knowledge_base.raw_sources}
        for relative_path, declared_sources in payload.file_classifications.items():
            if relative_path not in source_inventory:
                raise SnapshotError(
                    f"文件分类引用了不存在的 Wiki 路径：{relative_path}",
                    "CANDIDATE_CLASSIFICATION_INVALID",
                    422,
                )
            invalid_sources = set(declared_sources) - configured_source_ids
            if invalid_sources:
                raise SnapshotError(
                    f"文件分类引用了未配置的 Raw Source：{relative_path}",
                    "CANDIDATE_CLASSIFICATION_INVALID",
                    422,
                )
        _require_raw_source_grants(principal, knowledge_base)

        catalog = None
        with tempfile.TemporaryDirectory(prefix="engineer-wiki-reimport-raw-pin-") as temporary:
            try:
                catalog = build_raw_catalog(
                    knowledge_base,
                    settings.workspace_root,
                    Path(temporary) / "catalog",
                )
                raw_source_ids = sorted(catalog.sources)
                if raw_source_ids != sorted(configured_source_ids):
                    raise RawSnapshotError("Raw Catalog 与当前配置的来源集合不一致")
                revision_set_id = job_input_revision_set_id(
                    knowledge_base,
                    catalog.manifest,
                    settings.workspace_root,
                )

                base_manifest = _read_snapshot_manifest(
                    snapshot_service, knowledge_base.knowledge_base_id, head["current_snapshot_id"]
                )
                candidate_dependency, candidate_visibility, _ = build_candidate_manifests(
                    snapshot_service,
                    knowledge_base,
                    head["dependency_manifest"],
                    base_manifest,
                    source_inventory,
                    source_snapshot_id,
                    catalog,
                    file_classifications=payload.file_classifications,
                )
                if (
                    source_snapshot_id == head["current_snapshot_id"]
                    and candidate_dependency["dependency_manifest_id"]
                    == head["dependency_manifest"]["dependency_manifest_id"]
                    and candidate_visibility["visibility_manifest_id"]
                    == head["visibility_manifest"]["visibility_manifest_id"]
                ):
                    return {
                        "knowledge_base_id": knowledge_base_id,
                        "status": "no_op",
                        "no_op": True,
                        "snapshot_id": source_snapshot_id,
                        "dependency_manifest_id": candidate_dependency["dependency_manifest_id"],
                        "visibility_manifest_id": candidate_visibility["visibility_manifest_id"],
                        "release_sequence": head["release_sequence"],
                        "message": "Snapshot、Dependency 和 Visibility 均与 Published Head 相同，无需创建新 Release。",
                    }
                if candidate_visibility["visibility_mode"] == "quarantined":
                    unknown_paths = candidate_dependency.get("unknown_paths", [])
                    raise SnapshotError(
                        "Re-import Candidate 存在未分类文件，必须先提供安全的文件分类："
                        + ", ".join(unknown_paths[:10]),
                        "CANDIDATE_CLASSIFICATION_REQUIRED",
                        422,
                    )
                candidate_classifications = {
                    item["path"]: item.get("classification")
                    for item in candidate_dependency.get("path_dependencies", [])
                }
                requires_declassification = bool(knowledge_base.raw_sources) and any(
                    not source_ids and candidate_classifications.get(path) == "declared_non_raw"
                    for path, source_ids in payload.file_classifications.items()
                )
                if requires_declassification:
                    _require_kb_permission(principal, knowledge_base_id, "kb.declassify")
                base_raw_ids = set(head["dependency_manifest"].get("raw_source_ids", []))
                candidate_raw_ids = set(candidate_dependency.get("raw_source_ids", []))
                path_reductions = find_dependency_reductions(
                    head["dependency_manifest"], candidate_dependency,
                )
                if base_raw_ids - candidate_raw_ids or path_reductions:
                    raise SnapshotError(
                        "Re-import 不允许删除或缩小 Base Raw 依赖；请保留原 Evidence，或走独立的 Dependency Reduction Approval。",
                        "DEPENDENCY_REDUCTION_DENIED",
                        409,
                    )

                latest_settings, latest_knowledge_base = _load_configured_knowledge_base(
                    knowledge_base_id
                )
                if (
                    latest_settings.workspace_root != settings.workspace_root
                    or latest_knowledge_base.model_dump(mode="json")
                    != knowledge_base.model_dump(mode="json")
                ):
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "RAW_SOURCE_CONFIG_CHANGED",
                            "message": "Re-import 准备期间 Knowledge Base 或 Raw Source 配置发生变化，请重新提交。",
                        },
                    )
                latest_head = snapshot_service.get_head(knowledge_base_id)
                if (
                    latest_head is None
                    or latest_head["current_snapshot_id"] != head["current_snapshot_id"]
                    or int(latest_head["release_sequence"]) != int(head["release_sequence"])
                ):
                    raise HTTPException(
                        status_code=409,
                        detail={"code": "HEAD_CHANGED", "message": "Published Head 已变化，请基于最新版本重新导入。"},
                    )
                _require_kb_permission(principal, knowledge_base_id, "kb.import")
                if requires_declassification:
                    _require_kb_permission(principal, knowledge_base_id, "kb.declassify")
                _require_raw_source_grants(principal, knowledge_base)

                classification_digest = hashlib.sha256(
                    json.dumps(
                        payload.file_classifications,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest()
                job_request = ProductionJobCreateRequest.model_validate({
                    "contract_version": "1",
                    "idempotency_key": payload.idempotency_key,
                    "knowledge_base_id": knowledge_base_id,
                    "operation": "import",
                    "request": {
                        "goal": (
                            f"Explicit Re-import snapshot={source_snapshot_id}; "
                            f"classifications={classification_digest}; reason={payload.reason}"
                        ),
                        "selected_paths": [],
                    },
                })
                import_fingerprint = hashlib.sha256(
                    b"engineer-wiki-platform-snapshot-import-v1"
                ).hexdigest()
                job, _ = jobs.create_job(
                    job_request,
                    owner_id=principal.principal_id,
                    raw_source_ids=raw_source_ids,
                    job_input_revision_set_id=revision_set_id,
                    skill_fingerprint=import_fingerprint,
                    expected_base_snapshot_id=head["current_snapshot_id"],
                    expected_base_release_sequence=head["release_sequence"],
                )
                state = jobs.get_import_state(
                    job["job_id"], owner_id=principal.principal_id
                )
                if state["candidate"] is not None:
                    return {
                        "knowledge_base_id": knowledge_base_id,
                        "job": state["job"],
                        "candidate": state["candidate"],
                        "created": False,
                        "runner_available": jobs.worker_available(),
                        "message": "该幂等请求已交付 Candidate；没有重复创建候选。",
                    }
                if state["intent"] is not None:
                    if state["intent"]["state"] not in {"PREPARING", "FROZEN"}:
                        raise RunStateConflict(
                            "上一次 Re-import 已终止；请使用新的幂等键重新提交。",
                            "IMPORT_JOB_NOT_RETRYABLE",
                        )
                    return {
                        "knowledge_base_id": knowledge_base_id,
                        "job": state["job"],
                        "candidate_id": state["intent"]["candidate_id"],
                        "candidate_snapshot_id": state["intent"]["snapshot_id"],
                        "intent_state": state["intent"]["state"],
                        "created": False,
                        "runner_available": jobs.worker_available(),
                        "message": "该幂等请求已进入冻结流程；没有重复复制或创建 Candidate。",
                    }
                if state["job"]["status"] != "queued":
                    raise RunStateConflict(
                        "该 Import Job 已失败、取消或进入不可重试状态；请使用新的幂等键。",
                        "IMPORT_JOB_NOT_RETRYABLE",
                    )

                candidate_id = "candidate_" + hashlib.sha256(
                    f"{job['job_id']}:{source_snapshot_id}".encode("utf-8")
                ).hexdigest()[:32]
                begun = jobs.begin_import_freeze(
                    job["job_id"],
                    principal,
                    raw_source_ids=raw_source_ids,
                    candidate_id=candidate_id,
                    snapshot_id=source_snapshot_id,
                    requires_declassification=requires_declassification,
                )
                if begun.get("candidate") is not None:
                    return {
                        "knowledge_base_id": knowledge_base_id,
                        "job": jobs.get_import_state(job["job_id"], owner_id=principal.principal_id)["job"],
                        "candidate": begun["candidate"],
                        "created": False,
                        "runner_available": jobs.worker_available(),
                    }
                intent = begun["intent"]
                if not begun["created"]:
                    return {
                        "knowledge_base_id": knowledge_base_id,
                        "job": jobs.get_import_state(job["job_id"], owner_id=principal.principal_id)["job"],
                        "candidate_id": intent["candidate_id"],
                        "candidate_snapshot_id": intent["snapshot_id"],
                        "intent_state": intent["state"],
                        "created": False,
                        "runner_available": jobs.worker_available(),
                        "message": "相同 Re-import 已在处理中；不会并发覆盖或重复冻结。",
                    }

                last_heartbeat = 0.0

                def import_checkpoint():
                    nonlocal last_heartbeat
                    now = time.monotonic()
                    if now - last_heartbeat >= 5:
                        jobs.heartbeat_import_freeze(
                            intent["intent_id"],
                            principal,
                            begun["worker_id"],
                            raw_source_ids=raw_source_ids,
                            lease_seconds=120,
                            requires_declassification=requires_declassification,
                        )
                        last_heartbeat = time.monotonic()

                try:
                    frozen = freeze_candidate_snapshot(
                        snapshot_service,
                        run_store,
                        knowledge_base,
                        principal.principal_id,
                        int(head["release_sequence"]),
                        source_root,
                        candidate_id,
                        head["dependency_manifest"],
                        base_manifest,
                        catalog,
                        file_classifications=payload.file_classifications,
                        base_visibility_manifest=head["visibility_manifest"],
                        checkpoint=import_checkpoint,
                    )
                    if frozen["snapshot_id"] != source_snapshot_id:
                        raise SnapshotError(
                            "Wiki Source 在 Re-import 扫描与冻结之间发生变化，拒绝交付 Candidate。",
                            "CANDIDATE_SOURCE_CHANGED",
                            409,
                        )
                    if (
                        frozen["dependency_manifest"]["dependency_manifest_id"]
                        != candidate_dependency["dependency_manifest_id"]
                        or frozen["visibility_manifest"]["visibility_manifest_id"]
                        != candidate_visibility["visibility_manifest_id"]
                    ):
                        raise SnapshotError(
                            "Re-import 在冻结期间的依赖或可见性清单发生变化，拒绝交付 Candidate。",
                            "CANDIDATE_SOURCE_CHANGED",
                            409,
                        )
                    frozen_intent = jobs.mark_import_frozen(
                        intent["intent_id"],
                        principal,
                        raw_source_ids=raw_source_ids,
                        worker_id=begun["worker_id"],
                        snapshot_id=frozen["snapshot_id"],
                        candidate_evidence_revision_set_id=frozen["candidate_evidence_revision_set_id"],
                        dependency_manifest_id=frozen["dependency_manifest"]["dependency_manifest_id"],
                        requires_declassification=requires_declassification,
                        visibility_manifest_id=frozen["visibility_manifest"]["visibility_manifest_id"],
                    )
                except Exception as error:
                    jobs.abort_import_freeze(intent["intent_id"], str(error))
                    raise

                return {
                    "knowledge_base_id": knowledge_base_id,
                    "job": jobs.get_import_state(
                        job["job_id"], owner_id=principal.principal_id
                    )["job"],
                    "candidate_id": frozen_intent["candidate_id"],
                    "candidate_snapshot_id": frozen["snapshot_id"],
                    "base_snapshot_id": head["current_snapshot_id"],
                    "base_release_sequence": head["release_sequence"],
                    "visibility_mode": frozen["visibility_manifest"]["visibility_mode"],
                    "classification": frozen["dependency_manifest"]["counts"],
                    "intent_state": "FROZEN",
                    "created": bool(begun["created"]),
                    "runner_available": jobs.worker_available(),
                    "message": (
                        "人工 Wiki 已冻结为不可变 Candidate Snapshot，等待 Worker Reconciler 完成 Lint、Evidence 和 AI Review 报告；不会启动 Ingest / Update 生产 Agent，也不会直接发布。"
                    ),
                }
            finally:
                if catalog is not None:
                    cleanup_raw_snapshot(catalog.root)
    except HTTPException:
        raise
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    except SnapshotError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": str(error)},
        ) from error
    except IdempotencyConflict as error:
        raise HTTPException(
            status_code=409,
            detail={"code": "IDEMPOTENCY_CONFLICT", "message": str(error)},
        ) from error
    except (RawSnapshotError, ValueError) as error:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "REIMPORT_PREPARATION_FAILED",
                "message": "无法安全固定 Wiki 或 Raw Source Revision，请检查来源和文件分类后重试。",
            },
        ) from error
    except (RunStateConflict, RunNotFound) as error:
        raise _run_store_http_error(error) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.post("/api/v1/production-jobs", status_code=202)
def create_production_job(
    payload: ProductionJobCreateRequest,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    if payload.operation == "import":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "IMPORT_REQUIRES_EXPLICIT_REIMPORT",
                "message": "Import Job 必须通过知识库 Re-import API 创建，不能走 Agent 生产任务入口。",
            },
        )
    settings, knowledge_base = _load_configured_knowledge_base(payload.knowledge_base_id)
    _require_kb_permission(principal, payload.knowledge_base_id, "kb.produce")
    if not knowledge_base.raw_sources:
        raise HTTPException(
            status_code=409,
            detail={"code": "RAW_SOURCES_NOT_CONFIGURED", "message": "请先在 config.yaml 中配置至少一个 Raw Source。"},
        )
    _require_raw_source_grants(principal, knowledge_base)

    run_store = _load_run_store(settings)
    snapshot_service = SnapshotService(run_store, settings.workspace_root)
    try:
        head = snapshot_service.get_head(payload.knowledge_base_id)
        if head is None:
            raise HTTPException(
                status_code=409,
                detail={"code": "KB_NOT_IMPORTED", "message": "知识库尚未完成 Initial Import。"},
            )
        if head["status"] != "published":
            raise HTTPException(
                status_code=423,
                detail={"code": "KB_QUARANTINED", "message": "知识库处于隔离状态，不能创建生产任务。"},
            )
        drifted = snapshot_service.raw_source_config_drift(head, knowledge_base.raw_sources)
        if drifted:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "RAW_SOURCE_CONFIG_CHANGED",
                    "message": "Raw Source 配置与当前正式版本不一致，请先完成受控的知识库更新。",
                },
            )

        skill_name = "wiki-ingest" if payload.operation == "ingest" else "wiki-update"
        from .agent_runtime import RuntimeConfigError, get_runtime
        try:
            active_runtime = get_runtime()
            require_skills = active_runtime.require_skills
            runtime_id = active_runtime.runtime_id
        except RuntimeConfigError:
            require_skills = True
            runtime_id = "trae-acp"
        if require_skills:
            skill = discover_skill(skill_name)
            if skill["status"] != "available" or not skill.get("fingerprint"):
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "PRODUCTION_SKILL_UNAVAILABLE",
                        "message": f"{skill_name} Skill 不可用：{skill['message']}",
                    },
                )
            skill_fingerprint = skill["fingerprint"]
        else:
            skill_fingerprint = hashlib.sha256(
                f"runtime-no-skill:{runtime_id}:{skill_name}".encode("utf-8")
            ).hexdigest()

        catalog = None
        with tempfile.TemporaryDirectory(prefix="engineer-wiki-raw-pin-") as temporary:
            try:
                catalog = build_raw_catalog(
                    knowledge_base,
                    settings.workspace_root,
                    Path(temporary) / "catalog",
                )
                raw_source_ids = sorted(catalog.sources)
                configured_source_ids = sorted(source.id for source in knowledge_base.raw_sources)
                if raw_source_ids != configured_source_ids:
                    raise RawSnapshotError("Raw Catalog 与当前配置的来源集合不一致")
                if payload.expected_raw_revisions is not None:
                    published_source_ids = set(
                        head["dependency_manifest"].get("raw_source_ids", [])
                    )
                    if set(payload.expected_raw_revisions) != published_source_ids:
                        raise HTTPException(
                            status_code=422,
                            detail={
                                "code": "EXPECTED_RAW_REVISIONS_INVALID",
                                "message": "Expected Raw Revision 集合必须完整对应当前正式 Snapshot 的 Raw 依赖。",
                            },
                        )
                    changed_sources = [
                        source_id
                        for source_id, expected_revision in payload.expected_raw_revisions.items()
                        if source_id not in catalog.sources
                        or catalog.sources[source_id].revision != expected_revision
                    ]
                    if changed_sources:
                        raise HTTPException(
                            status_code=409,
                            detail={
                                "code": "RAW_REVISION_CHANGED",
                                "message": "Raw Source Revision 自影响分析后发生变化，请重新分析后再提交。",
                                "source_ids": sorted(changed_sources),
                            },
                        )
                revision_set_id = job_input_revision_set_id(
                    knowledge_base,
                    catalog.manifest,
                    settings.workspace_root,
                )
            finally:
                if catalog is not None:
                    cleanup_raw_snapshot(catalog.root)

        latest_settings, latest_knowledge_base = _load_configured_knowledge_base(
            payload.knowledge_base_id
        )
        if (
            latest_settings.workspace_root != settings.workspace_root
            or latest_knowledge_base.model_dump(mode="json")
            != knowledge_base.model_dump(mode="json")
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "RAW_SOURCE_CONFIG_CHANGED",
                    "message": "任务准备期间 Raw Source 或知识库配置发生变化，请重新提交。",
                },
            )
        _require_kb_permission(principal, payload.knowledge_base_id, "kb.produce")
        _require_raw_source_grants(principal, knowledge_base)

        jobs = ProductionJobStore(run_store)
        job, created = jobs.create_job(
            payload,
            owner_id=principal.principal_id,
            raw_source_ids=raw_source_ids,
            job_input_revision_set_id=revision_set_id,
            skill_fingerprint=skill_fingerprint,
            expected_base_snapshot_id=(
                payload.expected_base_snapshot_id
                if payload.expected_base_snapshot_id is not None
                else head["current_snapshot_id"]
            ),
            expected_base_release_sequence=(
                payload.expected_base_release_sequence
                if payload.expected_base_release_sequence is not None
                else head["release_sequence"]
            ),
        )
        runner_available = jobs.worker_available()
        return {
            **job,
            "created": created,
            "runner_available": runner_available,
            "message": (
                "任务已持久化并固定正式基线、Raw Revision Set 与 Skill 指纹。"
                if runner_available
                else "任务已排队并固定正式基线、Raw Revision Set 与 Skill 指纹；当前没有在线 Production Worker，不会自动执行。"
            ),
        }
    except HTTPException:
        raise
    except SnapshotError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": str(error)},
        ) from error
    except (RawSnapshotError, ValueError) as error:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "RAW_SOURCE_SNAPSHOT_FAILED",
                "message": "无法安全固定当前 Raw Source Revision，请检查来源可读性和配置后重试。",
            },
        ) from error
    except (IdempotencyConflict, RunStateConflict, RunNotFound) as error:
        raise _run_store_http_error(error) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/production-jobs")
def list_production_jobs(
    knowledge_base_id: str,
    limit: int = Query(default=50, ge=1, le=100),
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings, _ = _load_configured_knowledge_base(knowledge_base_id)
    _require_production_jobs_permission(principal, knowledge_base_id)
    jobs = ProductionJobStore(_load_run_store(settings))
    try:
        return {
            "knowledge_base_id": knowledge_base_id,
            "jobs": jobs.list_jobs(knowledge_base_id, owner_id=principal.principal_id, limit=limit),
        }
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/production-jobs/{job_id}")
def get_production_job(
    job_id: str,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings = Settings.from_project()
    jobs = ProductionJobStore(_load_run_store(settings))
    try:
        job = jobs.get_job(job_id, owner_id=principal.principal_id)
        _require_production_job_permission(principal, job)
        return {**job, "runner_available": jobs.worker_available()}
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/production-jobs/{job_id}/events")
def get_production_job_events(
    job_id: str,
    cursor: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings = Settings.from_project()
    jobs = ProductionJobStore(_load_run_store(settings))
    try:
        job = jobs.get_job(job_id, owner_id=principal.principal_id)
        _require_production_job_permission(principal, job)
        return jobs.list_events(job_id, owner_id=principal.principal_id, cursor=cursor, limit=limit)
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.post("/api/v1/production-jobs/{job_id}/cancel")
def cancel_production_job(
    job_id: str,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings = Settings.from_project()
    run_store = _load_run_store(settings)
    supervisor = ProductionProcessSupervisor(run_store)
    jobs = ProductionJobStore(run_store, stop_verifier=supervisor.stop_attempt)
    try:
        job = jobs.get_job(job_id, owner_id=principal.principal_id)
        _require_production_job_permission(principal, job)
        if job["operation"] == "import" and job["status"] == "freezing":
            raise HTTPException(
                status_code=409,
                detail={"code": "IMPORT_FREEZE_IN_PROGRESS", "message": "Re-import 冻结期间不能取消；请等待冻结结果。"},
            )
        result = jobs.request_cancel(job_id, owner_id=principal.principal_id)
        if (
            result["operation"] != "import"
            and result["status"] == "interrupted"
            and result.get("cancel_requested_at") is not None
        ):
            return jobs.finalize_cancel_after_stop(
                job_id,
                owner_id=principal.principal_id,
            )
        return result
    except (RunStateConflict, RunNotFound) as error:
        raise _run_store_http_error(error) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.post("/api/v1/production-jobs/{job_id}/retry", status_code=202)
def retry_production_job(
    job_id: str,
    payload: ProductionJobRetryRequest,
    request: Request,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    """Retry an interrupted Job only after the OS Supervisor confirms process-tree exit."""
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    settings = Settings.from_project()
    run_store = _load_run_store(settings)
    supervisor = ProductionProcessSupervisor(run_store)
    jobs = ProductionJobStore(run_store, stop_verifier=supervisor.stop_attempt)
    try:
        job = jobs.get_job(job_id, owner_id=principal.principal_id)
        _require_production_job_permission(principal, job)
        return jobs.retry_job(
            job_id,
            owner_id=principal.principal_id,
            idempotency_key=payload.idempotency_key,
            actor=principal,
        )
    except (IdempotencyConflict, RunStateConflict, RunNotFound) as error:
        raise _run_store_http_error(error) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/candidates")
def list_review_candidates(
    knowledge_base_id: str,
    response: Response,
    status: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=50, ge=1, le=100),
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings, knowledge_base = _load_configured_knowledge_base(knowledge_base_id)
    _require_kb_permission(principal, knowledge_base_id, "kb.review")
    try:
        service = PublicationService(
            _load_run_store(settings), settings.workspace_root, knowledge_base,
        )
        candidates = service.list_candidates(principal, status=status, limit=limit)
        response.headers["Cache-Control"] = "no-store"
        return {"knowledge_base_id": knowledge_base_id, "candidates": candidates}
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    except SnapshotError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": str(error)},
        ) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/publishable-candidates")
def list_publishable_candidates(
    knowledge_base_id: str,
    response: Response,
    limit: int = Query(default=50, ge=1, le=100),
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    """List approved, current-base Candidate summaries for Publishers only."""
    settings, knowledge_base = _load_configured_knowledge_base(knowledge_base_id)
    _require_kb_permission(principal, knowledge_base_id, "kb.publish")
    try:
        service = PublicationService(
            _load_run_store(settings), settings.workspace_root, knowledge_base,
        )
        candidates = service.list_publishable_candidates(principal, limit=limit)
        response.headers["Cache-Control"] = "no-store"
        return {"knowledge_base_id": knowledge_base_id, "candidates": candidates}
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    except SnapshotError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": str(error)},
        ) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/candidates/{candidate_id}")
def get_review_candidate(
    candidate_id: str,
    response: Response,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings = Settings.from_project()
    try:
        with _load_run_store(settings)._connection() as connection:
            row = connection.execute(
                """SELECT knowledge_base_id FROM production_jobs
                   WHERE job_id=(SELECT job_id FROM candidates WHERE candidate_id=?)""",
                (candidate_id,),
            ).fetchone()
        if row is None:
            raise RunNotFound("Candidate 不存在")
        _, knowledge_base = _load_configured_knowledge_base(row["knowledge_base_id"])
        service = PublicationService(
            _load_run_store(settings), settings.workspace_root, knowledge_base,
        )
        result = service.get_candidate(candidate_id, principal)
        response.headers["Cache-Control"] = "no-store"
        return result
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    except SnapshotError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": str(error)},
        ) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.post("/api/v1/candidates/{candidate_id}/review-decisions")
def create_candidate_review_decision(
    candidate_id: str,
    payload: ReviewDecisionRequest,
    request: Request,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    settings = Settings.from_project()
    try:
        with _load_run_store(settings)._connection() as connection:
            row = connection.execute(
                """SELECT knowledge_base_id FROM production_jobs
                   WHERE job_id=(SELECT job_id FROM candidates WHERE candidate_id=?)""",
                (candidate_id,),
            ).fetchone()
        if row is None:
            raise RunNotFound("Candidate 不存在")
        _, knowledge_base = _load_configured_knowledge_base(row["knowledge_base_id"])
        service = PublicationService(
            _load_run_store(settings), settings.workspace_root, knowledge_base,
        )
        return service.submit_review_decision(candidate_id, principal, payload)
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    except SnapshotError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": str(error)},
        ) from error
    except (IdempotencyConflict, RunStateConflict, RunNotFound) as error:
        raise _run_store_http_error(error) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail={"code": "INVALID_REVIEW_DECISION", "message": str(error)}) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.post("/api/v1/candidates/{candidate_id}/publish")
def publish_candidate(
    candidate_id: str,
    payload: PublishRequest,
    request: Request,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    settings = Settings.from_project()
    try:
        with _load_run_store(settings)._connection() as connection:
            row = connection.execute(
                """SELECT knowledge_base_id FROM production_jobs
                   WHERE job_id=(SELECT job_id FROM candidates WHERE candidate_id=?)""",
                (candidate_id,),
            ).fetchone()
        if row is None:
            raise RunNotFound("Candidate 不存在")
        _, knowledge_base = _load_configured_knowledge_base(row["knowledge_base_id"])
        service = PublicationService(
            _load_run_store(settings), settings.workspace_root, knowledge_base,
        )
        return service.publish(candidate_id, principal, payload)
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    except SnapshotError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": str(error)},
        ) from error
    except (IdempotencyConflict, RunStateConflict, RunNotFound) as error:
        raise _run_store_http_error(error) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/releases")
def list_knowledge_base_releases(
    knowledge_base_id: str,
    response: Response,
    limit: int = Query(default=100, ge=1, le=500),
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings, knowledge_base = _load_configured_knowledge_base(knowledge_base_id)
    _require_kb_permission(principal, knowledge_base_id, "kb.read")
    acl = _authorization_store()
    is_privileged = (
        principal.is_system_admin
        or acl.has_kb_permission(principal, knowledge_base_id, "kb.publish")
        or acl.has_kb_permission(principal, knowledge_base_id, "kb.review")
    )
    if not is_privileged:
        # Plain readers must satisfy published visibility isolation before inspecting release history.
        _load_reader_knowledge_base(knowledge_base_id, principal)
    try:
        service = PublicationService(
            _load_run_store(settings), settings.workspace_root, knowledge_base,
        )
        result = service.list_releases(limit=limit)
        response.headers["Cache-Control"] = "no-store"
        return result
    except SnapshotError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": str(error)},
        ) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.post("/api/v1/knowledge-bases/{knowledge_base_id}/rollback")
def rollback_knowledge_base(
    knowledge_base_id: str,
    payload: RollbackRequest,
    request: Request,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    _require_kb_permission(principal, knowledge_base_id, "kb.publish")
    settings, knowledge_base = _load_configured_knowledge_base(knowledge_base_id)
    try:
        service = PublicationService(
            _load_run_store(settings), settings.workspace_root, knowledge_base,
        )
        return service.rollback(principal, payload)
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    except SnapshotError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": str(error)},
        ) from error
    except (IdempotencyConflict, RunStateConflict, RunNotFound) as error:
        raise _run_store_http_error(error) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/admin/users")
def list_admin_users(
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    _require_system_admin(actor)
    return {"users": _auth_store().list_users()}


@app.post("/api/v1/admin/users", status_code=201)
def create_admin_user(
    payload: CreateUserRequest, request: Request,
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    _require_system_admin(actor)
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    try:
        user = _auth_store().create_user(
            payload.username,
            payload.password,
            actor_principal_id=actor.principal_id,
            reason=payload.reason,
            display_name=payload.display_name,
            is_admin=payload.is_admin,
        )
    except AuthenticationError as error:
        raise HTTPException(
            status_code=409,
            detail={"code": "USER_ALREADY_EXISTS", "message": str(error)},
        ) from error
    except ValueError as error:
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_USER", "message": str(error)},
        ) from error
    return {"user": user}


@app.patch("/api/v1/admin/users/{user_id}")
def update_admin_user(
    user_id: str, payload: UserEnabledRequest, request: Request,
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    _require_system_admin(actor)
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    if not re.fullmatch(r"user_[0-9a-f]{32}", user_id):
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND"})
    try:
        user = _auth_store().set_user_enabled(
            user_id,
            payload.enabled,
            actor_principal_id=actor.principal_id,
            reason=payload.reason,
        )
    except AuthenticationError as error:
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND"}) from error
    except ValueError as error:
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_USER_STATE", "message": str(error)},
        ) from error
    return {"user": user}


@app.post("/api/v1/admin/users/{user_id}/password-reset")
def reset_admin_user_password(
    user_id: str, payload: PasswordResetRequest, request: Request,
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    _require_system_admin(actor)
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    if not re.fullmatch(r"user_[0-9a-f]{32}", user_id):
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND"})
    try:
        user = _auth_store().reset_password(
            user_id,
            payload.password,
            actor_principal_id=actor.principal_id,
            reason=payload.reason,
        )
    except AuthenticationError as error:
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND"}) from error
    except ValueError as error:
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_PASSWORD", "message": str(error)},
        ) from error
    return {"user": user, "sessions_revoked": True}


@app.get("/api/v1/admin/audit-events")
def get_authorization_audit_events(
    limit: int = Query(default=100, ge=1, le=500),
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    _require_system_admin(actor)
    return {"events": _authorization_store().list_audit_events(limit)}


@app.get("/api/v1/admin/knowledge-bases/{knowledge_base_id}/access")
def get_knowledge_base_access_matrix(
    knowledge_base_id: str,
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    """Return safe per-user roles, raw.read grants, and special permissions for one KB."""
    try:
        _authorization_store().require_manage(actor, knowledge_base_id, permission="kb.manage_roles")
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    _, kb = _load_configured_knowledge_base(knowledge_base_id)
    configured_sources = [
        {"id": source.id, "adapter": source.adapter, "ref": source.ref}
        for source in kb.raw_sources
    ]
    try:
        return _authorization_store().list_kb_access(actor, knowledge_base_id, configured_sources)
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error


@app.put("/api/v1/admin/knowledge-bases/{knowledge_base_id}/principals/{user_id}/roles")
def assign_knowledge_base_role(
    knowledge_base_id: str, user_id: str, payload: RoleAssignmentRequest, request: Request,
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    try:
        _authorization_store().require_manage(actor, knowledge_base_id, permission="kb.manage_roles")
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    _, kb = _load_configured_knowledge_base(knowledge_base_id)
    if not re.fullmatch(r"user_[0-9a-f]{32}", user_id):
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND"})
    try:
        _authorization_store().grant_role(actor, user_id, knowledge_base_id, payload.role, payload.reason)
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail={"code": "INVALID_AUTHORIZATION", "message": str(error)}) from error
    return {"assigned": True, "user_id": user_id, "knowledge_base_id": kb.knowledge_base_id, "role": payload.role}


@app.delete("/api/v1/admin/knowledge-bases/{knowledge_base_id}/principals/{user_id}/roles/{role}")
def revoke_knowledge_base_role(
    knowledge_base_id: str, user_id: str, role: str, request: Request,
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    try:
        _authorization_store().require_manage(actor, knowledge_base_id, permission="kb.manage_roles")
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    _load_configured_knowledge_base(knowledge_base_id)
    if not re.fullmatch(r"user_[0-9a-f]{32}", user_id):
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND"})
    try:
        revoked = _authorization_store().revoke_role(actor, user_id, knowledge_base_id, role)
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail={"code": "INVALID_AUTHORIZATION", "message": str(error)}) from error
    return {"revoked": revoked, "user_id": user_id, "knowledge_base_id": knowledge_base_id, "role": role}


@app.put("/api/v1/admin/knowledge-bases/{knowledge_base_id}/principals/{user_id}/raw-sources/{raw_source_id}")
def grant_raw_source_read(
    knowledge_base_id: str, user_id: str, raw_source_id: str, payload: RawGrantRequest,
    request: Request, actor: Principal = Depends(_authenticated_principal),
) -> dict:
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    try:
        _authorization_store().require_manage(actor, knowledge_base_id, permission="kb.manage_raw_grants")
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    _, kb = _load_configured_knowledge_base(knowledge_base_id)
    if raw_source_id not in {source.id for source in kb.raw_sources}:
        raise HTTPException(status_code=404, detail={"code": "RAW_SOURCE_NOT_ALLOWLISTED"})
    if not re.fullmatch(r"user_[0-9a-f]{32}", user_id):
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND"})
    try:
        _authorization_store().grant_raw_read(
            actor, user_id, knowledge_base_id, raw_source_id, payload.reason
        )
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    except ValueError as error:
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND"}) from error
    return {"granted": True, "user_id": user_id, "knowledge_base_id": knowledge_base_id,
            "raw_source_id": raw_source_id, "permission": "raw.read"}


@app.delete("/api/v1/admin/knowledge-bases/{knowledge_base_id}/principals/{user_id}/raw-sources/{raw_source_id}")
def revoke_raw_source_read(
    knowledge_base_id: str, user_id: str, raw_source_id: str, request: Request,
    reason: str = Query(..., min_length=1, max_length=1000),
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    try:
        _authorization_store().require_manage(actor, knowledge_base_id, permission="kb.manage_raw_grants")
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    _, kb = _load_configured_knowledge_base(knowledge_base_id)
    if raw_source_id not in {source.id for source in kb.raw_sources}:
        raise HTTPException(status_code=404, detail={"code": "RAW_SOURCE_NOT_ALLOWLISTED"})
    if not re.fullmatch(r"user_[0-9a-f]{32}", user_id):
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND"})
    try:
        revoked = _authorization_store().revoke_raw_read(actor, user_id, knowledge_base_id, raw_source_id, reason)
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail={"code": "INVALID_AUTHORIZATION", "message": str(error)}) from error
    return {"revoked": revoked, "user_id": user_id, "knowledge_base_id": knowledge_base_id,
            "raw_source_id": raw_source_id, "permission": "raw.read"}


@app.put("/api/v1/admin/knowledge-bases/{knowledge_base_id}/principals/{user_id}/permissions")
def grant_special_knowledge_base_permission(
    knowledge_base_id: str, user_id: str, payload: SpecialPermissionRequest,
    request: Request, actor: Principal = Depends(_authenticated_principal),
) -> dict:
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    try:
        _authorization_store().require_manage(actor, knowledge_base_id, require_system_admin=True)
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    _load_configured_knowledge_base(knowledge_base_id)
    if not re.fullmatch(r"user_[0-9a-f]{32}", user_id):
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND"})
    try:
        _authorization_store().grant_special_permission(
            actor, user_id, knowledge_base_id, payload.permission, payload.reason
        )
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail={"code": "INVALID_AUTHORIZATION", "message": str(error)}) from error
    return {"granted": True, "user_id": user_id, "knowledge_base_id": knowledge_base_id,
            "permission": payload.permission}


@app.delete("/api/v1/admin/knowledge-bases/{knowledge_base_id}/principals/{user_id}/permissions/{permission}")
def revoke_special_knowledge_base_permission(
    knowledge_base_id: str, user_id: str, permission: str, request: Request,
    reason: str = Query(..., min_length=1, max_length=1000),
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    try:
        _authorization_store().require_manage(actor, knowledge_base_id, require_system_admin=True)
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    _load_configured_knowledge_base(knowledge_base_id)
    if not re.fullmatch(r"user_[0-9a-f]{32}", user_id):
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND"})
    try:
        revoked = _authorization_store().revoke_special_permission(
            actor, user_id, knowledge_base_id, permission, reason
        )
    except AuthorizationDenied as error:
        raise _authorization_error(error) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail={"code": "INVALID_AUTHORIZATION", "message": str(error)}) from error
    return {"revoked": revoked, "user_id": user_id, "knowledge_base_id": knowledge_base_id,
            "permission": permission}


@app.middleware("http")
async def prevent_private_response_caching(request: Request, call_next):
    response = await call_next(request)
    # API responses may contain user-, role-, or Raw-grant-scoped data.
    # Default the whole versioned API to private/no-store so newly added
    # Reader routes cannot accidentally bypass a path allowlist.
    if request.url.path.startswith("/api/v1/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers.add_vary_header("Cookie")
    return response


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/chat-status")
def chat_status(
    knowledge_base_id: str,
    principal: Principal = Depends(_principal_dependency),
) -> dict[str, bool]:
    settings, _ = _load_reader_knowledge_base(knowledge_base_id, principal)
    _require_kb_permission(principal, knowledge_base_id)
    try:
        return {"runner_available": _load_run_store(settings).query_worker_available()}
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/chats")
def list_chats(
    knowledge_base_id: str,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings, _ = _load_reader_knowledge_base(knowledge_base_id, principal)
    _require_kb_permission(principal, knowledge_base_id)
    try:
        store = _load_run_store(settings)
        _, kb = _load_reader_knowledge_base(knowledge_base_id, principal)
        visible_chats = []
        for chat in store.list_chats(knowledge_base_id, owner_id=principal.principal_id):
            try:
                _require_snapshot_access(
                    principal, settings, kb, store,
                    chat.get("snapshot_id"), chat.get("visibility_manifest_id"),
                )
            except HTTPException as error:
                if error.status_code == 403:
                    continue
                raise
            visible_chats.append(chat)
        return {"chats": visible_chats}
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/deepquery-sessions")
def list_deepquery_sessions(
    knowledge_base_id: str,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings, _ = _load_reader_knowledge_base(knowledge_base_id, principal)
    _require_kb_permission(principal, knowledge_base_id)
    try:
        store = _load_run_store(settings)
        store.interrupt_expired_leases()
        sessions = store.list_deepquery_sessions(
            knowledge_base_id, owner_id=principal.principal_id
        )
        visible_sessions = []
        denied_error: HTTPException | None = None
        for summary in sessions:
            session = store.get_deepquery_session(
                knowledge_base_id, summary["session_id"], owner_id=principal.principal_id
            )
            try:
                _require_deepquery_session_access(principal, store, session)
            except HTTPException as error:
                if error.status_code == 403:
                    denied_error = denied_error or error
                    continue
                raise
            visible_sessions.append(summary)
        if not visible_sessions and denied_error is not None:
            raise denied_error
        return {"sessions": visible_sessions}
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/deepquery-sessions/{session_id}")
def get_deepquery_session(
    knowledge_base_id: str,
    session_id: str,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings, _ = _load_reader_knowledge_base(knowledge_base_id, principal)
    _require_kb_permission(principal, knowledge_base_id)
    try:
        store = _load_run_store(settings)
        store.interrupt_expired_leases()
        session = store.get_deepquery_session(
            knowledge_base_id, session_id, owner_id=principal.principal_id
        )
        _require_deepquery_session_access(principal, store, session)
        return session
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.post("/api/v1/knowledge-bases/{knowledge_base_id}/chats", status_code=201)
def create_chat(
    knowledge_base_id: str,
    request: ChatCreateRequest,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings, kb = _load_reader_knowledge_base(knowledge_base_id, principal)
    _require_kb_permission(principal, knowledge_base_id)
    try:
        snapshot = load_snapshot_data(kb, settings.workspace_root)
        if snapshot["snapshot_id"] != request.snapshot_id:
            raise RunStateConflict("Wiki 快照已变化，请刷新", "CHAT_SNAPSHOT_CHANGED")
        store = _load_run_store(settings)
        head = SnapshotService(store, settings.workspace_root).get_head(knowledge_base_id)
        visibility_manifest_id = None
        if head is not None:
            if head["current_snapshot_id"] != request.snapshot_id:
                raise RunStateConflict("Published Wiki 快照已变化，请刷新", "CHAT_SNAPSHOT_CHANGED")
            visibility_manifest_id = head["current_visibility_manifest_id"]
        elif kb.raw_sources:
            raise RunStateConflict("Raw-enabled Knowledge Base 必须先完成受控 Initial Import", "KB_NOT_IMPORTED")
        return store.create_chat(
            knowledge_base_id, request.snapshot_id,
            visibility_manifest_id=visibility_manifest_id,
            owner_id=principal.principal_id,
        )
    except SnapshotError as error:
        raise HTTPException(status_code=error.status_code, detail={"code": error.code, "message": str(error)}) from error
    except ReaderError as error:
        raise _reader_error(error) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/chats/{chat_id}")
def get_chat(
    chat_id: str,
    after_turn: int = Query(default=0, ge=0, le=100),
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    store = _load_run_store(Settings.from_project())
    try:
        store.interrupt_expired_leases()
        chat = store.get_chat(chat_id, after_turn=after_turn, owner_id=principal.principal_id)
        _require_kb_permission(principal, chat["knowledge_base_id"])
        settings, kb = _load_reader_knowledge_base(chat["knowledge_base_id"], principal)
        _require_snapshot_access(
            principal, settings, kb, store,
            chat.get("snapshot_id"), chat.get("visibility_manifest_id"),
        )
        return {**chat, "runner_available": store.query_worker_available()}
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.post("/api/v1/runs", status_code=202)
def create_run(
    request: RunCreateRequest | DeepQueryRunCreateRequest,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings, knowledge_base, configured_kb = _load_reader_knowledge_base(
        request.knowledge_base_id, principal, include_configured=True
    )
    _require_kb_permission(principal, request.knowledge_base_id)
    if request.operation == "deepquery":
        _require_raw_source_grants(principal, knowledge_base)
    store = _load_run_store(settings)
    owner_id = principal.principal_id
    try:
        store.interrupt_expired_leases()
        existing = store.find_idempotent_run(request, owner_id=owner_id)
        if existing is not None:
            _require_run_access(principal, store, existing)
            available = (
                store.query_worker_available() if request.operation == "query"
                else store.deepquery_worker_available()
            )
            return {
                **existing,
                "created": False,
                "runner_available": available,
                "message": _RUNNER_NOT_CONNECTED_MESSAGE if request.operation == "query"
                    else "TRAE ACP DeepQuery Worker 由管理员独立启动。",
            }

        if request.operation == "query":
            chat = store.get_chat(
                request.input.chat_id, owner_id=owner_id
            )
            if chat["knowledge_base_id"] != request.knowledge_base_id or chat["snapshot_id"] != request.input.snapshot_id:
                raise RunStateConflict("Query 必须沿用所属 Chat 的固定 Wiki Snapshot", "CHAT_SNAPSHOT_CHANGED")
            _require_snapshot_access(
                principal, settings, knowledge_base, store,
                chat.get("snapshot_id"), chat.get("visibility_manifest_id"),
            )

        if request.operation == "deepquery":
            readiness = deepquery_status(knowledge_base, settings.workspace_root)
            if not readiness["ready"]:
                raise RunStateConflict(readiness["message"], "DEEPQUERY_NOT_READY")
            wiki_snapshot = load_snapshot_data(
                knowledge_base, settings.workspace_root, use_cache=False
            )
            if request.input.snapshot_id != wiki_snapshot["snapshot_id"]:
                raise RunStateConflict("Wiki 快照已变化，请刷新后重新提交 DeepQuery", "CHAT_SNAPSHOT_CHANGED")
            head = SnapshotService(store, settings.workspace_root).get_head(request.knowledge_base_id)
            if head is not None and head["current_snapshot_id"] != request.input.snapshot_id:
                raise RunStateConflict("DeepQuery 必须绑定当前 Published Wiki Snapshot", "HISTORICAL_VISIBILITY_UNAVAILABLE")
            visibility_manifest_id = head["current_visibility_manifest_id"] if head is not None else None
        else:
            visibility_manifest_id = None
        if request.operation == "query":
            run, created = store.create_run(
                request,
                config_snapshot=configured_kb.model_dump(mode="json"), owner_id=owner_id,
            )
        else:
            config_snapshot = configured_kb.model_dump(mode="json")
            config_snapshot["_authorization"] = {
                "principal_id": principal.principal_id,
                "raw_source_ids": sorted(source.id for source in configured_kb.raw_sources),
            }
            run, created = store.create_deepquery_run(
                request,
                config_snapshot=config_snapshot,
                visibility_manifest_id=visibility_manifest_id,
                owner_id=owner_id,
            )
    except SnapshotError as error:
        raise HTTPException(status_code=error.status_code, detail={"code": error.code, "message": str(error)}) from error
    except ReaderError as error:
        raise _reader_error(error) from error
    except (IdempotencyConflict, RunStateConflict, RunNotFound) as error:
        raise _run_store_http_error(error) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error
    return {
        **run,
        "created": created,
        "runner_available": (
            store.query_worker_available() if request.operation == "query"
            else store.deepquery_worker_available()
        ),
        "message": _RUNNER_NOT_CONNECTED_MESSAGE if request.operation == "query"
            else "TRAE ACP DeepQuery Worker 由管理员独立启动。",
    }


@app.get("/api/v1/runs/{run_id}")
def get_run(
    run_id: str,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings = Settings.from_project()
    store = _load_run_store(settings)
    try:
        store.interrupt_expired_leases()
        run = store.get_run(run_id, owner_id=principal.principal_id)
        _require_run_access(principal, store, run)
        return {
            **run,
            "runner_available": (
                store.query_worker_available() if run["operation"] == "query"
                else store.deepquery_worker_available() if run["operation"] == "deepquery"
                else False
            ),
            "message": _RUNNER_NOT_CONNECTED_MESSAGE if run["operation"] == "query"
                else _DEEPQUERY_RUNNER_MESSAGE if run["operation"] == "deepquery" else "",
        }
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/runs/{run_id}/citations/{page_id}")
def get_historical_run_citation(
    run_id: str,
    page_id: str,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    """Resolve a Query citation only from the immutable Wiki version bound to its Run."""
    if not isinstance(page_id, str) or not page_id or len(page_id) > 256 or any(ord(ch) < 32 for ch in page_id):
        raise HTTPException(status_code=404, detail={"code": "CITATION_NOT_FOUND"})
    settings = Settings.from_project()
    store = _load_run_store(settings)
    try:
        run = store.get_run(run_id, owner_id=principal.principal_id)
        _require_run_access(principal, store, run)
        if run["operation"] != "query" or run["execution_status"] != "completed":
            raise HTTPException(status_code=404, detail={"code": "CITATION_NOT_FOUND"})
        result = run.get("query_result")
        if not isinstance(result, dict) or not isinstance(result.get("citations"), list):
            raise HTTPException(status_code=404, detail={"code": "CITATION_NOT_FOUND"})
        citation = next(
            (item for item in result["citations"]
             if isinstance(item, dict) and item.get("page_id") == page_id),
            None,
        )
        if (
            citation is None
            or citation.get("snapshot_id") != run.get("wiki_snapshot_id")
            or citation.get("visibility_manifest_id") != run.get("visibility_manifest_id")
        ):
            raise HTTPException(status_code=404, detail={"code": "CITATION_NOT_FOUND"})
        _, kb = _load_reader_knowledge_base(run["knowledge_base_id"], principal)
        if not run.get("visibility_manifest_id"):
            raise HTTPException(status_code=403, detail={"code": "HISTORICAL_VISIBILITY_UNAVAILABLE"})
        historical_path = SnapshotService(store, settings.workspace_root).wiki_relative_path(
            run["knowledge_base_id"], run["wiki_snapshot_id"]
        )
        historical_kb = kb.model_copy(update={"path": historical_path})
        snapshot = load_snapshot_data(
            historical_kb, settings.workspace_root, use_cache=False
        )
        if snapshot["snapshot_id"] != run["wiki_snapshot_id"]:
            raise HTTPException(status_code=404, detail={"code": "CITATION_NOT_FOUND"})
        page = snapshot["page_details"].get(page_id)
        if page is None:
            raise HTTPException(status_code=404, detail={"code": "CITATION_NOT_FOUND"})
        return {
            "run_id": run_id,
            "knowledge_base_id": run["knowledge_base_id"],
            "snapshot_id": run["wiki_snapshot_id"],
            "visibility_manifest_id": run["visibility_manifest_id"],
            "page": page,
        }
    except RunNotFound as error:
        raise HTTPException(status_code=404, detail={"code": "RUN_NOT_FOUND"}) from error
    except SnapshotError as error:
        raise HTTPException(status_code=403, detail={"code": "HISTORICAL_VISIBILITY_INVALID"}) from error
    except ReaderError as error:
        raise HTTPException(status_code=404, detail={"code": "CITATION_NOT_FOUND"}) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/runs/{run_id}/evidence/{evidence_id}")
def get_deepquery_evidence_preview(
    run_id: str,
    evidence_id: str,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    """Return only the bounded excerpt retained from this completed Run's verified snapshot."""
    if not re.fullmatch(r"[0-9a-f]{64}", evidence_id):
        raise HTTPException(status_code=404, detail={"code": "EVIDENCE_NOT_FOUND"})
    settings = Settings.from_project()
    store = _load_run_store(settings)
    try:
        run = store.get_run(run_id, owner_id=principal.principal_id)
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error
    _require_kb_permission(principal, run["knowledge_base_id"])
    if run["operation"] != "deepquery":
        raise HTTPException(status_code=404, detail={"code": "EVIDENCE_NOT_FOUND"})
    if run["execution_status"] != "completed" or not isinstance(run.get("query_result"), dict):
        raise HTTPException(status_code=409, detail={"code": "EVIDENCE_NOT_READY"})
    citations = run["query_result"].get("citations", [])
    citation = next(
        (item for item in citations
         if isinstance(item, dict) and item.get("evidence_id") == evidence_id
         and item.get("verified") is True),
        None,
    )
    if citation is None:
        raise HTTPException(status_code=404, detail={"code": "EVIDENCE_NOT_FOUND"})
    _require_run_access(principal, store, run)
    _, current_kb = _load_reader_knowledge_base(run["knowledge_base_id"], principal)
    config = store.get_run_config_snapshot(run_id, owner_id=principal.principal_id)
    raw_sources = config.get("raw_sources")
    source_id = citation.get("source_id")
    if not isinstance(raw_sources, list) or not isinstance(source_id, str):
        raise HTTPException(
            status_code=403,
            detail={"code": "RAW_ACCESS_DENIED", "permission": "raw.read"},
        )
    pinned_source_ids = _pinned_run_raw_source_ids(config, principal)
    if source_id not in pinned_source_ids:
        raise HTTPException(
            status_code=403,
            detail={"code": "RAW_ACCESS_DENIED", "permission": "raw.read"},
        )
    pinned_source = next(
        (item for item in raw_sources if isinstance(item, dict) and item.get("id") == source_id),
        None,
    )
    current_sources = {
        source.id: source.model_dump(mode="json") for source in current_kb.raw_sources
    }
    if pinned_source is None or current_sources.get(source_id) != pinned_source:
        raise HTTPException(
            status_code=403,
            detail={"code": "RAW_ACCESS_DENIED", "permission": "raw.read"},
        )
    _require_raw_source_grants(principal, current_kb, {source_id})
    preview_lines = citation.get("preview_lines")
    preview_start = citation.get("preview_start")
    if (not isinstance(preview_lines, list) or not preview_lines
            or not all(isinstance(line, str) for line in preview_lines)
            or type(preview_start) is not int or preview_start < 1):
        raise HTTPException(status_code=404, detail={"code": "EVIDENCE_PREVIEW_UNAVAILABLE"})
    return {
        "run_id": run_id,
        "evidence_id": evidence_id,
        "source_id": citation["source_id"],
        "revision": citation["revision"],
        "path": citation["path"],
        "line_start": citation["line_start"],
        "line_end": citation["line_end"],
        "locator": citation.get("locator"),
        "content_type": citation.get("content_type", "text"),
        "document_kind": citation.get("document_kind"),
        "parser_version": citation.get("parser_version"),
        "file_sha256": citation["file_sha256"],
        "preview_start": preview_start,
        "preview_end": citation.get("preview_end"),
        "preview_lines": preview_lines,
        "preview_truncated": citation.get("preview_truncated", False),
        "verified": True,
    }


@app.get("/api/v1/runs/{run_id}/events")
def get_run_events(
    run_id: str,
    cursor: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings = Settings.from_project()
    store = _load_run_store(settings)
    try:
        store.interrupt_expired_leases()
        run = store.get_run(run_id, owner_id=principal.principal_id)
        _require_run_access(principal, store, run)
        return {
            **store.list_events(run_id, cursor=cursor, limit=limit, owner_id=principal.principal_id),
            "runner_available": (
                store.query_worker_available() if run["operation"] == "query"
                else store.deepquery_worker_available() if run["operation"] == "deepquery"
                else False
            ),
        }
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.post("/api/v1/runs/{run_id}/cancel")
def cancel_run(
    run_id: str,
    principal: Principal = Depends(_principal_dependency),
) -> dict:
    settings = Settings.from_project()
    store = _load_run_store(settings)
    try:
        store.interrupt_expired_leases()
        current = store.get_run(run_id, owner_id=principal.principal_id)
        _require_kb_permission(principal, current["knowledge_base_id"])
        try:
            _require_run_access(principal, store, current)
        except HTTPException as error:
            # Revoked Raw access must hide the result, but must not prevent its owner
            # from stopping an in-flight DeepQuery Worker.
            if error.status_code != 403 or current["operation"] != "deepquery":
                raise
            cancelled = store.request_cancel(run_id, owner_id=principal.principal_id)
            return {
                "run_id": run_id,
                "execution_status": cancelled["execution_status"],
                "cancel_requested_at": cancelled["cancel_requested_at"],
                "runner_available": store.deepquery_worker_available(),
                "message": "已请求取消；Raw 授权已撤销，调查结果不可读取。",
            }
        run = store.request_cancel(run_id, owner_id=principal.principal_id)
        available = (
            store.query_worker_available() if run["operation"] == "query"
            else store.deepquery_worker_available() if run["operation"] == "deepquery"
            else False
        )
        return {
            **run,
            "runner_available": available,
            "message": _RUNNER_NOT_CONNECTED_MESSAGE if run["operation"] == "query"
                else _DEEPQUERY_RUNNER_MESSAGE if run["operation"] == "deepquery" else "",
        }
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/{full_path:path}", include_in_schema=False)
def serve_built_frontend(full_path: str):
    """Serve prebuilt frontend/dist when launched in single-port `--serve-dist` mode."""
    if os.environ.get("ENGINEER_WIKI_SERVE_DIST") != "1":
        raise HTTPException(status_code=404, detail="Not Found")
    if "\x00" in full_path or full_path == "api" or full_path.startswith("api/"):
        raise HTTPException(status_code=404, detail="Not Found")
    try:
        dist_root = (Path(__file__).resolve().parents[2] / "frontend" / "dist").resolve(strict=True)
    except OSError:
        raise HTTPException(status_code=404, detail="Not Found")
    index_html = dist_root / "index.html"
    if index_html.is_symlink() or not index_html.is_file():
        raise HTTPException(status_code=404, detail="Not Found")
    if full_path:
        try:
            raw_candidate = dist_root / full_path
            if not raw_candidate.is_symlink():
                candidate = raw_candidate.resolve(strict=True)
                if candidate.is_relative_to(dist_root) and candidate.is_file():
                    return FileResponse(
                        candidate,
                        headers={"X-Content-Type-Options": "nosniff"},
                    )
        except (OSError, ValueError):
            pass
    return FileResponse(
        index_html,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-cache",
        },
    )
