"""Start and supervise the local Engineer Wiki workbench."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack, suppress
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from .acp_client import AcpFailure, HostStopUnconfirmed
from .acp_probe import probe
from .acp_process import SessionPersistenceError
from .agent_runtime import RuntimeConfigError, get_runtime
from .config import load_config
from .query_worker import QueryFailure, TraeAcpHost
from .production_store import ProductionJobStore
from .run_store import RunStoreError, web_run_store
from .settings import Settings


HOST = "127.0.0.1"
API_PORT = 8000
HTTP = build_opener(ProxyHandler({}))


def _port(value: str) -> int:
    port = int(value)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("端口必须在 1–65535 之间")
    return port


def _check_port(port: int) -> None:
    with socket.socket() as listener:
        if os.name == "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            listener.bind((HOST, port))
        except OSError as error:
            raise RuntimeError(f"端口 {port} 被占用或无法绑定。请为该服务选择其他端口。") from error


def _find_trae() -> None:
    if shutil.which("traecli"):
        return
    local_app_data = os.environ.get("LOCALAPPDATA")
    if os.name == "nt" and local_app_data:
        bin_dir = Path(local_app_data) / "Programs" / "TraeCLI" / "bin"
        if (bin_dir / "traecli.cmd").is_file() or (bin_dir / "traecli.exe").is_file():
            os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
            return
    raise RuntimeError("找不到 traecli。请安装并登录 TRAE CLI，并确保当前进程能找到它。")


def _start(command: list[str], cwd: Path, cleanup: ExitStack) -> subprocess.Popen:
    options = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt" else {"start_new_session": True}
    )
    process = subprocess.Popen(command, cwd=cwd, **options)
    cleanup.callback(_stop, process)
    return process


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        process.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)
    except OSError:
        with suppress(ProcessLookupError):
            process.terminate()
    try:
        process.wait(timeout=12)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            process.kill()
        process.wait()


def _check_processes(processes: dict[str, subprocess.Popen]) -> None:
    for name, process in processes.items():
        code = process.poll()
        if code is not None:
            raise RuntimeError(f"{name} 已退出（退出码 {code}）。请检查上方日志。")


def _wait_for(ready, description: str, processes: dict[str, subprocess.Popen]) -> None:
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        _check_processes(processes)
        if ready():
            return
        time.sleep(0.2)
    raise RuntimeError(f"等待{description}超时。请检查上方日志。")


def _web_ready(web_url: str) -> bool:
    try:
        with HTTP.open(web_url, timeout=1) as page:
            if page.status != 200:
                return False
        with HTTP.open(web_url + "/api/v1/health", timeout=1) as response:
            return json.load(response).get("service") == "engineer-wiki-web"
    except (URLError, OSError, ValueError):
        return False


def run(args: argparse.Namespace) -> None:
    project = Path(__file__).resolve().parents[2]
    frontend = project / "frontend"
    vite = frontend / "node_modules" / "vite" / "bin" / "vite.js"
    node = shutil.which("node")
    if not node or not vite.is_file():
        raise RuntimeError("请安装 Node.js，并从 Monorepo 根目录运行 npm --prefix apps/web/frontend ci。")
    if API_PORT == args.frontend_port:
        raise RuntimeError("API 和前端必须使用不同的端口。")
    _check_port(API_PORT)
    _check_port(args.frontend_port)

    settings = Settings.from_project()
    config = load_config(settings)
    if config.config is None:
        detail = "；".join(config.errors)
        raise RuntimeError(f"无法加载知识库配置 {settings.config_display_path}。{detail}")

    store = None
    worker_id = None
    deepquery_worker_id = None
    production_worker_id = None
    deepquery_enabled = False
    production_enabled = False
    production_worker_command = None
    production_worker_started_at = None
    runtime_arg = getattr(args, "runtime", None)
    runtime_extra_args = ["--runtime", runtime_arg] if runtime_arg else []
    if not args.web_only:
        try:
            runtime_spec = get_runtime(runtime_arg)
        except RuntimeConfigError as error:
            raise RuntimeError(f"Agent Runtime 配置无效：{error}") from error
        if runtime_spec.runtime_id == "trae-acp":
            _find_trae()
        print(
            f"正在验证 {runtime_spec.display_name}（{runtime_spec.runtime_id}）。"
            "诊断使用合成 Wiki，包含两轮问答。",
            flush=True,
        )
        try:
            host = (
                TraeAcpHost(timeout=120)
                if runtime_arg is None
                else TraeAcpHost(timeout=120, runtime=runtime_spec.runtime_id)
            )
            probe(host)
        except (
            AcpFailure, QueryFailure, SessionPersistenceError,
            HostStopUnconfirmed, TimeoutError, RuntimeConfigError, ValueError,
        ) as error:
            raise RuntimeError(f"ACP 预检失败（{runtime_spec.runtime_id}）：{error}") from error
        store = web_run_store(settings.workspace_root)
        worker_id = "acp-" + uuid.uuid4().hex
        deepquery_enabled = any(item.raw_sources for item in config.config.knowledge_bases)
        production_enabled = deepquery_enabled
        if deepquery_enabled:
            deepquery_worker_id = "deepquery-" + uuid.uuid4().hex
        if production_enabled:
            production_worker_id = "production-" + uuid.uuid4().hex

    url = f"http://{HOST}:{args.frontend_port}"
    processes: dict[str, subprocess.Popen] = {}
    with ExitStack() as cleanup:
        processes["Web API"] = _start([
            sys.executable, "-m", "uvicorn", "engineer_wiki_web.main:app",
            "--host", HOST, "--port", str(API_PORT), "--no-proxy-headers",
        ], project, cleanup)
        processes["Web 前端"] = _start([
            node, str(vite), "--host", HOST, "--port", str(args.frontend_port), "--strictPort",
        ], frontend, cleanup)
        _wait_for(lambda: _web_ready(url), "工作台", processes)
        if store is not None and worker_id is not None:
            processes["TRAE Query Worker"] = _start([
                sys.executable, "-m", "engineer_wiki_web.query_worker",
                "--worker-id", worker_id,
                *runtime_extra_args,
            ], project, cleanup)
            _wait_for(lambda: store.query_worker_available(worker_id), "问答 Worker 心跳", processes)
            if deepquery_enabled and deepquery_worker_id is not None:
                processes["TRAE DeepQuery Worker"] = _start([
                    sys.executable, "-m", "engineer_wiki_web.deepquery_worker",
                    "--worker-id", deepquery_worker_id,
                    *runtime_extra_args,
                ], project, cleanup)
                _wait_for(
                    lambda: store.deepquery_worker_available(deepquery_worker_id),
                    "DeepQuery Worker 心跳", processes,
                )
            if production_enabled and production_worker_id is not None:
                production_worker_command = [
                    sys.executable, "-m", "engineer_wiki_web.production_worker",
                    "--worker-id", production_worker_id,
                    "--supervisor-managed",
                    *runtime_extra_args,
                ]
                processes["TRAE Production Worker"] = _start(
                    production_worker_command, project, cleanup,
                )
                production_worker_started_at = time.monotonic()
                production_jobs = ProductionJobStore(store)
                _wait_for(
                    lambda: production_jobs.worker_available(production_worker_id),
                    "Production Worker 心跳", processes,
                )
        mode = "普通与深度对话及生产任务" if production_enabled else (
            "普通与深度对话" if deepquery_enabled else (
                "普通对话" if store is not None else "仅 Web"
            )
        )
        print(f"工作台已就绪（{mode}） {url}。按 Ctrl+C 停止。", flush=True)
        worker_restart_failures = 0
        while True:
            if (
                production_worker_command is not None
                and production_worker_id is not None
                and "TRAE Production Worker" in processes
                and processes["TRAE Production Worker"].poll() is not None
            ):
                now = time.monotonic()
                if (
                    production_worker_started_at is not None
                    and now - production_worker_started_at >= 60
                ):
                    worker_restart_failures = 0
                if worker_restart_failures >= 3:
                    raise RuntimeError("Production Worker 连续快速退出 3 次，已停止自动重启。")
                worker_restart_failures += 1
                delay = min(2 ** (worker_restart_failures - 1), 5)
                print(
                    f"Production Worker 已退出，{delay} 秒后重新启动（第 {worker_restart_failures} 次）。",
                    flush=True,
                )
                time.sleep(delay)
                processes["TRAE Production Worker"] = _start(
                    production_worker_command, project, cleanup,
                )
                production_worker_started_at = time.monotonic()
                time.sleep(0.5)
            _check_processes(processes)
            time.sleep(0.5)


def main() -> int:
    parser = argparse.ArgumentParser(description="启动 Engineer Wiki 对话工作台")
    parser.add_argument("--frontend-port", type=_port, default=5173)
    parser.add_argument("--web-only", action="store_true", help="仅启动前端和 API，不启动问答")
    parser.add_argument(
        "--runtime", default=None,
        help="Agent Runtime ID（默认 trae-acp，可选 claude-acp / codex-acp / custom-acp）",
    )
    parser.add_argument("--external-isolation-confirmed", action="store_true", help=argparse.SUPPRESS)
    try:
        run(parser.parse_args())
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, RunStoreError, sqlite3.Error) as error:
        print(f"启动失败：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
