"""ACP v1 client with optional durable session recovery and provisional reply previews."""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time

from acp import Client, connect_to_agent
from acp.schema import (
    AllowedOutcome,
    ClientCapabilities,
    DeniedOutcome,
    RequestPermissionResponse,
    TextContentBlock,
)

from .acp_mcp import (
    McpServerConfigError,
    is_tool_call_allowed,
    validate_agent_mcp_capabilities,
)
from .acp_process import AgentProcess, HostStopUnconfirmed, SessionPersistenceError

MAX_TURN_TEXT = 512 * 1024


class QueryCancelled(Exception):
    pass


class AcpFailure(RuntimeError):
    """A safe, operator-facing ACP failure; never includes raw Agent text."""


class StderrDiagnostics:
    # Only expose fixed labels; stderr may contain credentials, prompts or paths.
    _PATTERNS = (
        (("unexpected argument", "unknown option", "unrecognized option", "invalid argument"), "启动参数可能不兼容"),
        (("not logged in", "login required", "authentication failed", "unauthorized"), "登录或认证失败"),
        (("permission denied", "access is denied", "sandbox"), "权限或沙箱异常"),
        (("connection refused", "network error", "connection reset"), "网络或连接异常"),
    )

    def __init__(self):
        self.tail = ""
        self.labels = set()
        self.byte_count = 0

    def feed(self, data: bytes):
        self.byte_count += len(data)
        text = self.tail + data.decode("utf-8", errors="replace").lower()
        for patterns, label in self._PATTERNS:
            if any(pattern in text for pattern in patterns):
                self.labels.add(label)
        self.tail = text[-128:]

    def summary(self):
        if self.labels:
            return "；stderr 诊断：" + "、".join(sorted(self.labels))
        if self.byte_count:
            return "；Agent 有 stderr 输出（原文不公开）"
        return ""


def answer_payload(text: str) -> str:
    """Locate one final object, optionally in a JSON fence or after short prose.

    No scanning arbitrary embedded objects, multiple candidates or trailing
    commentary. The same prefix grammar is used by provisional rendering.
    """
    text = text.lstrip()
    if text.startswith("{"):
        return text
    # A short plain-text progress prefix may precede the final object on a
    # separate line. Braces, brackets and fences in that prefix are ambiguous.
    match = re.match(r"^(?:[^{}\[\]\x60\r\n]{0,512}\r?\n){0,4}(?=\{|\x60\x60\x60)", text)
    if match:
        text = text[match.end():]
    if text.startswith("\x60\x60\x60"):
        fence = re.match(r"^\x60\x60\x60(?:json)?[ \t]*\r?\n", text, re.IGNORECASE)
        if fence:
            return text[fence.end():].lstrip()
    return text


def parse_final_answer(text: str) -> dict:
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def invalid_constant(_):
        raise ValueError("invalid JSON constant")

    # Reuse prefix grammar, but only accept a closing fence if there was
    # actually an opening fence. raw_decode alone would accept trailing text.
    source = text.lstrip()
    payload = answer_payload(source)
    prefix = source[:len(source) - len(payload)]
    fenced = bool(re.search(r"\x60\x60\x60(?:json)?[ \t]*\r?\n\s*$", prefix, re.IGNORECASE))
    if not payload.startswith("{"):
        raise ValueError("missing final JSON object")
    decoder = json.JSONDecoder(object_pairs_hook=unique_object, parse_constant=invalid_constant)
    result, end = decoder.raw_decode(payload)
    suffix = payload[end:].strip()
    if (fenced and suffix != "\x60\x60\x60") or (not fenced and suffix):
        raise ValueError("unexpected final JSON suffix")
    if not isinstance(result, dict):
        raise ValueError("expected JSON object")
    return result


def answer_preview(text: str) -> str:
    """Decode a provisional answer only from the required JSON field order."""
    text = answer_payload(text)
    match = re.match(r'^\s*\{\s*"outcome"\s*:\s*"(?:PASS|PARTIAL|BLOCKED|FAIL)"\s*,\s*"answer"\s*:\s*"', text)
    if not match:
        return ""
    rest = text[match.end():]
    parts = []
    i = 0
    while i < len(rest) and len(parts) < 40000:
        ch = rest[i]
        if ch == '"':
            break
        if ch == "\\":
            n = 6 if rest[i:i+2] == "\\u" else 2
            if i+n > len(rest):
                break
            try:
                decoded = json.loads('"' + rest[i:i+n] + '"')
                if any(0xD800 <= ord(v) <= 0xDFFF for v in decoded):
                    if n == 6 and i+12 <= len(rest):
                        decoded = json.loads('"' + rest[i:i+12] + '"')
                        if any(0xD800 <= ord(v) <= 0xDFFF for v in decoded):
                            break
                        n = 12
                    else:
                        break
                parts.append(decoded)
            except (ValueError, UnicodeError):
                break
            i += n
        elif ord(ch) < 32 or 0xD800 <= ord(ch) <= 0xDFFF:
            break
        else:
            parts.append(ch)
            i += 1
    return "".join(parts)


class WikiClient(Client):
    def __init__(self, on_preview=None, *, allowed_mcp_tools: frozenset[str] | None = None):
        self.on_preview = on_preview
        self.allowed_mcp_tools = allowed_mcp_tools or frozenset()
        self.preview_at = 0.0
        self.last_preview = ""
        self.session_id = None
        self.prompting = False
        self.parts = []
        self.size = 0
        self.final_start = 0
        self.error = None
        self.permission_denied = False

    def flush_preview(self, force=False):
        if self.on_preview is None or not self.prompting:
            return
        now = time.monotonic()
        if not force and now - self.preview_at < 0.4:
            return
        preview = answer_preview("".join(self.parts[self.final_start:]))
        if preview != self.last_preview:
            self.on_preview(preview)
            self.last_preview = preview
        self.preview_at = now

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        if is_tool_call_allowed(tool_call, self.allowed_mcp_tools):
            for option in options or []:
                option_id = getattr(option, "option_id", None)
                if (
                    getattr(option, "kind", None) == "allow_once"
                    and isinstance(option_id, str)
                    and option_id
                ):
                    return RequestPermissionResponse(
                        outcome=AllowedOutcome(option_id=option_id)
                    )
        self.permission_denied = True
        # Prefer a one-time rejection; use a persistent rejection only when that
        # is the only rejection option exposed by the Agent.
        for kind in ("reject_once", "reject_always"):
            for option in options or []:
                option_id = getattr(option, "option_id", None)
                if (
                    getattr(option, "kind", None) == kind
                    and isinstance(option_id, str)
                    and option_id
                ):
                    return RequestPermissionResponse(
                        outcome=AllowedOutcome(option_id=option_id)
                    )
        # Some Agents expose no reject option. Cancellation remains the safe fallback.
        return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))

    async def session_update(self, session_id, update, **kwargs):
        if self.session_id is not None and session_id != self.session_id:
            self.error = "ACP 返回了不匹配的会话"
            return
        if not self.prompting:
            return
        data = update.model_dump(mode="json", by_alias=True, exclude_none=True)
        kind = data.get("sessionUpdate")
        if kind == "tool_call":
            self.final_start = len(self.parts)
            self.flush_preview(force=True)
        elif kind == "agent_message_chunk":
            block = data.get("content", {})
            if block.get("type") == "text":
                text = block.get("text", "")
                self.size += len(text)
                if self.size > MAX_TURN_TEXT:
                    self.error = "ACP 回复超过安全上限"
                else:
                    self.parts.append(text)
        # Do not expose thoughts, tool input/output or stderr to the Web.


async def _collect_stderr(stream, diagnostics):
    while data := await stream.read(8192):
        diagnostics.feed(data)


async def _request(awaitable, *, checkpoint, deadline, owner, client, stderr_task, conn=None):
    task = asyncio.ensure_future(awaitable)
    try:
        while True:
            checkpoint()
            client.flush_preview()
            if time.monotonic() >= deadline:
                raise TimeoutError("ACP 请求超时")
            if client.error:
                raise AcpFailure(client.error)
            if stderr_task.done():
                stderr_task.result()
            if owner.proc.returncode is not None and not task.done():
                # The Agent may exit right after writing its final response; drain
                # the pending result briefly before declaring a premature exit.
                await asyncio.wait({task}, timeout=0.2)
                if not task.done():
                    raise AcpFailure("TRAE ACP 进程提前退出")
            done, _ = await asyncio.wait({task}, timeout=0.2)
            if done:
                if client.error:
                    raise AcpFailure(client.error)
                return task.result()
    except (QueryCancelled, TimeoutError):
        if conn is not None and client.session_id:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(conn.cancel(session_id=client.session_id), 2)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(task), 2)
        raise
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


async def run_turn(command, *, workspace, env, prompt, checkpoint, timeout,
                   expected_session=None, on_preview=None, on_process_started=None,
                   on_process_stopped=None, mcp_servers=None, allowed_mcp_tools=None):
    client = WikiClient(on_preview, allowed_mcp_tools=allowed_mcp_tools)
    session_mcp_servers = list(mcp_servers or ())
    deadline = time.monotonic() + timeout
    checkpoint()
    try:
        owner = await AgentProcess.start(
            command, cwd=workspace, env=env,
            on_started=on_process_started, on_stopped=on_process_stopped,
        )
    except HostStopUnconfirmed:
        raise
    except OSError as error:
        raise AcpFailure("ACP 启动失败，请检查 TRAE 可执行文件和启动权限") from error
    proc = owner.proc
    diagnostics = StderrDiagnostics()
    stderr_task = asyncio.create_task(_collect_stderr(proc.stderr, diagnostics))
    conn = None
    successful = False
    phase = "initialize"
    try:
        conn = connect_to_agent(client, proc.stdin, proc.stdout)

        async def request(awaitable, setup=False):
            limit = min(deadline, time.monotonic() + 30) if setup else deadline
            return await _request(awaitable, checkpoint=checkpoint, deadline=limit,
                                  owner=owner, client=client, stderr_task=stderr_task, conn=conn)

        init = await request(conn.initialize(protocol_version=1, client_capabilities=ClientCapabilities()), setup=True)
        if init.protocol_version != 1:
            raise AcpFailure("TRAE 未协商 ACP v1")
        capabilities = init.model_dump(mode="json", by_alias=True).get("agentCapabilities") or {}
        if not capabilities.get("loadSession"):
            raise AcpFailure("TRAE ACP 不支持 session/load，不能建立可恢复会话")
        try:
            validate_agent_mcp_capabilities(capabilities, session_mcp_servers)
        except McpServerConfigError as error:
            raise AcpFailure(str(error)) from error
        if expected_session:
            phase = "session/load"
            client.session_id = expected_session
            await request(
                conn.load_session(
                    session_id=expected_session,
                    cwd=workspace,
                    mcp_servers=session_mcp_servers,
                ),
                setup=True,
            )
        else:
            phase = "session/new"
            session = await request(
                conn.new_session(cwd=workspace, mcp_servers=session_mcp_servers),
                setup=True,
            )
            if (not isinstance(session.session_id, str) or not 0 < len(session.session_id) <= 1024
                    or any(ord(ch) < 32 for ch in session.session_id)):
                raise AcpFailure("ACP Session ID 无效")
            client.session_id = session.session_id
        phase = "session/prompt"
        client.prompting = True
        result = await request(conn.prompt(session_id=client.session_id,
                                           prompt=[TextContentBlock(text=prompt)]))
        client.flush_preview(force=True)
        client.prompting = False
        checkpoint()
        if client.error or result.stop_reason != "end_turn":
            raise AcpFailure(client.error or ("ACP 请求额外权限后未正常结束本轮" if client.permission_denied
                                                else "ACP 未正常结束本轮"))
        output = "".join(client.parts[client.final_start:]).strip()
        if not output:
            raise AcpFailure("ACP 未返回最终答案")
        successful = True
        return output, client.session_id
    except QueryCancelled:
        raise
    except TimeoutError as error:
        raise TimeoutError(f"ACP {phase} 超时") from error
    except AcpFailure as error:
        raise AcpFailure(f"ACP {phase}：{error}{diagnostics.summary()}") from error
    except Exception as error:
        # SDK/RPC exceptions may contain arbitrary Agent-controlled data.
        raise AcpFailure(f"ACP {phase} 调用失败{diagnostics.summary()}") from error
    finally:
        # Chat resumes only after a clean process exit, never silently starts a new session.
        stopped = False
        persistence_error = None
        try:
            await owner.stop(graceful=successful)
            stopped = True
        except SessionPersistenceError as error:
            # The process is known stopped; fail this turn, not the Worker.
            stopped = True
            persistence_error = error
        except Exception as error:
            raise HostStopUnconfirmed("无法确认 ACP 进程树已停止") from error
        finally:
            try:
                if stopped and on_process_stopped is not None:
                    on_process_stopped(proc.pid, owner.process_start_time)
            finally:
                try:
                    if conn is not None:
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(conn.close(), 2)
                finally:
                    stderr_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await stderr_task
        if persistence_error is not None:
            raise persistence_error
