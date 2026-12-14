from __future__ import annotations

import re
import sqlite3
import secrets

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from urllib.parse import urlsplit

from .config import load_config
from .settings import Settings
from .skill_discovery import discover_skills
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
from .local_auth import (
    AuthenticationError, CreateUserRequest, LocalAuthStore, LoginRateLimited,
    LoginRequest, PasswordResetRequest, UserEnabledRequest,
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

app = FastAPI(
    title="Engineer Wiki Web API",
    version="0.1.0",
    description="只读工程知识浏览与问答 API",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Content-Type", "X-CSRF-Token"],
)


@app.get("/api/v1/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "engineer-wiki-web"}


@app.get("/api/v1/skills")
def get_skill_status() -> dict:
    """Return user-level TRAE Skill file discovery; ACP load state is not observable."""
    return discover_skills()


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
def list_knowledge_bases(request: Request) -> dict:
    settings, result, entries = _load_catalog()
    principal = _request_principal(request)
    authorization = _authorization_store()
    visible = []
    for entry in entries:
        knowledge_base = entry["knowledge_base"]
        kb_id = knowledge_base["knowledge_base_id"]
        if principal is not None and not authorization.has_kb_permission(principal, kb_id, "kb.read"):
            continue
        visible.append({
            **_public_knowledge_base_payload(knowledge_base, principal),
            "validation": entry["validation"],
        })
    return {
        "config_status": result.status,
        "config_file": settings.config_display_path,
        "errors": result.errors,
        "knowledge_bases": visible,
    }


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}")
def get_knowledge_base(knowledge_base_id: str, request: Request) -> dict:
    settings, result, entries = _load_catalog()
    if result.config is None:
        raise HTTPException(
            status_code=503,
            detail={"config_status": result.status, "errors": result.errors},
        )

    principal = _require_kb_permission(request, knowledge_base_id, "kb.read")
    for entry in entries:
        if entry["knowledge_base"]["knowledge_base_id"] == knowledge_base_id:
            return {
                "config_file": settings.config_display_path,
                "knowledge_base": _public_knowledge_base_payload(entry["knowledge_base"], principal),
                "validation": entry["validation"],
            }
    raise HTTPException(status_code=404, detail="Knowledge Base 不存在")


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/deepquery-status")
def get_deepquery_status(knowledge_base_id: str, request: Request) -> dict:
    """Report only the Raw Sources visible to the authenticated Principal."""
    settings, knowledge_base = _load_reader_knowledge_base(knowledge_base_id)
    principal = _require_kb_permission(request, knowledge_base_id, "kb.read")
    knowledge_base = _knowledge_base_with_raw_grants(knowledge_base, principal)
    return deepquery_status(knowledge_base, settings.workspace_root)


def _load_reader_knowledge_base(knowledge_base_id: str):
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


def _reader_error(error: ReaderError) -> HTTPException:
    status_code = {
        "page_not_found": 404,
        "asset_not_found": 404,
        "invalid_page_id": 404,
        "invalid_asset_path": 422,
        "unsupported_asset_type": 415,
        "asset_too_large": 413,
        "snapshot_changed": 409,
    }.get(error.code, 409)
    return HTTPException(
        status_code=status_code,
        detail={"code": error.code, "message": str(error)},
    )


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/snapshot")
def get_snapshot(knowledge_base_id: str, request: Request) -> dict:
    settings, knowledge_base = _load_reader_knowledge_base(knowledge_base_id)
    _require_kb_permission(request, knowledge_base_id, "kb.read")
    try:
        return read_snapshot(knowledge_base, settings.workspace_root)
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
    request: Request,
    q: str = Query(...),
    limit: int = 20,
    offset: int = 0,
    snapshot_id: str | None = None,
) -> dict:
    settings, knowledge_base = _load_reader_knowledge_base(knowledge_base_id)
    _require_kb_permission(request, knowledge_base_id, "kb.read")
    try:
        if snapshot_id is not None and (
            not snapshot_id.strip()
            or len(snapshot_id) > 128
            or any(ord(char) < 32 for char in snapshot_id)
        ):
            raise SearchError("snapshot_id 参数无效", "invalid_query")
        snapshot = load_snapshot_data(knowledge_base, settings.workspace_root)
        if snapshot_id is not None and snapshot_id != snapshot["snapshot_id"]:
            raise SearchError(
                "Wiki 快照已变化，请刷新后重新搜索",
                "snapshot_changed",
            )
        return search_snapshot(
            knowledge_base,
            settings.workspace_root,
            snapshot,
            query=q,
            limit=limit,
            offset=offset,
        )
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
    request: Request,
    page_id: str | None = Query(None, max_length=128),
    direction: str = "both",
    depth: int = Query(1, ge=1, le=2),
    limit: int = Query(100, ge=1, le=200),
    snapshot_id: str | None = Query(None, max_length=128),
) -> dict:
    settings, knowledge_base = _load_reader_knowledge_base(knowledge_base_id)
    _require_kb_permission(request, knowledge_base_id, "kb.read")
    try:
        if snapshot_id is not None and (
            not snapshot_id.strip()
            or len(snapshot_id) > 128
            or any(ord(char) < 32 for char in snapshot_id)
        ):
            raise GraphError("snapshot_id 参数无效", "invalid_query")
        snapshot = load_snapshot_data(knowledge_base, settings.workspace_root)
        if snapshot_id is not None and snapshot_id != snapshot["snapshot_id"]:
            raise GraphError(
                "Wiki 快照 已变化，请刷新快照后重新获取图谱",
                "snapshot_changed",
            )
        return build_graph(
            knowledge_base,
            snapshot,
            page_id=page_id,
            direction=direction,
            depth=depth,
            limit=limit,
        )
    except ReaderError as error:
        raise _reader_error(error) from error
    except GraphError as error:
        raise _graph_error(error) from error


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/pages/{page_id}")
def get_page(knowledge_base_id: str, page_id: str, request: Request) -> dict:
    settings, knowledge_base = _load_reader_knowledge_base(knowledge_base_id)
    _require_kb_permission(request, knowledge_base_id, "kb.read")
    try:
        return read_page(knowledge_base, settings.workspace_root, page_id)
    except ReaderError as error:
        raise _reader_error(error) from error


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/assets")
def get_asset(
    knowledge_base_id: str,
    request: Request,
    page_id: str = Query(..., max_length=128),
    path: str = Query(..., min_length=1, max_length=1024),
    snapshot_id: str = Query(..., max_length=128),
    root_relative: bool = False,
) -> Response:
    settings, knowledge_base = _load_reader_knowledge_base(knowledge_base_id)
    _require_kb_permission(request, knowledge_base_id, "kb.read")
    try:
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
def open_session(request: Request) -> Response:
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
    cookie_name, _ = _auth_cookie_names(request)
    try:
        principal = _auth_store().resolve_principal(request.cookies.get(cookie_name))
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error
    if principal is None:
        raise HTTPException(status_code=401, detail={"code": "AUTHENTICATION_REQUIRED", "message": "请先登录"})
    return principal


def _authorization_store() -> AuthorizationStore:
    return AuthorizationStore(_load_run_store(Settings.from_project()))


def _request_principal(request: Request) -> Principal | None:
    authorization = _authorization_store()
    # Keep the pre-account read-only mode for an unbootstrapped installation.
    # Once any local account exists, all KB and Run APIs require a valid session.
    if not authorization.has_accounts():
        return None
    return _authenticated_principal(request)


def _require_kb_permission(
    request: Request, knowledge_base_id: str, permission: str = "kb.read",
) -> Principal | None:
    principal = _request_principal(request)
    if principal is not None:
        try:
            _authorization_store().require_kb_permission(principal, knowledge_base_id, permission)
        except AuthorizationDenied as error:
            raise _authorization_error(error) from error
    return principal


def _owner_id_for_request(request: Request, principal: Principal | None) -> str:
    if principal is None:
        return _browser_owner(request)
    return _load_run_store(Settings.from_project()).ensure_account_owner(principal.user_id)


def _knowledge_base_with_raw_grants(knowledge_base, principal: Principal | None):
    if principal is None:
        return knowledge_base
    authorization = _authorization_store()
    return knowledge_base.model_copy(update={
        "raw_sources": authorization.authorized_raw_sources(principal, knowledge_base)
    })


def _public_knowledge_base_payload(payload: dict, principal: Principal | None) -> dict:
    if principal is None:
        return payload
    authorization = _authorization_store()
    kb_id = payload["knowledge_base_id"]
    raw_sources = []
    for source in payload.get("raw_sources", []):
        if authorization.has_raw_read(principal, kb_id, source["id"]):
            raw_sources.append(source)
        else:
            # Source identity is useful for access administration; filesystem
            # locations and refs are not disclosed without raw.read.
            raw_sources.append({
                "id": source["id"], "adapter": source["adapter"],
                "location": None, "ref": None,
            })
    return {**payload, "raw_sources": raw_sources}


def _require_deepquery_result_access(
    principal: Principal | None, knowledge_base_id: str, run: dict,
) -> None:
    if principal is None or run.get("operation") != "deepquery":
        return
    result = run.get("query_result")
    if not isinstance(result, dict):
        return
    source_ids: set[str] = set()
    for collection in (result.get("raw_sources", []), result.get("citations", [])):
        if not isinstance(collection, list):
            raise HTTPException(status_code=403, detail={"code": "RAW_ACCESS_DENIED"})
        for item in collection:
            if not isinstance(item, dict) or not isinstance(item.get("source_id"), str):
                raise HTTPException(status_code=403, detail={"code": "RAW_ACCESS_DENIED"})
            source_ids.add(item["source_id"])
    authorization = _authorization_store()
    for source_id in source_ids:
        try:
            authorization.require_raw_read(principal, knowledge_base_id, source_id)
        except AuthorizationDenied as error:
            raise HTTPException(
                status_code=403, detail={"code": "RAW_ACCESS_DENIED", "permission": "raw.read"}
            ) from error


def _require_deepquery_session_access(
    principal: Principal | None, knowledge_base_id: str, session: dict,
) -> None:
    if principal is None:
        return
    runs = session.get("runs", [])
    if not isinstance(runs, list):
        raise HTTPException(status_code=403, detail={"code": "RAW_ACCESS_DENIED"})
    for run in runs:
        if isinstance(run, dict):
            _require_deepquery_result_access(principal, knowledge_base_id, run)


def _authorization_error(error: AuthorizationDenied) -> HTTPException:
    return HTTPException(
        status_code=403,
        detail={"code": "PERMISSION_DENIED", "permission": error.permission},
    )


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


@app.post("/api/v1/auth/login")
def login(payload: LoginRequest, request: Request) -> Response:
    _check_auth_origin(request)
    cookie_name, csrf_cookie_name = _auth_cookie_names(request)
    try:
        auth_store = _auth_store()
        session = auth_store.authenticate(
            payload.username, payload.password,
            request.client.host if request.client else "unknown",
        )
        previous_token = request.cookies.get(cookie_name)
        if previous_token and previous_token != session.session_token:
            auth_store.revoke_session(previous_token)
    except LoginRateLimited as error:
        raise HTTPException(
            status_code=429,
            detail={"code": "LOGIN_RATE_LIMITED", "message": str(error)},
            headers={"Retry-After": "300"},
        ) from error
    except AuthenticationError as error:
        raise HTTPException(
            status_code=401,
            detail={"code": "INVALID_CREDENTIALS", "message": "用户名或密码错误"},
        ) from error
    response = JSONResponse(
        {"authenticated": True, "setup_required": False, "user": session.user, "csrf_token": session.csrf_token},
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
        response = JSONResponse(
            {"authenticated": False, "setup_required": not _authorization_store().has_accounts()},
            headers={"Cache-Control": "no-store"},
        )
        response.delete_cookie(cookie_name, path="/")
        response.delete_cookie(csrf_cookie_name, path="/")
        return response
    csrf_token = request.cookies.get(csrf_cookie_name) or secrets.token_urlsafe(32)
    response = JSONResponse(
        {"authenticated": True, "setup_required": False, "user": user, "csrf_token": csrf_token},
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
        _load_reader_knowledge_base(knowledge_base_id)
        roles = _authorization_store().roles_for(principal, knowledge_base_id)
    return {"principal": principal.public_dict(), "knowledge_base_id": knowledge_base_id,
            "roles": roles}


@app.put("/api/v1/admin/knowledge-bases/{knowledge_base_id}/principals/{user_id}/roles")
def assign_knowledge_base_role(
    knowledge_base_id: str, user_id: str, payload: RoleAssignmentRequest, request: Request,
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    _, kb = _load_reader_knowledge_base(knowledge_base_id)
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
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
    _load_reader_knowledge_base(knowledge_base_id)
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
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
    _, kb = _load_reader_knowledge_base(knowledge_base_id)
    if raw_source_id not in {source.id for source in kb.raw_sources}:
        raise HTTPException(status_code=404, detail={"code": "RAW_SOURCE_NOT_ALLOWLISTED"})
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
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
    _, kb = _load_reader_knowledge_base(knowledge_base_id)
    if raw_source_id not in {source.id for source in kb.raw_sources}:
        raise HTTPException(status_code=404, detail={"code": "RAW_SOURCE_NOT_ALLOWLISTED"})
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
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
    _load_reader_knowledge_base(knowledge_base_id)
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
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
    _load_reader_knowledge_base(knowledge_base_id)
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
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


@app.get("/api/v1/admin/users")
def list_admin_users(
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    if not actor.is_system_admin:
        raise HTTPException(status_code=403, detail={"code": "PERMISSION_DENIED", "permission": "system.admin"})
    return {"users": _auth_store().list_users()}


@app.post("/api/v1/admin/users", status_code=201)
def create_admin_user(
    payload: CreateUserRequest, request: Request,
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    if not actor.is_system_admin:
        raise HTTPException(status_code=403, detail={"code": "PERMISSION_DENIED", "permission": "system.admin"})
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    try:
        user = _auth_store().create_user(
            payload.username, payload.password, actor_principal_id=actor.principal_id,
            reason=payload.reason, display_name=payload.display_name, is_admin=payload.is_admin,
        )
    except AuthenticationError as error:
        raise HTTPException(status_code=409, detail={"code": "USER_ALREADY_EXISTS", "message": str(error)}) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail={"code": "INVALID_USER", "message": str(error)}) from error
    return {"user": user}


@app.patch("/api/v1/admin/users/{user_id}")
def update_admin_user(
    user_id: str, payload: UserEnabledRequest, request: Request,
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    if not actor.is_system_admin:
        raise HTTPException(status_code=403, detail={"code": "PERMISSION_DENIED", "permission": "system.admin"})
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    if not re.fullmatch(r"user_[0-9a-f]{32}", user_id):
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND"})
    try:
        user = _auth_store().set_user_enabled(
            user_id, payload.enabled, actor_principal_id=actor.principal_id, reason=payload.reason,
        )
    except AuthenticationError as error:
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND"}) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail={"code": "INVALID_USER_STATE", "message": str(error)}) from error
    return {"user": user}


@app.post("/api/v1/admin/users/{user_id}/password-reset")
def reset_admin_user_password(
    user_id: str, payload: PasswordResetRequest, request: Request,
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    if not actor.is_system_admin:
        raise HTTPException(status_code=403, detail={"code": "PERMISSION_DENIED", "permission": "system.admin"})
    _, csrf_cookie_name = _auth_cookie_names(request)
    _check_auth_csrf(request, csrf_cookie_name)
    if not re.fullmatch(r"user_[0-9a-f]{32}", user_id):
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND"})
    try:
        user = _auth_store().reset_password(
            user_id, payload.password, actor_principal_id=actor.principal_id, reason=payload.reason,
        )
    except AuthenticationError as error:
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND"}) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail={"code": "INVALID_PASSWORD", "message": str(error)}) from error
    return {"user": user, "sessions_revoked": True}


@app.get("/api/v1/admin/audit-events")
def get_authorization_audit_events(
    limit: int = Query(default=100, ge=1, le=500),
    actor: Principal = Depends(_authenticated_principal),
) -> dict:
    if not actor.is_system_admin:
        raise HTTPException(status_code=403, detail={"code": "PERMISSION_DENIED", "permission": "system.admin"})
    return {"events": _authorization_store().list_audit_events(limit)}


@app.middleware("http")
async def prevent_private_response_caching(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith((
        "/api/v1/chats/", "/api/v1/runs", "/api/v1/session",
        "/api/v1/auth/", "/api/v1/admin/", "/api/v1/knowledge-bases",
    )):
        response.headers["Cache-Control"] = "no-store"
        response.headers.add_vary_header("Cookie")
    return response


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/chat-status")
def chat_status(knowledge_base_id: str, request: Request) -> dict[str, bool]:
    settings, _ = _load_reader_knowledge_base(knowledge_base_id)
    _require_kb_permission(request, knowledge_base_id, "kb.read")
    try:
        return {"runner_available": _load_run_store(settings).query_worker_available()}
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/chats")
def list_chats(knowledge_base_id: str, request: Request) -> dict:
    settings, _ = _load_reader_knowledge_base(knowledge_base_id)
    principal = _require_kb_permission(request, knowledge_base_id, "kb.read")
    owner_id = _owner_id_for_request(request, principal)
    try:
        return {"chats": _load_run_store(settings).list_chats(knowledge_base_id, owner_id=owner_id)}
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/deepquery-sessions")
def list_deepquery_sessions(knowledge_base_id: str, request: Request) -> dict:
    settings, _ = _load_reader_knowledge_base(knowledge_base_id)
    principal = _require_kb_permission(request, knowledge_base_id, "kb.read")
    owner_id = _owner_id_for_request(request, principal)
    try:
        store = _load_run_store(settings)
        store.interrupt_expired_leases()
        return {"sessions": store.list_deepquery_sessions(knowledge_base_id, owner_id=owner_id)}
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/knowledge-bases/{knowledge_base_id}/deepquery-sessions/{session_id}")
def get_deepquery_session(knowledge_base_id: str, session_id: str, request: Request) -> dict:
    settings, _ = _load_reader_knowledge_base(knowledge_base_id)
    principal = _require_kb_permission(request, knowledge_base_id, "kb.read")
    owner_id = _owner_id_for_request(request, principal)
    try:
        store = _load_run_store(settings)
        store.interrupt_expired_leases()
        session = store.get_deepquery_session(knowledge_base_id, session_id, owner_id=owner_id)
        _require_deepquery_session_access(principal, knowledge_base_id, session)
        return session
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.post("/api/v1/knowledge-bases/{knowledge_base_id}/chats", status_code=201)
def create_chat(knowledge_base_id: str, payload: ChatCreateRequest, request: Request) -> dict:
    settings, kb = _load_reader_knowledge_base(knowledge_base_id)
    principal = _require_kb_permission(request, knowledge_base_id, "kb.read")
    owner_id = _owner_id_for_request(request, principal)
    try:
        snapshot = load_snapshot_data(kb, settings.workspace_root)
        if snapshot["snapshot_id"] != payload.snapshot_id:
            raise RunStateConflict("Wiki 快照已变化，请刷新", "CHAT_SNAPSHOT_CHANGED")
        return _load_run_store(settings).create_chat(knowledge_base_id, payload.snapshot_id, owner_id=owner_id)
    except ReaderError as error:
        raise _reader_error(error) from error
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.get("/api/v1/chats/{chat_id}")
def get_chat(
    chat_id: str, request: Request,
    after_turn: int = Query(default=0, ge=0, le=100),
) -> dict:
    principal = _request_principal(request)
    owner_id = _owner_id_for_request(request, principal)
    store = _load_run_store(Settings.from_project())
    try:
        store.interrupt_expired_leases()
        chat = store.get_chat(chat_id, after_turn=after_turn, owner_id=owner_id)
        _require_kb_permission(request, chat["knowledge_base_id"], "kb.read")
        return {**chat, "runner_available": store.query_worker_available()}
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.post("/api/v1/runs", status_code=202)
def create_run(
    request: RunCreateRequest | DeepQueryRunCreateRequest,
    http_request: Request,
) -> dict:
    settings, knowledge_base = _load_reader_knowledge_base(request.knowledge_base_id)
    principal = _require_kb_permission(http_request, request.knowledge_base_id, "kb.read")
    owner_id = _owner_id_for_request(http_request, principal)
    store = _load_run_store(settings)
    try:
        store.interrupt_expired_leases()
        existing = store.find_idempotent_run(request, owner_id=owner_id)
        if existing is not None:
            _require_deepquery_result_access(principal, request.knowledge_base_id, existing)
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

        if request.operation == "deepquery":
            visible_knowledge_base = _knowledge_base_with_raw_grants(knowledge_base, principal)
            readiness = deepquery_status(visible_knowledge_base, settings.workspace_root)
            if not readiness["ready"]:
                raise RunStateConflict(readiness["message"], "DEEPQUERY_NOT_READY")
            wiki_snapshot = load_snapshot_data(
                knowledge_base, settings.workspace_root, use_cache=False
            )
            if request.input.snapshot_id != wiki_snapshot["snapshot_id"]:
                raise RunStateConflict("Wiki 快照已变化，请刷新后重新提交 DeepQuery", "CHAT_SNAPSHOT_CHANGED")
        if request.operation == "query":
            run, created = store.create_run(
                request,
                config_snapshot=knowledge_base.model_dump(mode="json"), owner_id=owner_id,
            )
        else:
            run, created = store.create_deepquery_run(
                request,
                config_snapshot=knowledge_base.model_dump(mode="json"), owner_id=owner_id,
            )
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
def get_run(run_id: str, request: Request) -> dict:
    settings = Settings.from_project()
    principal = _request_principal(request)
    owner_id = _owner_id_for_request(request, principal)
    store = _load_run_store(settings)
    try:
        store.interrupt_expired_leases()
        run = store.get_run(run_id, owner_id=owner_id)
        _require_kb_permission(request, run["knowledge_base_id"], "kb.read")
        _require_deepquery_result_access(principal, run["knowledge_base_id"], run)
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


@app.get("/api/v1/runs/{run_id}/evidence/{evidence_id}")
def get_deepquery_evidence_preview(run_id: str, evidence_id: str, request: Request) -> dict:
    """Return only the bounded excerpt retained from this completed Run's verified snapshot."""
    if not re.fullmatch(r"[0-9a-f]{64}", evidence_id):
        raise HTTPException(status_code=404, detail={"code": "EVIDENCE_NOT_FOUND"})
    settings = Settings.from_project()
    principal = _request_principal(request)
    owner_id = _owner_id_for_request(request, principal)
    store = _load_run_store(settings)
    try:
        run = store.get_run(run_id, owner_id=owner_id)
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error
    _require_kb_permission(request, run.get("knowledge_base_id", ""), "kb.read")
    _require_deepquery_result_access(principal, run.get("knowledge_base_id", ""), run)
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
    request: Request,
    cursor: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
) -> dict:
    settings = Settings.from_project()
    principal = _request_principal(request)
    owner_id = _owner_id_for_request(request, principal)
    store = _load_run_store(settings)
    try:
        store.interrupt_expired_leases()
        run = store.get_run(run_id, owner_id=owner_id)
        _require_kb_permission(request, run["knowledge_base_id"], "kb.read")
        _require_deepquery_result_access(principal, run["knowledge_base_id"], run)
        return {
            **store.list_events(run_id, cursor=cursor, limit=limit, owner_id=owner_id),
            "runner_available": (
                store.query_worker_available() if run["operation"] == "query"
                else store.deepquery_worker_available() if run["operation"] == "deepquery"
                else False
            ),
        }
    except (RunStoreError, OSError, sqlite3.Error) as error:
        raise _run_store_http_error(error) from error


@app.post("/api/v1/runs/{run_id}/cancel")
def cancel_run(run_id: str, request: Request) -> dict:
    settings = Settings.from_project()
    principal = _request_principal(request)
    owner_id = _owner_id_for_request(request, principal)
    store = _load_run_store(settings)
    try:
        store.interrupt_expired_leases()
        current = store.get_run(run_id, owner_id=owner_id)
        _require_kb_permission(request, current["knowledge_base_id"], "kb.read")
        run = store.request_cancel(run_id, owner_id=owner_id)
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
