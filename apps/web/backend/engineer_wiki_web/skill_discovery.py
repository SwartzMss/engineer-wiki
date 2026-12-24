"""Discover installed user-level TRAE Skills without claiming Agent load state.

The ACP worker runs in an isolated per-chat working directory, so project-local
skills are intentionally not considered. Only user-level TRAE skill locations
are inspected.
"""
from __future__ import annotations

import hashlib
import stat
from pathlib import Path
from typing import Any

import yaml

SKILL_NAMES = ("wiki-query", "wiki-deepquery")
MAX_SKILL_BYTES = 256 * 1024

# TRAE CN documents ~/.trae-cn/skills. ~/.trae/skills is also supported by
# TRAE distributions and the shared Agent Skills ecosystem.
GLOBAL_SKILL_ROOTS = (
    (".trae-cn/skills", "trae-cn-global"),
    (".trae/skills", "trae-global"),
)


def _read_candidate(home: Path, relative_root: str, scope: str, name: str) -> dict[str, Any] | None:
    root = home / relative_root
    skill_dir = root / name
    skill_file = skill_dir / "SKILL.md"

    # Do not follow symlinked skill roots, skill directories, or SKILL.md files.
    current = home
    for part in Path(relative_root).parts + (name, "SKILL.md"):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            return {"scope": scope, "valid": False, "reason": "无法检查 Skill 文件"}

        if stat.S_ISLNK(info.st_mode):
            return {"scope": scope, "valid": False, "reason": "Skill 路径包含符号链接"}

        if current == skill_file:
            if not stat.S_ISREG(info.st_mode):
                return {"scope": scope, "valid": False, "reason": "SKILL.md 不是普通文件"}
            if info.st_size <= 0 or info.st_size > MAX_SKILL_BYTES:
                return {"scope": scope, "valid": False, "reason": "SKILL.md 为空或超过 256 KiB"}
        elif not stat.S_ISDIR(info.st_mode):
            return None

    try:
        raw = skill_file.read_bytes()
        content = raw.decode("utf-8")
        if not content.startswith("---\n") and not content.startswith("---\r\n"):
            raise ValueError("缺少 YAML Frontmatter")
        lines = content.splitlines()
        try:
            closing = next(index for index in range(1, len(lines)) if lines[index].strip() == "---")
        except StopIteration as error:
            raise ValueError("YAML Frontmatter 未闭合") from error
        metadata = yaml.safe_load("\n".join(lines[1:closing]))
        if not isinstance(metadata, dict):
            raise ValueError("YAML Frontmatter 必须是对象")
        if metadata.get("name") != name:
            raise ValueError("Skill name 与目录名称不一致")
        description = metadata.get("description")
        if not isinstance(description, str) or not description.strip():
            raise ValueError("Skill description 缺失")
        disable_model_invocation = metadata.get("disable-model-invocation", False)
        if not isinstance(disable_model_invocation, bool):
            raise ValueError("disable-model-invocation 必须是布尔值")
        if disable_model_invocation:
            raise ValueError("Skill 禁止模型主动调用")
        body = "\n".join(lines[closing + 1:]).strip()
        if not body:
            raise ValueError("Skill 正文为空")
        return {
            "scope": scope,
            "valid": True,
            "fingerprint": hashlib.sha256(raw).hexdigest(),
            "description": description.strip(),
        }
    except (OSError, UnicodeError, yaml.YAMLError, ValueError) as error:
        return {"scope": scope, "valid": False, "reason": str(error)[:160]}


from .agent_runtime import RuntimeConfigError, get_runtime


def discover_skills(home: Path | None = None) -> dict[str, Any]:
    """Inspect the current user's global TRAE Skill directories.

    'available' means a valid SKILL.md exists. ACP does not expose a portable
    API for proving that the Agent has loaded or invoked a particular Skill.
    """
    home = (home or Path.home()).resolve()
    try:
        runtime_spec = get_runtime()
        runtime_id = runtime_spec.runtime_id
        require_skills = runtime_spec.require_skills
    except RuntimeConfigError:
        runtime_id = "trae-acp"
        require_skills = True
    results = []
    for name in SKILL_NAMES:
        candidates = [
            candidate
            for relative_root, scope in GLOBAL_SKILL_ROOTS
            if (candidate := _read_candidate(home, relative_root, scope, name)) is not None
        ]
        valid = [candidate for candidate in candidates if candidate["valid"]]
        fingerprints = {candidate["fingerprint"] for candidate in valid}
        if len(fingerprints) > 1:
            status = "conflict"
            message = "多个全局安装位置存在不同版本，请保留一个一致版本"
        elif valid:
            status = "available"
            message = "已发现有效 Skill 文件；Agent 是否已加载需在 ACP 执行时确认"
        elif candidates:
            status = "invalid"
            message = next((item["reason"] for item in candidates if not item["valid"]), "Skill 文件无效")
        else:
            status = "missing"
            message = "未发现全局安装的 Skill"

        results.append({
            "name": name,
            "status": status,
            "installed": status == "available",
            "scopes": [item["scope"] for item in valid],
            "fingerprint": next(iter(fingerprints)) if len(fingerprints) == 1 else None,
            "description": valid[0]["description"] if valid else None,
            "message": message,
        })

    return {
        "runtime": runtime_id,
        "require_skills": require_skills,
        "agent_load_state": "unknown",
        "skills": results,
        "note": (
            "仅检查当前用户级 Skill 文件及其 Frontmatter；不代表 TRAE ACP 已加载或实际调用该 Skill。"
            if require_skills
            else f"当前运行时 `{runtime_id}` 不依赖全局 TRAE Skills 目录。"
        ),
    }


_PRODUCTION_SKILL_NAMES = frozenset({"wiki-ingest", "wiki-update"})


def _skill_tree_fingerprint(skill_dir: Path) -> str:
    """Fingerprint every regular file in a Skill package without following links."""
    digest = hashlib.sha256()
    entries = sorted(
        skill_dir.rglob("*"),
        key=lambda path: path.relative_to(skill_dir).as_posix(),
    )
    if len(entries) > 2048:
        raise ValueError("Skill 文件数量超过安全上限")

    total_bytes = 0
    file_count = 0
    for path in entries:
        relative = path.relative_to(skill_dir).as_posix()
        rel_parts = path.relative_to(skill_dir).parts
        if "__pycache__" in rel_parts or path.suffix in {".pyc", ".pyo"}:
            continue
        info = path.lstat()
        attributes = getattr(info, "st_file_attributes", 0)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if stat.S_ISLNK(info.st_mode) or attributes & reparse_flag:
            raise ValueError("Skill 目录包含符号链接或重解析点")
        encoded_path = relative.encode("utf-8")
        if stat.S_ISDIR(info.st_mode):
            digest.update(b"D\0" + len(encoded_path).to_bytes(4, "big") + encoded_path)
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Skill 目录包含非普通文件")
        file_count += 1
        if file_count > 512 or info.st_size > MAX_SKILL_BYTES:
            raise ValueError("Skill 文件数量或单文件大小超过安全上限")
        with path.open("rb") as stream:
            content = stream.read(MAX_SKILL_BYTES + 1)
        after = path.lstat()
        identity_before = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        identity_after = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
        if identity_before != identity_after or len(content) != info.st_size:
            raise ValueError("Skill 文件在计算指纹期间发生变化")
        total_bytes += len(content)
        if total_bytes > 2 * 1024 * 1024:
            raise ValueError("Skill 总大小超过 2 MiB")
        digest.update(
            b"F\0"
            + len(encoded_path).to_bytes(4, "big")
            + encoded_path
            + len(content).to_bytes(8, "big")
            + content
        )
    return digest.hexdigest()


def discover_skill(name: str, home: Path | None = None) -> dict[str, Any]:
    """Discover one named global Skill and fingerprint its complete installed tree."""
    if name not in {"wiki-query", "wiki-deepquery", *_PRODUCTION_SKILL_NAMES}:
        raise ValueError("不支持发现该 Skill")
    home = (home or Path.home()).resolve()
    candidates = []
    for relative_root, scope in GLOBAL_SKILL_ROOTS:
        candidate = _read_candidate(home, relative_root, scope, name)
        if candidate is None:
            continue
        if candidate["valid"]:
            try:
                candidate["fingerprint"] = _skill_tree_fingerprint(
                    home / relative_root / name
                )
            except (OSError, ValueError) as error:
                candidate = {
                    "scope": scope,
                    "valid": False,
                    "reason": str(error)[:160],
                }
        candidates.append(candidate)

    valid = [candidate for candidate in candidates if candidate["valid"]]
    fingerprints = {candidate["fingerprint"] for candidate in valid}
    if len(fingerprints) > 1:
        status = "conflict"
        message = "多个全局安装位置存在不同版本，请保留一个一致版本"
    elif valid:
        status = "available"
        message = "已发现有效 Skill 文件；Agent 是否已加载需在 ACP 执行时确认"
    elif candidates:
        status = "invalid"
        message = next(
            (item["reason"] for item in candidates if not item["valid"]),
            "Skill 文件无效",
        )
    else:
        status = "missing"
        message = "未发现全局安装的 Skill"

    return {
        "name": name,
        "status": status,
        "installed": status == "available",
        "scopes": [item["scope"] for item in valid],
        "fingerprint": next(iter(fingerprints)) if len(fingerprints) == 1 else None,
        "description": valid[0]["description"] if valid else None,
        "message": message,
    }
