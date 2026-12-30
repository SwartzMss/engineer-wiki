"""External read-only MCP Server bridging for ACP v1 DeepQuery & Production sessions.

Security boundaries:
- Only admin-allowlisted `mcp_servers` from trusted `config.yaml` may be attached.
- Never attached to Wiki-only `QueryWorker` or independent `AI Review` sessions.
- Secrets stay out of `config.yaml`, prompts, and browser APIs via `env_vars` / `env_headers`.
- Permission approval is strictly limited to `allow_once` on read-only tool kinds whose
  name matches an explicitly configured `allowed_tools` entry; shell/edit/delete/move/
  switch_mode requests are always rejected.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Mapping, Sequence

from acp.schema import (
    EnvVariable,
    HttpHeader,
    HttpMcpServer,
    McpServerStdio,
    SseMcpServer,
)

from .models import McpServerConfig

AcpMcpServerSpec = McpServerStdio | HttpMcpServer | SseMcpServer

_FORBIDDEN_TOOL_KINDS = frozenset({"edit", "delete", "move", "execute", "switch_mode"})
_ALLOWED_TOOL_KINDS = frozenset({None, "read", "search", "fetch", "other"})


class McpServerConfigError(ValueError):
    """Safe operator-facing error when preparing external MCP server specs."""


def build_acp_mcp_servers(
    servers: Sequence[McpServerConfig],
    *,
    env: Mapping[str, str] | None = None,
) -> list[AcpMcpServerSpec]:
    """Translate validated `McpServerConfig` entries into ACP v1 SDK server objects."""
    host_env = os.environ if env is None else env
    built: list[AcpMcpServerSpec] = []
    for server in servers:
        if server.transport == "stdio":
            resolved_env: dict[str, str] = dict(server.env)
            for var_name in server.env_vars:
                value = host_env.get(var_name)
                if value is None or not value:
                    raise McpServerConfigError(
                        f"MCP Server `{server.name}` 缺少宿主机环境变量：{var_name}"
                    )
                resolved_env[var_name] = value
            built.append(
                McpServerStdio(
                    name=server.name,
                    command=server.command or "",
                    args=list(server.args),
                    env=[EnvVariable(name=k, value=v) for k, v in sorted(resolved_env.items())],
                )
            )
            continue

        resolved_headers: dict[str, str] = dict(server.headers)
        for header_name, var_name in server.env_headers.items():
            value = host_env.get(var_name)
            if value is None or not value:
                raise McpServerConfigError(
                    f"MCP Server `{server.name}` 的请求头 `{header_name}` 缺少宿主机环境变量：{var_name}"
                )
            if "\r" in value or "\n" in value or "\x00" in value:
                raise McpServerConfigError(
                    f"MCP Server `{server.name}` 的环境变量 `{var_name}` 包含非法换行符或空字节"
                )
            resolved_headers[header_name] = value
        header_list = [HttpHeader(name=k, value=v) for k, v in sorted(resolved_headers.items())]
        if server.transport == "http":
            built.append(
                HttpMcpServer(name=server.name, url=server.url or "", headers=header_list)
            )
        else:
            built.append(
                SseMcpServer(name=server.name, url=server.url or "", headers=header_list)
            )
    return built


def collect_allowed_mcp_tools(servers: Sequence[McpServerConfig]) -> frozenset[str]:
    """Return normalized exact + server-prefixed tool names allowed for `allow_once`."""
    allowed: set[str] = set()
    for server in servers:
        for tool in server.allowed_tools:
            clean = tool.strip()
            if not clean:
                continue
            allowed.add(clean)
            allowed.add(f"mcp__{server.name}__{clean}")
            allowed.add(f"{server.name}:{clean}")
            allowed.add(f"{server.name}/{clean}")
    return frozenset(allowed)


def is_tool_call_allowed(tool_call: Any, allowed_tools: frozenset[str]) -> bool:
    """Strictly verify whether an ACP permission request matches an allowlisted read-only MCP tool."""
    if not allowed_tools or tool_call is None:
        return False
    kind = getattr(tool_call, "kind", None)
    if kind in _FORBIDDEN_TOOL_KINDS or kind not in _ALLOWED_TOOL_KINDS:
        return False

    candidates: list[str] = []
    name = getattr(tool_call, "name", None)
    if isinstance(name, str) and name.strip():
        candidates.append(name.strip())
    title = getattr(tool_call, "title", None)
    if isinstance(title, str) and title.strip():
        candidates.append(title.strip())
    if not candidates:
        return False
    return any(candidate in allowed_tools for candidate in candidates)


def validate_agent_mcp_capabilities(
    agent_capabilities: Mapping[str, Any],
    servers: Sequence[AcpMcpServerSpec],
) -> None:
    """Fail clearly when the ACP runtime explicitly declares no HTTP/SSE MCP transport support."""
    if not servers:
        return
    mcp_caps = agent_capabilities.get("mcpCapabilities")
    if not isinstance(mcp_caps, Mapping):
        return
    if any(isinstance(item, HttpMcpServer) for item in servers) and mcp_caps.get("http") is False:
        raise McpServerConfigError("当前 ACP 运行时不支持 HTTP MCP Server 传输")
    if any(isinstance(item, SseMcpServer) for item in servers) and mcp_caps.get("sse") is False:
        raise McpServerConfigError("当前 ACP 运行时不支持 SSE MCP Server 传输")


def prompt_mcp_summary(servers: Sequence[McpServerConfig]) -> list[dict[str, Any]]:
    """Return secret-free metadata for Worker prompts (never includes commands, URLs, or headers)."""
    summary: list[dict[str, Any]] = []
    for server in servers:
        item: dict[str, Any] = {
            "name": server.name,
            "transport": server.transport,
        }
        if server.description:
            item["description"] = server.description
        if server.allowed_tools:
            item["allowed_tools"] = list(server.allowed_tools)
        summary.append(item)
    return summary


def check_mcp_server_readiness(
    server: McpServerConfig,
    *,
    env: Mapping[str, str] | None = None,
    which_fn=shutil.which,
) -> list[str]:
    """Return non-secret operator diagnostics for `engineer-wiki-doctor`."""
    host_env = os.environ if env is None else env
    issues: list[str] = []
    if server.transport == "stdio":
        cmd = server.command or ""
        if "/" in cmd or "\\" in cmd or Path(cmd).is_absolute():
            if not Path(cmd).is_file() and not which_fn(cmd):
                issues.append(f"找不到可执行文件 `{cmd}`")
        elif not which_fn(cmd):
            issues.append(f"PATH 中找不到命令 `{cmd}`")
        for var_name in server.env_vars:
            if not host_env.get(var_name):
                issues.append(f"缺少环境变量 `{var_name}`")
    else:
        for header_name, var_name in server.env_headers.items():
            if not host_env.get(var_name):
                issues.append(f"请求头 `{header_name}` 缺少环境变量 `{var_name}`")
    return issues
