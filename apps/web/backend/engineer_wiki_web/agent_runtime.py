"""Pluggable ACP Agent Runtime registry for Query, DeepQuery, Production and Probe.

Keeps ``trae-acp`` as the default runtime with 100% backwards-compatible command
line flags and Skill enforcement, while allowing operators to run any ACP v1
compatible agent (Claude Code ACP, Codex ACP, or explicit custom read/write
commands) without modifying worker code.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import Any, Callable

_RUNTIME_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_ORIGINAL_SHUTIL_WHICH = shutil.which

ENV_AGENT_RUNTIME = "ENGINEER_WIKI_AGENT_RUNTIME"
ENV_CLAUDE_ACP_BIN = "ENGINEER_WIKI_CLAUDE_ACP_BIN"
ENV_CODEX_ACP_BIN = "ENGINEER_WIKI_CODEX_ACP_BIN"
ENV_CUSTOM_ACP_COMMAND = "ENGINEER_WIKI_ACP_COMMAND"
ENV_CUSTOM_ACP_READ_COMMAND = "ENGINEER_WIKI_ACP_READ_COMMAND"
ENV_CUSTOM_ACP_WRITE_COMMAND = "ENGINEER_WIKI_ACP_WRITE_COMMAND"


class RuntimeConfigError(ValueError):
    """Safe operator-facing Agent Runtime configuration or lookup error."""


CommandResolver = Callable[[bool, Callable[[str], str | None]], list[str]]


@dataclass(frozen=True)
class AgentRuntimeSpec:
    runtime_id: str
    display_name: str
    description: str = ""
    protocol: str = "acp-v1"
    require_skills: bool = False
    default_executable: str | None = None
    executable_env_var: str | None = None
    read_only_args: tuple[str, ...] = ()
    workspace_write_args: tuple[str, ...] = ()
    supports_write: bool = True
    missing_executable_message: str | None = None
    command_resolver: CommandResolver | None = None

    def __post_init__(self) -> None:
        if not _RUNTIME_ID_RE.fullmatch(self.runtime_id):
            raise RuntimeConfigError(f"Agent Runtime ID 格式无效：{self.runtime_id}")
        if not self.display_name.strip():
            raise RuntimeConfigError("Agent Runtime display_name 不能为空")
        if self.command_resolver is None and not self.default_executable:
            raise RuntimeConfigError(
                f"Agent Runtime {self.runtime_id} 必须指定 default_executable 或 command_resolver"
            )


def _strip_matching_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'"}:
        return token[1:-1]
    return token


def _split_command_string(raw: str, env_var: str) -> list[str]:
    text = raw.strip()
    if not text:
        raise RuntimeConfigError(f"环境变量 {env_var} 不能为空")
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as error:
            raise RuntimeConfigError(f"环境变量 {env_var} 不是有效的 JSON 字符串数组") from error
        if (
            not isinstance(parsed, list)
            or not parsed
            or not all(isinstance(item, str) and item for item in parsed)
        ):
            raise RuntimeConfigError(f"环境变量 {env_var} 必须是非空字符串数组")
        argv = parsed
    else:
        try:
            tokens = shlex.split(text, posix=(os.name != "nt"))
        except ValueError as error:
            raise RuntimeConfigError(f"环境变量 {env_var} 命令格式无法解析：{error}") from error
        argv = [_strip_matching_quotes(token) for token in tokens if token]
        if not argv or not argv[0]:
            raise RuntimeConfigError(f"环境变量 {env_var} 缺少可执行命令")

    for part in argv:
        if "\x00" in part or "\r" in part or "\n" in part:
            raise RuntimeConfigError(f"环境变量 {env_var} 包含非法控制字符")
    return argv


def _looks_like_path(value: str) -> bool:
    return "/" in value or "\\" in value or Path(value).is_absolute()


def _resolve_executable(
    name_or_path: str,
    which_fn: Callable[[str], str | None],
    *,
    windows_fallback_dirs: tuple[Path, ...] = (),
) -> str | None:
    if not name_or_path or "\x00" in name_or_path:
        return None
    if _looks_like_path(name_or_path):
        candidate = Path(name_or_path)
        if candidate.is_file():
            return str(candidate)
        return which_fn(name_or_path)
    resolved = which_fn(name_or_path)
    if resolved:
        return resolved
    # Only probe default Windows install locations when shutil.which was not monkeypatched.
    if os.name == "nt" and which_fn is _ORIGINAL_SHUTIL_WHICH:
        for directory in windows_fallback_dirs:
            for suffix in (".cmd", ".exe", ""):
                candidate = directory / f"{name_or_path}{suffix}"
                if candidate.is_file():
                    return str(candidate)
    return None


def _trae_windows_dirs() -> tuple[Path, ...]:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if os.name == "nt" and local_app_data:
        return (Path(local_app_data) / "Programs" / "TraeCLI" / "bin",)
    return ()


def _resolve_custom_acp_command(
    read_only: bool,
    which_fn: Callable[[str], str | None],
) -> list[str]:
    if read_only:
        env_var = ENV_CUSTOM_ACP_READ_COMMAND
        raw = os.environ.get(ENV_CUSTOM_ACP_READ_COMMAND, "").strip()
        if not raw:
            env_var = ENV_CUSTOM_ACP_COMMAND
            raw = os.environ.get(ENV_CUSTOM_ACP_COMMAND, "").strip()
        if not raw:
            raise RuntimeConfigError(
                "custom-acp 只读模式需要设置环境变量 "
                f"{ENV_CUSTOM_ACP_READ_COMMAND}（或 {ENV_CUSTOM_ACP_COMMAND}）"
            )
    else:
        env_var = ENV_CUSTOM_ACP_WRITE_COMMAND
        raw = os.environ.get(ENV_CUSTOM_ACP_WRITE_COMMAND, "").strip()
        if not raw:
            raise RuntimeConfigError(
                "custom-acp 写入模式必须显式设置环境变量 "
                f"{ENV_CUSTOM_ACP_WRITE_COMMAND}，拒绝静默复用只读命令"
            )

    argv = _split_command_string(raw, env_var)
    executable = _resolve_executable(argv[0], which_fn)
    if not executable:
        raise RuntimeConfigError(
            f"环境变量 {env_var} 指定的可执行文件不存在或不可执行：{argv[0]}"
        )
    return [executable, *argv[1:]]


_BUILTIN_RUNTIMES: dict[str, AgentRuntimeSpec] = {
    "trae-acp": AgentRuntimeSpec(
        runtime_id="trae-acp",
        display_name="TRAE CLI (ACP)",
        description="默认 TRAE CLI ACP v1 运行时，强制检查 ~/.trae/skills 中的 wiki-* Skill。",
        protocol="acp-v1",
        require_skills=True,
        default_executable="traecli",
        read_only_args=("--sandbox", "read-only", "--permission-mode", "default", "acp", "serve"),
        workspace_write_args=("--sandbox", "workspace-write", "--permission-mode", "auto", "acp", "serve"),
        supports_write=True,
        missing_executable_message="找不到 traecli，请安装并登录 TRAE CLI",
    ),
    "claude-acp": AgentRuntimeSpec(
        runtime_id="claude-acp",
        display_name="Claude Code (ACP)",
        description="Claude Code ACP 适配器（默认可执行文件 claude-code-acp，可通过 ENGINEER_WIKI_CLAUDE_ACP_BIN 覆盖）。",
        protocol="acp-v1",
        require_skills=False,
        default_executable="claude-code-acp",
        executable_env_var=ENV_CLAUDE_ACP_BIN,
        read_only_args=(),
        workspace_write_args=(),
        supports_write=True,
    ),
    "codex-acp": AgentRuntimeSpec(
        runtime_id="codex-acp",
        display_name="Codex (ACP)",
        description="Codex ACP 适配器（默认可执行文件 codex-acp，可通过 ENGINEER_WIKI_CODEX_ACP_BIN 覆盖）。",
        protocol="acp-v1",
        require_skills=False,
        default_executable="codex-acp",
        executable_env_var=ENV_CODEX_ACP_BIN,
        read_only_args=(),
        workspace_write_args=(),
        supports_write=True,
    ),
    "custom-acp": AgentRuntimeSpec(
        runtime_id="custom-acp",
        display_name="Custom ACP Command",
        description=(
            "自定义 ACP v1 命令适配器：只读模式读取 ENGINEER_WIKI_ACP_READ_COMMAND"
            "（或 ENGINEER_WIKI_ACP_COMMAND），写入模式强制要求显式配置 ENGINEER_WIKI_ACP_WRITE_COMMAND。"
        ),
        protocol="acp-v1",
        require_skills=False,
        supports_write=True,
        command_resolver=_resolve_custom_acp_command,
    ),
}

_REGISTRY_LOCK = RLock()
_RUNTIMES: dict[str, AgentRuntimeSpec] = dict(_BUILTIN_RUNTIMES)


def default_runtime_id() -> str:
    configured = os.environ.get(ENV_AGENT_RUNTIME, "").strip()
    return configured or "trae-acp"


def register_runtime(spec: AgentRuntimeSpec, *, replace: bool = False) -> AgentRuntimeSpec:
    """Register a custom ACP runtime adapter at process level."""
    if not isinstance(spec, AgentRuntimeSpec):
        raise RuntimeConfigError("spec 必须是 AgentRuntimeSpec 实例")
    with _REGISTRY_LOCK:
        if spec.runtime_id in _RUNTIMES and not replace:
            raise RuntimeConfigError(f"Agent Runtime 已存在：{spec.runtime_id}")
        _RUNTIMES[spec.runtime_id] = spec
        return spec


def unregister_runtime(runtime_id: str) -> None:
    """Remove a non-builtin runtime adapter from the registry."""
    if runtime_id in _BUILTIN_RUNTIMES:
        raise RuntimeConfigError(f"不能注销内置 Agent Runtime：{runtime_id}")
    with _REGISTRY_LOCK:
        _RUNTIMES.pop(runtime_id, None)


def list_runtimes() -> list[AgentRuntimeSpec]:
    with _REGISTRY_LOCK:
        return [
            _RUNTIMES[key]
            for key in sorted(_RUNTIMES, key=lambda name: (0 if name == "trae-acp" else 1, name))
        ]


def get_runtime(runtime: str | AgentRuntimeSpec | None = None) -> AgentRuntimeSpec:
    if isinstance(runtime, AgentRuntimeSpec):
        return runtime
    runtime_id = (runtime or "").strip() or default_runtime_id()
    with _REGISTRY_LOCK:
        spec = _RUNTIMES.get(runtime_id)
        if spec is None:
            available = ", ".join(sorted(_RUNTIMES))
            raise RuntimeConfigError(
                f"未知 Agent Runtime：{runtime_id}（可用：{available}）"
            )
        return spec


def resolve_runtime_command(
    runtime: str | AgentRuntimeSpec | None = None,
    *,
    read_only: bool,
    which_fn: Callable[[str], str | None] | None = None,
) -> tuple[AgentRuntimeSpec, list[str]]:
    """Resolve an Agent Runtime into an exact argv list (never using shell=True)."""
    spec = get_runtime(runtime)
    if not read_only and not spec.supports_write:
        raise RuntimeConfigError(f"Agent Runtime {spec.runtime_id} 不支持写入模式")
    lookup = which_fn or shutil.which

    if spec.command_resolver is not None:
        argv = spec.command_resolver(read_only, lookup)
        if not argv or not all(isinstance(item, str) and item for item in argv):
            raise RuntimeConfigError(f"Agent Runtime {spec.runtime_id} 返回了无效启动命令")
        return spec, list(argv)

    requested_bin = spec.default_executable or ""
    if spec.executable_env_var:
        override = os.environ.get(spec.executable_env_var, "").strip()
        if override:
            requested_bin = override
    fallback_dirs = _trae_windows_dirs() if spec.runtime_id == "trae-acp" else ()
    executable = _resolve_executable(requested_bin, lookup, windows_fallback_dirs=fallback_dirs)
    if not executable:
        if spec.missing_executable_message:
            raise RuntimeConfigError(spec.missing_executable_message)
        env_hint = f"（或设置 {spec.executable_env_var}）" if spec.executable_env_var else ""
        raise RuntimeConfigError(
            f"找不到 Agent Runtime `{spec.runtime_id}` 的可执行文件 `{requested_bin}`{env_hint}"
        )
    args = spec.read_only_args if read_only else spec.workspace_write_args
    return spec, [executable, *args]


def _probe_readiness(
    spec: AgentRuntimeSpec,
    *,
    read_only: bool,
    which_fn: Callable[[str], str | None] | None = None,
) -> tuple[bool, str]:
    try:
        resolve_runtime_command(spec, read_only=read_only, which_fn=which_fn)
        return True, "available"
    except RuntimeConfigError as error:
        text = str(error)
        if "环境变量" in text and ("需要设置" in text or "必须显式设置" in text):
            return False, "not_configured"
        if "不支持写入模式" in text:
            return False, "unsupported"
        return False, "executable_not_found"


def describe_runtimes(
    *,
    which_fn: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Return safe, host-path-free runtime availability metadata for API/CLI diagnostics."""
    active_default = default_runtime_id()
    items = []
    for spec in list_runtimes():
        read_ready, read_status = _probe_readiness(spec, read_only=True, which_fn=which_fn)
        write_ready, write_status = _probe_readiness(spec, read_only=False, which_fn=which_fn)
        items.append({
            "runtime_id": spec.runtime_id,
            "display_name": spec.display_name,
            "description": spec.description,
            "protocol": spec.protocol,
            "require_skills": spec.require_skills,
            "supports_write": spec.supports_write,
            "read_ready": read_ready,
            "read_status": read_status,
            "write_ready": write_ready,
            "write_status": write_status,
        })
    return {
        "default_runtime": active_default,
        "runtimes": items,
    }
