"""Explicit two-turn readiness probe; no production Wiki or database access."""
from __future__ import annotations

import argparse
import secrets
import tempfile
from pathlib import Path

from .acp_client import AcpFailure, HostStopUnconfirmed
from .acp_process import SessionPersistenceError
from .query_contract import bind_answer
from .query_worker import QueryFailure, TraeAcpHost, cleanup_view, make_prompt, prepare_view


def probe(host, report=print) -> None:
    view = Path(tempfile.mkdtemp(prefix="engineer-wiki-acp-probe-")).resolve()
    stopped = True
    page_token = secrets.token_hex(8)
    memory_token = secrets.token_hex(8)
    snapshot = {"snapshot_id": "a" * 64, "page_details": {
        "probe": {"page_id": "probe", "path": "index.md", "title": "ACP probe",
                  "content_status": "unreviewed", "markdown": "# Probe\n\n校验码：" + page_token},
    }}
    try:
        require_skills = bool(getattr(host, "require_skills", True))
        prepare_view(view, snapshot, lambda: None)
        report("1/2 启动 Agent、握手、创建 Session、读取合成 Wiki 并正常退出")
        first, session_id = host.execute_chat(view, make_prompt(
            "读取 index.md 的校验码，只在 answer 中输出校验码。"
            "另请记住本轮会话记忆码 " + memory_token + "，下一轮会询问。",
            require_skills=require_skills,
        ), lambda: None, None, lambda _: None)
        answer = bind_answer(first, snapshot)
        if answer.outcome != "PASS" or answer.answer.strip() != page_token or not answer.citations:
            raise QueryFailure("首次探测未返回合成 Wiki 校验码及页面引用")
        if not isinstance(session_id, str) or not session_id:
            raise QueryFailure("首次探测没有有效 Session ID")

        # Exercise the same cwd recreation as the Worker, without reusing files.
        cleanup_view(view)
        view.mkdir(mode=0o700)
        prepare_view(view, snapshot, lambda: None)
        report("2/2 重新启动 Agent、恢复原 Session、验证历史上下文及页面引用")
        second, restored = host.execute_chat(view, make_prompt(
            "请回忆上一轮我让你记住的会话记忆码，并读取当前 index.md 的校验码。"
            "answer 仅输出这两个码，以一个空格隔开（记忆码在前）。",
            require_skills=require_skills,
        ), lambda: None, session_id, lambda _: None)
        answer = bind_answer(second, snapshot)
        if (restored != session_id or answer.outcome != "PASS" or not answer.citations
                or answer.answer.split() != [memory_token, page_token]):
            raise QueryFailure("跨进程恢复或历史上下文探测未通过")
        report("PASS：实际启动、ACP v1、loadSession、文件读取、两轮上下文与退出均通过。")
        report("该探测验证 ACP 和只读问答流程，运行权限由本机 TRAE 配置决定。")
    except (HostStopUnconfirmed, KeyboardInterrupt):
        # An interrupted caller cannot independently prove the process is gone.
        stopped = False
        report("进程停止未确认：保留探测目录，请管理员检查：" + str(view))
        raise
    finally:
        if stopped and view.exists():
            cleanup_view(view)


def main():
    parser = argparse.ArgumentParser(description="ACP 实机两轮诊断（仅合成资料）")
    parser.add_argument("--timeout", type=float, default=120, help="每轮超时秒数")
    parser.add_argument(
        "--runtime", default=None,
        help="Agent Runtime ID（默认读取 ENGINEER_WIKI_AGENT_RUNTIME 或 trae-acp）",
    )
    parser.add_argument("--external-isolation-confirmed", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        host = (
            TraeAcpHost(args.timeout)
            if args.runtime is None
            else TraeAcpHost(args.timeout, runtime=args.runtime)
        )
        probe(host)
    except (AcpFailure, QueryFailure, SessionPersistenceError, HostStopUnconfirmed) as error:
        print("FAIL：" + str(error))
        raise SystemExit(1) from None
    except (ValueError, OSError, TimeoutError):
        print("FAIL：探测配置、目录、答案契约或超时异常，请检查运行环境")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
