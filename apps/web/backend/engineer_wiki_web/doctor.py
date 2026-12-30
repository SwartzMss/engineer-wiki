"""One-command environment and configuration self-check (`engineer-wiki-doctor`)."""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

from .acp_mcp import check_mcp_server_readiness
from .agent_runtime import RuntimeConfigError, default_runtime_id, describe_runtimes, get_runtime
from .config import load_config
from .deepquery_snapshot import PARSER_VERSION
from .run_store import RunStore, RunStoreError
from .settings import PROJECT_ROOT, Settings
from .skill_discovery import discover_skill
from .snapshot_service import SnapshotError, SnapshotService
from .validation import validate_knowledge_base


def _check(
    key: str,
    status: str,
    message: str,
    *,
    action: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "key": key,
        "status": status,  # "ok" | "warn" | "error"
        "message": message,
        "action": action,
        "details": details or {},
    }


def init_config_from_example(config_path: Path, example_path: Path) -> Path:
    """Create `config.yaml` from `config.example.yaml` without overwriting an existing file."""
    if config_path.exists() or config_path.is_symlink():
        raise FileExistsError(f"配置文件已存在，拒绝覆盖：{config_path}")
    if example_path.is_symlink() or not example_path.is_file():
        raise FileNotFoundError(f"找不到样例配置文件：{example_path}")
    config_path.parent.mkdir(parents=True, exist_ok=True)
    data = example_path.read_bytes()
    # Exclusive create closes the exists()/copy race and never follows a planted link.
    with config_path.open("xb") as stream:
        stream.write(data)
    return config_path


def run_doctor(
    settings: Settings,
    *,
    project_root: Path | None = None,
    runtime: str | None = None,
) -> dict[str, Any]:
    """Inspect local Python, Node, config, SQLite admin, parsers, runtime, Skills, and KBs."""
    app_root = (project_root or PROJECT_ROOT).resolve()
    checks: list[dict[str, Any]] = []

    # 1. Python runtime
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info >= (3, 11):
        checks.append(_check("python", "ok", f"Python {py_ver}", details={"version": py_ver}))
    else:
        checks.append(_check(
            "python", "error", f"Python {py_ver} 低于最低要求 3.11",
            action="请使用 Python 3.11+ 创建虚拟环境并重新安装依赖。",
            details={"version": py_ver},
        ))

    # 2. Monorepo Python packages (DOCX parser)
    if PARSER_VERSION != "unavailable":
        checks.append(_check(
            "document_parser", "ok",
            f"engineer-wiki-document 已安装（v{PARSER_VERSION}）",
            details={"version": PARSER_VERSION},
        ))
    else:
        checks.append(_check(
            "document_parser", "warn",
            "engineer-wiki-document 未安装，DOCX 解析不可用",
            action="运行 python apps/web/scripts/install.py 安装共享 DOCX 解析器。",
        ))

    # 3. Git binary
    if shutil.which("git"):
        checks.append(_check("git", "ok", "Git 可执行文件可用"))
    else:
        checks.append(_check(
            "git", "warn", "未找到 git 可执行文件，Git Raw Source 无法固定版本",
            action="请安装 Git 并加入 PATH。",
        ))

    # 4. Frontend runtime (Vite dev vs built static dist)
    frontend_dir = app_root / "frontend"
    node_bin = shutil.which("node")
    vite_js = frontend_dir / "node_modules" / "vite" / "bin" / "vite.js"
    dist_index = frontend_dir / "dist" / "index.html"
    if vite_js.is_file() and node_bin:
        checks.append(_check(
            "frontend", "ok",
            "前端 Vite 开发依赖已就绪" + ("（且存在 dist 静态构建）" if dist_index.is_file() else ""),
            details={"node": True, "vite_ready": True, "dist_ready": dist_index.is_file()},
        ))
    elif dist_index.is_file():
        checks.append(_check(
            "frontend", "ok",
            "已存在 frontend/dist 静态构建，可直接通过 --serve-dist 单端口启动",
            action="启动命令：engineer-wiki-launch --serve-dist",
            details={"node": bool(node_bin), "vite_ready": False, "dist_ready": True},
        ))
    else:
        checks.append(_check(
            "frontend", "warn",
            "前端依赖未安装且未构建 frontend/dist",
            action="联网环境运行 npm --prefix apps/web/frontend ci；内网离线运行 node apps/web/frontend/scripts/install-offline.mjs",
            details={"node": bool(node_bin), "vite_ready": False, "dist_ready": False},
        ))

    # 5. Config file
    config_result = load_config(settings)
    if config_result.config is not None:
        checks.append(_check(
            "config", "ok",
            f"配置已加载（{len(config_result.config.knowledge_bases)} 个知识库）",
            details={
                "config_file": settings.config_display_path,
                "knowledge_base_count": len(config_result.config.knowledge_bases),
            },
        ))
    elif config_result.status == "missing":
        checks.append(_check(
            "config", "error",
            f"缺少配置文件：{settings.config_display_path}",
            action="运行 engineer-wiki-doctor --init-config 从 config.example.yaml 生成初始配置。",
            details={"config_file": settings.config_display_path},
        ))
    else:
        checks.append(_check(
            "config", "error",
            "配置校验失败：" + "；".join(config_result.errors),
            action=f"请修复 {settings.config_display_path} 后重新执行自检。",
            details={"errors": config_result.errors},
        ))

    # 6. Agent Runtime & Skills
    active_runtime_id = (runtime or "").strip() or default_runtime_id()
    try:
        spec = get_runtime(active_runtime_id)
        runtime_info = describe_runtimes()
        entry = next(
            (item for item in runtime_info["runtimes"] if item["runtime_id"] == spec.runtime_id),
            None,
        )
        if entry and entry["read_ready"] and entry["write_ready"]:
            checks.append(_check(
                "agent_runtime", "ok",
                f"Agent Runtime `{spec.runtime_id}` 读写模式均已就绪",
                details={"runtime_id": spec.runtime_id, "read_ready": True, "write_ready": True},
            ))
        elif entry and entry["read_ready"]:
            checks.append(_check(
                "agent_runtime", "warn",
                f"Agent Runtime `{spec.runtime_id}` 仅只读模式就绪，写入模式未配置（{entry['write_status']}）",
                action="如需运行生产任务，请配置写入命令或改用完整运行时。",
                details={"runtime_id": spec.runtime_id, "read_ready": True, "write_ready": False},
            ))
        else:
            checks.append(_check(
                "agent_runtime", "warn",
                f"Agent Runtime `{spec.runtime_id}` 当前不可用（仅阅读/搜索/图谱仍可用 --web-only 启动）",
                action=(
                    "请安装并登录 traecli，或通过 --runtime / ENGINEER_WIKI_AGENT_RUNTIME 切换运行时。"
                    if spec.runtime_id == "trae-acp"
                    else f"请检查 `{spec.runtime_id}` 所需可执行文件或环境变量配置。"
                ),
                details={"runtime_id": spec.runtime_id, "read_ready": False, "write_ready": False},
            ))
        skills_required = spec.require_skills
    except RuntimeConfigError as error:
        checks.append(_check(
            "agent_runtime", "error", str(error),
            action="请检查 --runtime 或 ENGINEER_WIKI_AGENT_RUNTIME 设置。",
        ))
        skills_required = False

    skill_statuses: dict[str, str] = {}
    missing_skills: list[str] = []
    for name in ("wiki-query", "wiki-deepquery", "wiki-ingest", "wiki-update"):
        found = discover_skill(name)
        skill_statuses[name] = found["status"]
        if found["status"] != "available":
            missing_skills.append(f"{name}({found['status']})")
    if not missing_skills:
        checks.append(_check(
            "skills", "ok",
            "4 个核心 Wiki Skills 均已安装且有效",
            details={"skills": skill_statuses},
        ))
    else:
        checks.append(_check(
            "skills",
            "warn",
            f"以下全局 Wiki Skills 未就绪：{', '.join(missing_skills)}"
            + ("" if skills_required else "（当前非 TRAE 运行时可跳过）"),
            action="运行 python packages/wiki-skills/scripts/install.py --target ~/.trae/skills --force",
            details={"skills": skill_statuses, "required": skills_required},
        ))

    # 7. SQLite database, bootstrap admin, and per-KB status
    kb_summaries: list[dict[str, Any]] = []
    if config_result.config is not None:
        try:
            store = RunStore.for_workspace(settings.workspace_root)
            with store._connection() as connection:
                admin_count = int(connection.execute(
                    "SELECT COUNT(*) FROM users WHERE is_admin=1 AND enabled=1"
                ).fetchone()[0])
                user_count = int(connection.execute(
                    "SELECT COUNT(*) FROM users WHERE enabled=1"
                ).fetchone()[0])
            if admin_count > 0:
                checks.append(_check(
                    "admin_account", "ok",
                    f"本地账号已初始化（启用账号 {user_count} 个，管理员 {admin_count} 个）",
                    details={"enabled_users": user_count, "enabled_admins": admin_count},
                ))
            else:
                checks.append(_check(
                    "admin_account", "warn",
                    "尚未创建首个本地管理员账号，登录界面将无法登录",
                    action="运行 engineer-wiki-admin 初始化首个系统管理员。",
                    details={"enabled_users": user_count, "enabled_admins": 0},
                ))

            snapshot_service = SnapshotService(store, settings.workspace_root)
            unimported_kbs: list[str] = []
            quarantined_kbs: list[str] = []
            corrupt_kbs: list[str] = []
            invalid_kbs: list[str] = []
            for kb in config_result.config.knowledge_bases:
                validation = validate_knowledge_base(kb, settings.workspace_root)
                head = None
                head_error = None
                try:
                    head = snapshot_service.get_head(kb.knowledge_base_id)
                except SnapshotError as error:
                    head_error = error.code
                if head_error is not None:
                    corrupt_kbs.append(kb.knowledge_base_id)
                elif head is None:
                    unimported_kbs.append(kb.knowledge_base_id)
                elif head["status"] != "published":
                    quarantined_kbs.append(kb.knowledge_base_id)
                if validation.status != "ready":
                    invalid_kbs.append(kb.knowledge_base_id)
                kb_summaries.append({
                    "knowledge_base_id": kb.knowledge_base_id,
                    "display_name": kb.display_name,
                    "initialized": head is not None,
                    "head_status": (
                        "corrupt" if head_error is not None
                        else head["status"] if head is not None else "not_imported"
                    ),
                    "head_error": head_error,
                    "raw_source_count": len(kb.raw_sources),
                    "validation_status": validation.status,
                })
            if corrupt_kbs:
                checks.append(_check(
                    "knowledge_base_heads", "error",
                    f"有 {len(corrupt_kbs)} 个知识库的 Published Head 或 Artifact Store 损坏：{', '.join(corrupt_kbs)}",
                    action="请停止服务并按备份恢复 runtime/state 与 runtime/artifacts，不要重新初始化覆盖。",
                    details={"knowledge_bases": corrupt_kbs},
                ))
            if quarantined_kbs:
                checks.append(_check(
                    "knowledge_base_quarantine", "warn",
                    f"有 {len(quarantined_kbs)} 个知识库处于隔离状态，普通读取已关闭：{', '.join(quarantined_kbs)}",
                    action="请由 KB 管理员完成未分类内容的 Re-import 审核与发布。",
                    details={"knowledge_bases": quarantined_kbs},
                ))
            if invalid_kbs:
                checks.append(_check(
                    "knowledge_base_config", "warn",
                    f"有 {len(invalid_kbs)} 个知识库配置校验未通过：{', '.join(invalid_kbs)}",
                    action="请在 Web 工作台「配置状态」或 config.yaml 中修正对应路径与 Raw Source。",
                    details={"knowledge_bases": invalid_kbs},
                ))

            configured_mcp = [
                (kb.knowledge_base_id, server)
                for kb in config_result.config.knowledge_bases
                for server in kb.mcp_servers
            ]
            if configured_mcp:
                mcp_issues: list[str] = []
                for kb_id, server in configured_mcp:
                    for issue in check_mcp_server_readiness(server):
                        mcp_issues.append(f"{kb_id}/{server.name}: {issue}")
                if mcp_issues:
                    checks.append(_check(
                        "mcp_servers", "warn",
                        f"已配置 {len(configured_mcp)} 个外部只读 MCP Server，其中 {len(mcp_issues)} 项未就绪："
                        + "；".join(mcp_issues[:5]),
                        action="请检查外部 MCP Server 可执行文件路径及宿主机环境变量配置。",
                        details={"count": len(configured_mcp), "issues": mcp_issues},
                    ))
                else:
                    checks.append(_check(
                        "mcp_servers", "ok",
                        f"已配置 {len(configured_mcp)} 个外部只读 MCP Server，命令与环境变量均就绪",
                        details={"count": len(configured_mcp)},
                    ))
            if unimported_kbs:
                checks.append(_check(
                    "knowledge_bases", "warn",
                    f"有 {len(unimported_kbs)} 个知识库尚未初始化：{', '.join(unimported_kbs)}",
                    action="启动 Web 工作台并登录管理员后，在页面中点击「立即初始化知识库」即可完成冷启动。",
                    details={"knowledge_bases": kb_summaries},
                ))
            else:
                checks.append(_check(
                    "knowledge_bases", "ok",
                    f"全部 {len(kb_summaries)} 个知识库均已完成初始化",
                    details={"knowledge_bases": kb_summaries},
                ))
        except (OSError, sqlite3.Error, RunStoreError) as error:
            checks.append(_check(
                "admin_account", "error",
                f"无法打开运行状态库：{error}",
                action="请检查 workspace_root 权限与 SQLite 状态。",
            ))

    error_count = sum(item["status"] == "error" for item in checks)
    warn_count = sum(item["status"] == "warn" for item in checks)
    overall = "error" if error_count else ("warn" if warn_count else "ok")
    return {
        "overall": overall,
        "error_count": error_count,
        "warning_count": warn_count,
        "checks": checks,
        "knowledge_bases": kb_summaries,
    }


def _print_report(report: dict[str, Any]) -> None:
    icons = {"ok": "[OK]  ", "warn": "[WARN]", "error": "[ERR] "}
    print(f"Engineer Wiki Doctor — 总体状态: {report['overall'].upper()} "
          f"(errors={report['error_count']}, warnings={report['warning_count']})")
    for item in report["checks"]:
        print(f"  {icons.get(item['status'], '[?]')} {item['key']}: {item['message']}")
        if item.get("action"):
            print(f"         -> 建议: {item['action']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="检查 Engineer Wiki 本地环境、配置、管理员账号、运行时与知识库就绪状态",
    )
    parser.add_argument("--config", type=Path, default=None, help="可选 config.yaml 路径")
    parser.add_argument("--runtime", default=None, help="指定待检查的 Agent Runtime ID")
    parser.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    parser.add_argument(
        "--init-config",
        action="store_true",
        help="当配置文件不存在时，从 config.example.yaml 安全生成一份初始 config.yaml（不覆盖已有文件）",
    )
    args = parser.parse_args(argv)

    config_path = args.config.expanduser().resolve() if args.config else (PROJECT_ROOT / "config.yaml")
    if args.init_config:
        example_path = PROJECT_ROOT / "config.example.yaml"
        try:
            created = init_config_from_example(config_path, example_path)
            if not args.json:
                print(f"已从样例创建配置文件：{created}")
        except (FileExistsError, FileNotFoundError, OSError) as error:
            print(f"初始化配置失败：{error}", file=sys.stderr)
            return 1

    settings = Settings.from_config_path(config_path) if args.config else Settings.from_project()
    report = run_doctor(settings, runtime=args.runtime)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_report(report)
    return 1 if report["error_count"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
