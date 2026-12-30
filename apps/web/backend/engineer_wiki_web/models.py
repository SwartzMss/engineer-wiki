from __future__ import annotations

from pathlib import PurePosixPath, PureWindowsPath
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def validate_workspace_locator(value: str) -> str:
    value = value.strip()
    if not value or "\x00" in value or "\\" in value:
        raise ValueError("必须填写非空的工作区相对路径，并使用正斜杠")
    if PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute() or PureWindowsPath(value).drive:
        raise ValueError("不允许使用绝对路径")
    parts = PurePosixPath(value).parts
    if not parts or any(part in {"..", ""} for part in parts):
        raise ValueError("路径不能包含 .. 或空路径段")
    if value == ".":
        raise ValueError("不能将授权工作区根目录本身作为知识库路径")
    return value

def validate_raw_source_locator(value: str) -> str:
    """Accept an explicit absolute Raw Source path or a workspace-relative path."""
    value = value.strip()
    if not value or "\x00" in value:
        raise ValueError("Raw Source 必须填写非空路径")
    posix = PurePosixPath(value)
    windows = PureWindowsPath(value)
    if posix.is_absolute() or windows.is_absolute():
        parts = posix.parts if posix.is_absolute() else windows.parts
        if any(part == ".." for part in parts):
            raise ValueError("Raw Source 绝对路径不能包含 ..")
        if len(parts) <= 1:
            raise ValueError("不能将磁盘根目录或文件系统根目录作为 Raw Source")
        return value
    if windows.drive:
        raise ValueError("Raw Source 路径不能使用不完整的盘符路径")
    if "\\" in value:
        raise ValueError("Raw Source 相对路径必须使用正斜杠")
    parts = posix.parts
    if not parts or any(part in {"..", ""} for part in parts):
        raise ValueError("Raw Source 相对路径不能包含 .. 或空路径段")
    if value == ".":
        raise ValueError("不能将 workspace_root 本身作为 Raw Source")
    return value


class RawSource(StrictModel):
    """A user-authorized Raw Source, independent of the Wiki workspace boundary."""

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    adapter: Literal["git", "filesystem"]
    location: str
    ref: str | None = Field(default=None, min_length=1, max_length=256)

    _location_locator = field_validator("location")(validate_raw_source_locator)

    @model_validator(mode="after")
    def validate_ref(self) -> "RawSource":
        if self.adapter == "filesystem" and self.ref is not None:
            raise ValueError("filesystem Raw Source 不支持 ref")
        if self.ref is not None:
            if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,254}", self.ref)
                    or ".." in self.ref or "//" in self.ref or "@{" in self.ref
                    or self.ref.endswith(("/", ".")) or any(part.endswith(".lock") for part in self.ref.split("/"))):
                raise ValueError("Git Raw Source ref 格式无效")
        return self


_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_MCP_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")


def _check_no_control_chars(value: str, label: str) -> str:
    if "\x00" in value or "\r" in value or "\n" in value:
        raise ValueError(f"{label} 不能包含空字节或换行符")
    return value


class McpServerConfig(StrictModel):
    """Admin-allowlisted read-only external MCP Server attached to DeepQuery/Production ACP sessions."""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")
    transport: Literal["stdio", "http", "sse"] = "stdio"
    command: str | None = Field(default=None, min_length=1, max_length=512)
    args: list[str] = Field(default_factory=list, max_length=64)
    env: dict[str, str] = Field(default_factory=dict)
    env_vars: list[str] = Field(default_factory=list, max_length=32)
    url: str | None = Field(default=None, min_length=1, max_length=1024)
    headers: dict[str, str] = Field(default_factory=dict)
    env_headers: dict[str, str] = Field(default_factory=dict)
    allowed_tools: list[str] = Field(default_factory=list, max_length=64)
    description: str | None = Field(default=None, max_length=240)

    @model_validator(mode="after")
    def validate_transport_fields(self) -> "McpServerConfig":
        if self.description is not None:
            _check_no_control_chars(self.description, "MCP description")
        for tool in self.allowed_tools:
            if not _MCP_TOOL_NAME_RE.fullmatch(tool):
                raise ValueError(f"MCP allowed_tools 包含无效工具名：{tool}")
        if len(self.allowed_tools) != len(set(self.allowed_tools)):
            raise ValueError("MCP allowed_tools 不能包含重复工具名")

        if self.transport == "stdio":
            if not self.command:
                raise ValueError("stdio MCP Server 必须填写 command")
            _check_no_control_chars(self.command, "MCP command")
            for arg in self.args:
                if len(arg) > 1024:
                    raise ValueError("MCP args 单项长度超出限制")
                _check_no_control_chars(arg, "MCP args")
            if len(self.env) > 32:
                raise ValueError("MCP env 最多配置 32 项")
            for key, value in self.env.items():
                if not _ENV_VAR_NAME_RE.fullmatch(key):
                    raise ValueError(f"MCP env 变量名无效：{key}")
                _check_no_control_chars(value, f"MCP env[{key}]")
            for var_name in self.env_vars:
                if not _ENV_VAR_NAME_RE.fullmatch(var_name):
                    raise ValueError(f"MCP env_vars 变量名无效：{var_name}")
            if len(self.env_vars) != len(set(self.env_vars)):
                raise ValueError("MCP env_vars 不能重复")
            if self.url is not None or self.headers or self.env_headers:
                raise ValueError("stdio MCP Server 不支持 url、headers 或 env_headers")
        else:
            if not self.url:
                raise ValueError(f"{self.transport} MCP Server 必须填写 url")
            _check_no_control_chars(self.url, "MCP url")
            parsed = urlsplit(self.url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("MCP url 必须是有效的 http:// 或 https:// 地址")
            if parsed.username or parsed.password:
                raise ValueError("MCP url 不能在地址中内嵌凭据，请改用 env_headers")
            if len(self.headers) + len(self.env_headers) > 16:
                raise ValueError("MCP headers 与 env_headers 总计最多配置 16 项")
            for key, value in self.headers.items():
                if not _HEADER_NAME_RE.fullmatch(key):
                    raise ValueError(f"MCP header 名称无效：{key}")
                _check_no_control_chars(value, f"MCP headers[{key}]")
            for header_name, env_name in self.env_headers.items():
                if not _HEADER_NAME_RE.fullmatch(header_name):
                    raise ValueError(f"MCP env_headers 名称无效：{header_name}")
                if not _ENV_VAR_NAME_RE.fullmatch(env_name):
                    raise ValueError(f"MCP env_headers 环境变量名无效：{env_name}")
            overlap = {k.lower() for k in self.headers} & {k.lower() for k in self.env_headers}
            if overlap:
                raise ValueError("MCP headers 与 env_headers 不能重复定义同一请求头")
            if self.command is not None or self.args or self.env or self.env_vars:
                raise ValueError(f"{self.transport} MCP Server 不支持 command、args、env 或 env_vars")
        return self


class KnowledgeBase(StrictModel):
    """A read-only Markdown directory, independent of knowledge production."""

    knowledge_base_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    display_name: str = Field(min_length=1, max_length=120)
    path: str
    raw_sources: list[RawSource] = Field(default_factory=list, max_length=20)
    mcp_servers: list[McpServerConfig] = Field(default_factory=list, max_length=8)

    _path_locator = field_validator("path")(validate_workspace_locator)

    @model_validator(mode="after")
    def validate_raw_source_ids(self) -> "KnowledgeBase":
        ids = [source.id for source in self.raw_sources]
        if len(ids) != len(set(ids)):
            raise ValueError("Raw Source id 不能重复")
        mcp_names = [server.name for server in self.mcp_servers]
        if len(mcp_names) != len(set(mcp_names)):
            raise ValueError("MCP Server name 不能重复")
        return self


class KnowledgeBaseConfig(StrictModel):
    schema_version: Literal[1]
    workspace_root: str = "../.."
    knowledge_bases: list[KnowledgeBase]

    @field_validator("workspace_root")
    @classmethod
    def validate_workspace_root(cls, value: str) -> str:
        if not value or "\x00" in value:
            raise ValueError("workspace_root 必须是非空目录路径")
        return value

    @field_validator("schema_version", mode="before")
    @classmethod
    def validate_schema_version(cls, value: object) -> object:
        if type(value) is not int or value != 1:
            raise ValueError("schema_version 必须是整数 1")
        return value

    @model_validator(mode="after")
    def validate_unique_knowledge_bases(self) -> "KnowledgeBaseConfig":
        ids = [kb.knowledge_base_id for kb in self.knowledge_bases]
        if len(ids) != len(set(ids)):
            raise ValueError("knowledge_base_id 不能重复")
        return self
