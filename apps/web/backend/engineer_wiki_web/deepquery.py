"""Read-only DeepQuery preflight for explicitly configured Raw Sources."""
from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

from .models import KnowledgeBase
from .paths import PathPolicyError, is_mount_point, reject_symlink_components, resolve_raw_source_path
from .skill_discovery import discover_skills


def inspect_raw_sources(knowledge_base: KnowledgeBase, workspace_root: Path) -> list[dict[str, Any]]:
    """Check only explicitly configured paths; never discover arbitrary nearby repos."""
    workspace = workspace_root.resolve(strict=True)
    results = []
    for source in knowledge_base.raw_sources:
        base = {
            "id": source.id,
            "adapter": source.adapter,
            "location": source.location,
            "ref": source.ref,
        }
        try:
            path = resolve_raw_source_path(workspace, source.location)
            reject_symlink_components(path)
            if is_mount_point(path):
                raise PathPolicyError("Raw Source 不允许跨越挂载点")
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise PathPolicyError("Raw Source 必须是普通文件或目录")
            if source.adapter == "git":
                if not stat.S_ISDIR(info.st_mode):
                    raise PathPolicyError("Git Raw Source 必须是仓库目录")
                marker = path / ".git"
                try:
                    marker_info = marker.lstat()
                except FileNotFoundError as error:
                    raise PathPolicyError("Git 仓库标记无效：缺少 .git") from error
                if stat.S_ISLNK(marker_info.st_mode) or not (
                    stat.S_ISDIR(marker_info.st_mode) or stat.S_ISREG(marker_info.st_mode)
                ):
                    raise PathPolicyError("Git 仓库标记无效")
                if not os.access(path, os.R_OK | os.X_OK):
                    raise PathPolicyError("Git Raw Source 不可读取")
            elif not os.access(path, os.R_OK | (os.X_OK if stat.S_ISDIR(info.st_mode) else 0)):
                raise PathPolicyError("Filesystem Raw Source 不可读取")
            results.append({
                **base,
                "status": "available",
                "message": "路径已授权且可读取；Revision 将在实际 DeepQuery 执行时固定",
            })
        except (OSError, RuntimeError, ValueError) as error:
            message = "Raw Source 不可用，请检查路径和读取权限"
            if isinstance(error, PathPolicyError):
                if str(error) == "Raw Source 路径包含符号链接或重解析点":
                    message = "Raw Source 路径包含符号链接或重解析点"
                elif str(error).startswith("Git 仓库标记无效"):
                    message = "Git 仓库标记无效"
            results.append({
                **base,
                "status": "invalid",
                "message": message,
            })
    return results


def deepquery_status(knowledge_base: KnowledgeBase, workspace_root: Path) -> dict[str, Any]:
    discovery = discover_skills()
    skills_required = bool(
        discovery.get("require_skills", discovery.get("runtime", "trae-acp") == "trae-acp")
    )
    skill = next((item for item in discovery["skills"] if item["name"] == "wiki-deepquery"), None)
    sources = inspect_raw_sources(knowledge_base, workspace_root)
    available_sources = [source for source in sources if source["status"] == "available"]
    if not sources:
        status = "unconfigured"
        message = "尚未在 config.yaml 中明确授权 Raw Sources"
    elif len(available_sources) != len(sources):
        status = "invalid"
        message = "至少一个已授权 Raw Source 不可用；为避免静默漏查，DeepQuery 不可执行"
    elif skills_required and (skill is None or skill["status"] != "available"):
        status = "skill_missing"
        message = "Raw Sources 已配置，但 wiki-deepquery Skill 不可用"
    else:
        status = "ready"
        message = (
            "Skill 文件和授权来源路径均可用；尚未固定 Revision 或执行调查"
            if skills_required
            else "当前非 TRAE 运行时无需全局 Skill，已授权来源路径均可用；尚未固定 Revision 或执行调查"
        )
    return {
        "knowledge_base_id": knowledge_base.knowledge_base_id,
        "status": status,
        "ready": status == "ready",
        "skill": skill,
        "raw_sources": sources,
        "message": message,
        "revision_state": "not_pinned",
        "note": "预检只验证显式授权配置和路径可读性；不会读取来源内容、解析 Git Revision 或证明 Agent 已加载 Skill。",
    }
