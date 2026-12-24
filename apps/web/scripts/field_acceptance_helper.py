#!/usr/bin/env python3
"""Read-only preflight, config comparison, backup rehearsal and report generator
for Engineer Wiki field acceptance (Issues #2, #4, #5).

This helper collects objective environment facts and rehearses offline SQLite
backups in isolated temporary copies. It NEVER fabricates PASS results for real
TRAE ACP execution, browser verification, or Skill runtime loading.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

APP_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = APP_ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from engineer_wiki_web.run_store import wal_runtime_supported
from engineer_wiki_web.skill_discovery import discover_skill

TRACKED_SKILLS = ("wiki-query", "wiki-deepquery", "wiki-ingest", "wiki-update")
TRACKED_TABLES = (
    "chat_sessions",
    "chat_turns",
    "runs",
    "run_events",
    "browser_identities",
    "knowledge_base_heads",
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _safe_cmd_output(argv: list[str], cwd: Path | None = None, timeout: float = 5.0) -> str | None:
    try:
        completed = subprocess.run(
            argv,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    output = (completed.stdout or completed.stderr or "").strip()
    return output.splitlines()[0].strip() if output else None


def resolve_config_paths(config_path: Path) -> dict[str, Any]:
    """Resolve workspace_root, KB Wiki paths and Raw Source locations safely."""
    resolved_config = config_path.expanduser().resolve()
    if not resolved_config.is_file():
        return {
            "exists": False,
            "config_path": str(resolved_config),
            "error": "配置文件不存在",
        }
    try:
        raw = yaml.safe_load(resolved_config.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        return {
            "exists": True,
            "config_path": str(resolved_config),
            "error": f"YAML 解析失败：{type(error).__name__}",
        }
    if not isinstance(raw, dict):
        return {
            "exists": True,
            "config_path": str(resolved_config),
            "error": "配置文件根节点必须为映射对象",
        }

    raw_workspace = raw.get("workspace_root", "../..")
    if not isinstance(raw_workspace, str) or not raw_workspace.strip():
        return {
            "exists": True,
            "config_path": str(resolved_config),
            "error": "workspace_root 必须为非空字符串",
        }
    ws_candidate = Path(raw_workspace).expanduser()
    if not ws_candidate.is_absolute():
        ws_candidate = resolved_config.parent / ws_candidate
    workspace_root = ws_candidate.resolve()

    knowledge_bases: dict[str, dict[str, Any]] = {}
    for entry in raw.get("knowledge_bases") or []:
        if not isinstance(entry, dict):
            continue
        kb_id = str(entry.get("knowledge_base_id") or entry.get("id") or "").strip()
        if not kb_id:
            continue
        raw_kb_path = str(entry.get("path") or "").strip()
        kb_path_obj = Path(raw_kb_path).expanduser()
        if not kb_path_obj.is_absolute():
            kb_path_obj = workspace_root / kb_path_obj
        resolved_kb_path = kb_path_obj.resolve()

        raw_sources: dict[str, dict[str, Any]] = {}
        for source in entry.get("raw_sources") or []:
            if not isinstance(source, dict):
                continue
            source_id = str(source.get("id") or "").strip()
            if not source_id:
                continue
            location = str(source.get("location") or "").strip()
            loc_path = Path(location).expanduser()
            if not loc_path.is_absolute():
                loc_path = workspace_root / loc_path
            resolved_loc = loc_path.resolve()
            raw_sources[source_id] = {
                "adapter": source.get("adapter"),
                "ref": source.get("ref"),
                "configured_location": location,
                "resolved_location": str(resolved_loc),
                "exists": resolved_loc.exists(),
            }

        knowledge_bases[kb_id] = {
            "configured_path": raw_kb_path,
            "resolved_path": str(resolved_kb_path),
            "exists": resolved_kb_path.exists(),
            "raw_sources": raw_sources,
        }

    return {
        "exists": True,
        "config_path": str(resolved_config),
        "configured_workspace_root": raw_workspace,
        "resolved_workspace_root": str(workspace_root),
        "workspace_exists": workspace_root.exists(),
        "database_path": str(workspace_root / "runtime" / "state" / "runs.sqlite3"),
        "knowledge_bases": knowledge_bases,
    }


def compare_configs(old_config: Path, new_config: Path) -> dict[str, Any]:
    """Compare resolved absolute paths between a legacy Web config and Monorepo config."""
    old_info = resolve_config_paths(old_config)
    new_info = resolve_config_paths(new_config)
    mismatches: list[str] = []

    if old_info.get("error"):
        mismatches.append(f"旧配置不可用：{old_info['error']}")
    if new_info.get("error"):
        mismatches.append(f"新配置不可用：{new_info['error']}")

    if not mismatches:
        if old_info["resolved_workspace_root"] != new_info["resolved_workspace_root"]:
            mismatches.append(
                "workspace_root 实际解析路径不一致："
                f"旧={old_info['resolved_workspace_root']} vs 新={new_info['resolved_workspace_root']}"
            )
        old_kbs = old_info["knowledge_bases"]
        new_kbs = new_info["knowledge_bases"]
        for kb_id in sorted(set(old_kbs) | set(new_kbs)):
            if kb_id not in old_kbs:
                mismatches.append(f"知识库 {kb_id} 仅存在于新配置")
                continue
            if kb_id not in new_kbs:
                mismatches.append(f"知识库 {kb_id} 在新配置中缺失")
                continue
            if old_kbs[kb_id]["resolved_path"] != new_kbs[kb_id]["resolved_path"]:
                mismatches.append(
                    f"知识库 {kb_id} Wiki 路径不一致："
                    f"旧={old_kbs[kb_id]['resolved_path']} vs 新={new_kbs[kb_id]['resolved_path']}"
                )
            old_raw = old_kbs[kb_id]["raw_sources"]
            new_raw = new_kbs[kb_id]["raw_sources"]
            for src_id in sorted(set(old_raw) | set(new_raw)):
                if src_id not in old_raw:
                    mismatches.append(f"知识库 {kb_id} Raw Source {src_id} 仅存在于新配置")
                    continue
                if src_id not in new_raw:
                    mismatches.append(f"知识库 {kb_id} Raw Source {src_id} 在新配置中缺失")
                    continue
                if old_raw[src_id]["resolved_location"] != new_raw[src_id]["resolved_location"]:
                    mismatches.append(
                        f"知识库 {kb_id} Raw Source {src_id} 路径不一致："
                        f"旧={old_raw[src_id]['resolved_location']} vs 新={new_raw[src_id]['resolved_location']}"
                    )

    return {
        "matched": len(mismatches) == 0,
        "mismatches": mismatches,
        "old": old_info,
        "new": new_info,
    }


def _count_tracked_tables(connection: sqlite3.Connection) -> dict[str, int | None]:
    existing = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    counts: dict[str, int | None] = {}
    for table in TRACKED_TABLES:
        if table not in existing:
            counts[table] = None
            continue
        # Table names come strictly from the constant TRACKED_TABLES allow-list.
        counts[table] = int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    return counts


def inspect_database_readonly(database: Path) -> dict[str, Any]:
    """Read-only inspection of RunStore SQLite metadata and key table row counts."""
    db_path = database.expanduser().resolve()
    if db_path.is_symlink() or not db_path.is_file():
        return {
            "exists": False,
            "path": str(db_path),
            "sqlite_version": sqlite3.sqlite_version,
            "wal_runtime_supported": wal_runtime_supported(),
        }
    uri = db_path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
        integrity_rows = connection.execute("PRAGMA integrity_check").fetchall()
        integrity = "ok" if integrity_rows == [("ok",)] else "failed"
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        user_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        counts = _count_tracked_tables(connection)
    return {
        "exists": True,
        "path": str(db_path),
        "size_bytes": db_path.stat().st_size,
        "sqlite_version": sqlite3.sqlite_version,
        "wal_runtime_supported": wal_runtime_supported(),
        "journal_mode": journal_mode,
        "user_version": user_version,
        "integrity_check": integrity,
        "table_counts": counts,
    }


def rehearse_backup_restore(database: Path, backup_out: Path) -> dict[str, Any]:
    """Create a verified offline SQLite backup and rehearse restoring it in an isolated temp copy.

    Never overwrites an existing backup file and never modifies the source database.
    """
    source_path = database.expanduser().resolve()
    if source_path.is_symlink() or not source_path.is_file():
        raise FileNotFoundError(f"源数据库不存在或不是普通文件：{source_path}")

    destination = backup_out.expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)

    try:
        source_uri = source_path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(source_uri, uri=True, timeout=5)) as source_conn:
            source_version = int(source_conn.execute("PRAGMA user_version").fetchone()[0])
            source_counts = _count_tracked_tables(source_conn)
            with closing(sqlite3.connect(destination, timeout=5)) as target_conn:
                source_conn.backup(target_conn)
                mode = target_conn.execute("PRAGMA journal_mode=delete").fetchone()[0]
                if mode != "delete":
                    raise RuntimeError(f"无法将备份切换为独立 delete 模式，当前为 {mode}")
                if target_conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise RuntimeError("备份完整性校验失败")
                if target_conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise RuntimeError("备份外键校验失败")

        backup_sha256 = _sha256_file(destination)

        with tempfile.TemporaryDirectory(prefix="engineer-wiki-restore-rehearsal-") as temp_dir:
            restored_db = Path(temp_dir) / "runtime" / "state" / "runs.sqlite3"
            restored_db.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(destination, restored_db)
            restored_info = inspect_database_readonly(restored_db)
            counts_match = restored_info.get("table_counts") == source_counts
            version_match = restored_info.get("user_version") == source_version
            if restored_info.get("integrity_check") != "ok" or not counts_match or not version_match:
                raise RuntimeError("隔离恢复副本核对未通过")
    except BaseException:
        destination.unlink(missing_ok=True)
        raise

    return {
        "status": "PASS",
        "source_path": str(source_path),
        "backup_path": str(destination),
        "backup_sha256": backup_sha256,
        "schema_version": source_version,
        "source_table_counts": source_counts,
        "restored_integrity_check": "ok",
        "restored_counts_match": True,
        "note": "仅验证数据库备份与隔离副本恢复；真实迁移仍需核对同停机点的 artifacts 并打开历史 Chat。",
    }


def collect_preflight(
    config_path: Path | None = None,
    home: Path | None = None,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    """Collect objective environment, config, Skill discovery, Parser and DB preflight facts."""
    cfg_path = config_path or (APP_ROOT / "config.yaml")
    config_info = resolve_config_paths(cfg_path)
    db_info: dict[str, Any]
    if config_info.get("database_path"):
        db_info = inspect_database_readonly(Path(config_info["database_path"]))
    else:
        db_info = {"exists": False, "path": None}

    trae_path = shutil.which("traecli")
    trae_version = _safe_cmd_output([trae_path, "--version"]) if trae_path else None
    node_path = shutil.which("node")
    node_version = _safe_cmd_output([node_path, "--version"]) if node_path else None
    git_commit = _safe_cmd_output(["git", "rev-parse", "--short", "HEAD"], cwd=repo_root)
    git_dirty = bool(_safe_cmd_output(["git", "status", "--porcelain"], cwd=repo_root))

    try:
        import engineer_wiki_document

        parser_info: dict[str, Any] = {
            "installed": True,
            "parser_version": getattr(engineer_wiki_document, "PARSER_VERSION", "unknown"),
        }
    except ImportError:
        parser_info = {"installed": False, "parser_version": None}

    skills = {name: discover_skill(name, home=home) for name in TRACKED_SKILLS}

    return {
        "collected_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "environment": {
            "os": f"{platform.system()} {platform.release()}",
            "machine": platform.machine(),
            "python": platform.python_version(),
            "node": node_version or "NOT_FOUND",
            "monorepo_commit": git_commit or "UNKNOWN",
            "monorepo_dirty": git_dirty,
        },
        "traecli": {
            "found": bool(trae_path),
            "path": trae_path,
            "version": trae_version or ("UNKNOWN" if trae_path else "NOT_FOUND"),
            "acp_probe_status": "NOT_RUN",
        },
        "parser": parser_info,
        "skills": {
            "agent_load_state": "UNKNOWN",
            "note": "文件发现可用不代表 TRAE ACP 已加载或实际调用 Skill。",
            "items": skills,
        },
        "config": config_info,
        "database": db_info,
        "manual_acceptance_status": {
            "issue_2_query_deepquery_S01_S07": "NOT_RUN",
            "issue_4_legacy_migration_5_1": "NOT_RUN",
            "issue_4_offline_docx_5_3": "NOT_RUN",
            "issue_5_production_acp_P01_P09": "NOT_RUN",
        },
    }


def render_acceptance_markdown(preflight: dict[str, Any]) -> str:
    """Render a pre-filled Markdown record template matching apps/web/docs/acceptance.md."""
    env = preflight["environment"]
    trae = preflight["traecli"]
    cfg = preflight["config"]
    db = preflight["database"]
    parser = preflight["parser"]
    skills = preflight["skills"]["items"]

    def _skill_line(name: str) -> str:
        item = skills.get(name, {})
        status = item.get("status", "unknown")
        scopes = ", ".join(item.get("scopes") or []) or "-"
        fp = item.get("fingerprint") or "-"
        return f"`{name}`: status=`{status}`, scopes=`{scopes}`, fingerprint=`{fp}`"

    kb_summary = "待填写"
    if cfg.get("knowledge_bases"):
        parts = []
        for kb_id, kb in cfg["knowledge_bases"].items():
            raws = ", ".join(
                f"{sid}={s['resolved_location']}" for sid, s in kb.get("raw_sources", {}).items()
            )
            parts.append(f"{kb_id}: wiki={kb['resolved_path']}" + (f" ({raws})" if raws else ""))
        kb_summary = "; ".join(parts)

    counts = db.get("table_counts") or {}
    counts_summary = (
        f"chat_sessions={counts.get('chat_sessions')}, "
        f"chat_turns={counts.get('chat_turns')}, "
        f"runs={counts.get('runs')}, "
        f"run_events={counts.get('run_events')}, "
        f"browser_identities={counts.get('browser_identities')}"
        if db.get("exists")
        else "数据库未初始化或未找到"
    )

    lines = [
        "# Engineer Wiki 实机验收记录（预填模板）",
        "",
        f"> 预检采集时间（UTC）：`{preflight['collected_at_utc']}`",
        "> 本文件仅自动填入客观环境与静态预检信息；**所有真实 TRAE ACP、浏览器交互、旧实例历史会话与离线断网项默认保持 `NOT_RUN`**，须实机执行后手动核对并填写。",
        "",
        "## 一、环境与预检信息（对应 `acceptance.md` 5.5 节）",
        "",
        "| 项目 | 实际记录 |",
        "|---|---|",
        f"| OS / CPU / Python / Node | {env['os']} / {env['machine']} / Python {env['python']} / Node {env['node']} |",
        f"| Monorepo commit / 旧 Web commit | `{env['monorepo_commit']}`{' (dirty)' if env['monorepo_dirty'] else ''} / 待填写 |",
        f"| TRAE CLI 版本及登录状态 | {trae['version']}（登录状态与 `acp_probe`：NOT_RUN） |",
        f"| 解析器版本（engineer-wiki-document） | {parser['parser_version'] if parser['installed'] else 'NOT_INSTALLED'} |",
        f"| 新实例 `workspace_root` 绝对路径 | `{cfg.get('resolved_workspace_root', '未配置')}`（与旧实例一致性：待执行 `compare-config`） |",
        f"| Wiki 与 Raw Source 实际解析路径 | {kb_summary} |",
        f"| SQLite 路径 / `user_version` / `journal_mode` | `{db.get('path') or '未找到'}` / `v{db.get('user_version', '?')}` / `{db.get('journal_mode', '?')}`（integrity=`{db.get('integrity_check', '?')}`） |",
        f"| 迁移前表行数 | {counts_summary} |",
        "| 备份 SHA-256 / 隔离恢复副本检查 | 待执行 `rehearse-backup` |",
        "| 历史 Chat 抽查结果 / Browser Profile | NOT_RUN |",
        f"| Query / DeepQuery Skill 发现状态 | {_skill_line('wiki-query')}；{_skill_line('wiki-deepquery')}（Agent Runtime 保持 `UNKNOWN`） |",
        f"| Ingest / Update Skill 发现状态 | {_skill_line('wiki-ingest')}；{_skill_line('wiki-update')}（Agent Runtime 保持 `UNKNOWN`） |",
        "",
        "## 二、分 Issue 实机验收项（执行后将 NOT_RUN 更新为 PASS / FAIL 并附 ID 与日志）",
        "",
        "### Issue #2 — 真实 TRAE ACP Query / DeepQuery（S01–S07）",
        "",
        "| ID | 检查项 | 结果 | Chat / Run ID / Evidence Locator / 备注 |",
        "|---|---|---|---|",
        "| A02 | `python -m engineer_wiki_web.acp_probe` 两轮恢复 | NOT_RUN | |",
        "| S01 | 普通 Query（Wiki 已知事实 + 页面引用） | NOT_RUN | |",
        "| S02 | 追问沿用原 ACP Session 上下文 | NOT_RUN | |",
        "| S03 | Wiki 不存在但 Raw 存在的事实（普通 Query 不读 Raw） | NOT_RUN | |",
        "| S04 | DeepQuery 访问授权 Raw + 固定 Revision & Locator | NOT_RUN | |",
        "| S05 | DOCX 段落/表格 DeepQuery（原文 block Locator） | NOT_RUN | |",
        "| S06 | 未授权 Raw Source 拒绝访问 | NOT_RUN | |",
        "| S07 | 取消进行中的 Query / DeepQuery 并回收进程与目录 | NOT_RUN | |",
        "",
        "### Issue #4 — 旧实例迁移与离线 DOCX Parser（5.1 / 5.3）",
        "",
        "| 项目 | 结果 | 关键记录（SHA-256 / 行数 / Locator） |",
        "|---|---|---|",
        "| 5.1 配置绝对路径一致（`compare-config`） | NOT_RUN | |",
        "| 5.1 SQLite 备份与隔离副本恢复（`rehearse-backup`） | NOT_RUN | |",
        "| 5.1 同 Browser Profile 抽查 >=3 条历史 Chat | NOT_RUN | |",
        "| 5.3 干净环境断网安装 offline bundle + DOCX Ingest/Update | NOT_RUN | |",
        "",
        "### Issue #5 — 真实 TRAE ACP Production Job（P01–P09）",
        "",
        "| ID | 检查项 | 结果 | Job ID / Candidate ID / 四类报告状态 |",
        "|---|---|---|---|",
        "| P01 | Skill 预检（缺失或冲突拒绝创建） | NOT_RUN | |",
        "| P02 | 完整启动器 Production Worker 心跳就绪 | NOT_RUN | |",
        "| P03 | 小范围 Ingest 交付唯一 Candidate | NOT_RUN | |",
        "| P04 | 小范围 Update 仅改范围内容 | NOT_RUN | |",
        "| P05–P06 | 四类报告完整且 Snapshot / Revision / Manifest 绑定一致 | NOT_RUN | |",
        "| P07 | 历史不可恢复 Revision 标记 BLOCKED 且阻断批准 | NOT_RUN | |",
        "| P08 | Agent Runtime 诚实保持 `UNKNOWN` | NOT_RUN | |",
        "| P09 | 正常重启后 Candidate / 报告持久且 Published Head 不变 | NOT_RUN | |",
        "",
    ]
    return "\n".join(lines)


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(
        description="Engineer Wiki 实机验收预检、配置对比、备份演练与记录模板生成工具"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_pre = sub.add_parser("preflight", help="采集本机环境、配置、Skill 发现与只读数据库状态")
    p_pre.add_argument("--config", type=Path, default=None, help="config.yaml 路径（默认 apps/web/config.yaml）")
    p_pre.add_argument("--home", type=Path, default=None, help="用于检查全局 Skill 的用户主目录")

    p_cmp = sub.add_parser("compare-config", help="核对旧 Web config.yaml 与新 Monorepo config.yaml 的绝对路径")
    p_cmp.add_argument("--old-config", type=Path, required=True)
    p_cmp.add_argument("--new-config", type=Path, required=True)

    p_bak = sub.add_parser("rehearse-backup", help="生成离线一致性 SQLite 备份并在隔离临时目录演练恢复")
    p_bak.add_argument("--database", type=Path, required=True, help="源 runs.sqlite3 路径（需先停止全部服务）")
    p_bak.add_argument("--backup-out", type=Path, required=True, help="新备份文件输出路径（拒绝覆盖已有文件）")

    p_rep = sub.add_parser("render-report", help="生成预填环境信息且所有实机项保持 NOT_RUN 的验收记录 Markdown")
    p_rep.add_argument("--config", type=Path, default=None)
    p_rep.add_argument("--home", type=Path, default=None)
    p_rep.add_argument("--output", type=Path, default=None, help="写入文件路径；省略时输出到标准输出")

    args = parser.parse_args(argv)

    if args.command == "preflight":
        result = collect_preflight(config_path=args.config, home=args.home)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "compare-config":
        result = compare_configs(args.old_config, args.new_config)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["matched"] else 2

    if args.command == "rehearse-backup":
        try:
            result = rehearse_backup_restore(args.database, args.backup_out)
        except (OSError, sqlite3.Error, RuntimeError) as error:
            print(json.dumps({"status": "FAIL", "error": str(error)}, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    preflight = collect_preflight(config_path=args.config, home=args.home)
    markdown = render_acceptance_markdown(preflight)
    if args.output is not None:
        output_path = args.output.expanduser().resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(markdown, encoding="utf-8")
        print(f"已生成实机验收预填模板：{output_path}")
    else:
        print(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
