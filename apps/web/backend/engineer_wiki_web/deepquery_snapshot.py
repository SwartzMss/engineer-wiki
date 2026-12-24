"""Build revision-pinned Raw Source catalogs and materialize only requested files."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any, Callable
from urllib.parse import quote

from .models import KnowledgeBase

try:
    from engineer_wiki_document import (
        DocumentParserError,
        PARSER_VERSION,
        SUPPORTED_EXTENSIONS,
        parse_document_bytes,
        search_document,
    )
except ImportError as error:
    _DOCUMENT_PARSER_IMPORT_ERROR = error
    PARSER_VERSION = "unavailable"
    # Keep DOCX classified as a document so it is never mistaken for UTF-8 source text.
    SUPPORTED_EXTENSIONS = frozenset({".docx"})

    class DocumentParserError(RuntimeError):
        """DOCX support is unavailable in this Python environment."""

    def _document_parser_missing() -> DocumentParserError:
        return DocumentParserError(
            "DOCX 解析能力未安装；请从 Monorepo 根目录运行 python apps/web/scripts/install.py"
        )

    def parse_document_bytes(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise _document_parser_missing() from _DOCUMENT_PARSER_IMPORT_ERROR

    def search_document(
        parsed: dict[str, Any], query: str, **kwargs: Any
    ) -> list[dict[str, Any]]:
        raise _document_parser_missing() from _DOCUMENT_PARSER_IMPORT_ERROR

from .paths import PathPolicyError, is_mount_point, reject_symlink_components, resolve_raw_source_path

# Catalog metadata is cheap compared with copying a repository. This guard protects
# pathological directory trees without imposing a repository byte-size limit.
MAX_CATALOG_FILES = 1_000_000
UNSUPPORTED_DOCUMENT_EXTENSIONS = frozenset({".doc", ".pdf"})
MAX_SUBMODULE_DEPTH = 8
MAX_SUBMODULES_PER_SOURCE = 128
MAX_MATERIALIZED_FILE_BYTES = 64 * 1024 * 1024
MAX_MATERIALIZED_FILES_PER_RUN = 400
MAX_MATERIALIZED_BYTES_PER_RUN = 256 * 1024 * 1024
MAX_FILE_REQUESTS_PER_TURN = 50
MAX_MATERIALIZATION_ROUNDS = 8
MAX_SEARCH_ROUNDS = 8
MAX_AGENT_TURNS = 23
MAX_SEARCH_REQUESTS_PER_TURN = 10
MAX_SEARCH_RESULTS = 100
MAX_SEARCH_FILES_PER_REQUEST = 5_000
MAX_SEARCH_BYTES_PER_REQUEST = 512 * 1024 * 1024
MAX_SEARCH_OUTPUT_BYTES = 4 * 1024 * 1024
GIT_SEARCH_TIMEOUT_SECONDS = 90
INDEX_PAGE_SIZE = 500
GIT_TIMEOUT_SECONDS = 120
GIT_READ_TIMEOUT_SECONDS = 120
_INVALID_COMPONENT_CHARS = frozenset('<>:"\\\\|?*')


class RawSnapshotError(RuntimeError):
    """A Raw Source could not be indexed or materialized safely."""


@dataclass(frozen=True)
class RawFile:
    path: str
    size: int
    blob_sha: str | None = None
    sha256: str | None = None
    stat_signature: tuple[int, int, int, int] | None = None
    repository_prefix: str = ""


@dataclass(frozen=True)
class RawGitRepository:
    path: Path
    prefix: str
    revision: str
    object_format: str


@dataclass
class RawSourceCatalog:
    source_id: str
    adapter: str
    source_path: Path
    revision: str
    file_count: int
    total_bytes: int
    files: dict[str, RawFile]
    source_is_file: bool = False
    object_format: str | None = None
    git_repositories: dict[str, RawGitRepository] = field(default_factory=dict)
    requested_ref: str | None = None
    ref_resolution: str | None = None


@dataclass
class RawCatalog:
    root: Path
    catalog_root: Path
    manifest: dict[str, Any]
    sources: dict[str, RawSourceCatalog]


def _checkpoint(checkpoint: Callable[[], None] | None) -> None:
    if checkpoint is not None:
        checkpoint()


def _safe_parts(name: str) -> tuple[str, ...]:
    if not name or len(name) > 1024 or "\x00" in name or "\\" in name or name.startswith("/"):
        raise RawSnapshotError("Raw Source 包含不安全的绝对路径或分隔符")
    parts = tuple(name.split("/"))
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise RawSnapshotError("Raw Source 包含路径穿越")
    for part in parts:
        if (part.endswith((" ", ".")) or any(ch in _INVALID_COMPONENT_CHARS for ch in part)
                or any(ord(ch) < 32 or ord(ch) == 127 or 0xD800 <= ord(ch) <= 0xDFFF for ch in part)
                or PureWindowsPath(part).is_reserved()):
            raise RawSnapshotError("Raw Source 包含不可移植的路径名称")
    return parts


def _prepare_target(path: Path) -> Path:
    if path.exists() or path.is_symlink():
        raise RawSnapshotError("Raw Catalog 目标必须是全新的目录")
    path.mkdir(parents=True, mode=0o700)
    if path.is_symlink() or not path.is_dir():
        raise RawSnapshotError("Raw Catalog 目标目录不安全")
    return path.resolve(strict=True)


def _git_env() -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items()
        if key in {"PATH", "SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE", "TMP", "TEMP"}
    }
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        # Prevent partial-clone promisor objects from triggering an implicit network fetch.
        "GIT_NO_LAZY_FETCH": "1",
    })
    return env


def _git_commit_for_ref(source_path: Path, ref: str) -> str | None:
    try:
        result = subprocess.run(
            [
                "git", "-C", str(source_path), "rev-parse",
                "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}",
            ],
            check=False, capture_output=True, text=True, timeout=GIT_TIMEOUT_SECONDS,
            env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RawSnapshotError("解析 Git Raw Source ref 时 Git 命令执行失败") from error
    if result.returncode != 0:
        return None
    commit = result.stdout.strip().lower()
    if len(commit) not in {40, 64} or any(ch not in "0123456789abcdef" for ch in commit):
        raise RawSnapshotError("Git 返回了无效的完整 Commit SHA")
    return commit


def _git_object_type(source_path: Path, object_id: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(source_path), "cat-file", "-t", object_id],
            check=False, capture_output=True, text=True, timeout=GIT_TIMEOUT_SECONDS,
            env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RawSnapshotError("检查 Git Raw Source Commit 对象时 Git 命令执行失败") from error
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _resolve_git_ref(source_path: Path, requested_ref: str | None) -> tuple[str, str]:
    """Resolve only an immutable SHA or an exact local branch/tag; never fetch."""
    if requested_ref is None or requested_ref == "HEAD":
        commit = _git_commit_for_ref(source_path, "HEAD")
        if commit is None:
            raise RawSnapshotError("Git Raw Source 的本地 HEAD 不存在或尚未包含 Commit")
        return commit, "local_head"

    if len(requested_ref) in {40, 64} and all(
        character in "0123456789abcdefABCDEF" for character in requested_ref
    ):
        object_id = requested_ref.lower()
        object_type = _git_object_type(source_path, object_id)
        if object_type is None:
            raise RawSnapshotError(
                f"指定的 Commit SHA 不在本地 Git 对象库中：{requested_ref}；平台不会执行 fetch"
            )
        if object_type != "commit":
            raise RawSnapshotError(
                f"指定的完整 SHA 不是 Commit 对象：{requested_ref}（对象类型：{object_type}）"
            )
        return object_id, "sha"

    if requested_ref.startswith("refs/heads/"):
        candidates = [("local_branch", requested_ref)]
    elif requested_ref.startswith("refs/tags/"):
        candidates = [("local_tag", requested_ref)]
    elif requested_ref.startswith("refs/"):
        raise RawSnapshotError(
            "Git Raw Source ref 仅支持 refs/heads/*、refs/tags/*、本地分支名、标签名或完整 Commit SHA"
        )
    else:
        # Prefer branches over tags on a short-name collision; never use ambiguous DWIM lookup.
        candidates = [
            ("local_branch", f"refs/heads/{requested_ref}"),
            ("local_tag", f"refs/tags/{requested_ref}"),
        ]

    for resolution, full_ref in candidates:
        commit = _git_commit_for_ref(source_path, full_ref)
        if commit is not None:
            return commit, resolution

    raise RawSnapshotError(
        f"Git Raw Source ref 未在本地找到可解析为 Commit 的分支或标签：{requested_ref}；"
        "平台不会执行 fetch，也不会读取远端最新状态"
    )


def _git_revision(source_path: Path, ref: str | None) -> str:
    return _resolve_git_ref(source_path, ref)[0]


def _safe_signature(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _is_link_or_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _hash_filesystem_file(path: Path, checkpoint: Callable[[], None] | None) -> tuple[str, int, tuple[int, int, int, int]]:
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise RawSnapshotError("Filesystem Raw Source 必须是普通文件")
        signature = _safe_signature(before)
        digest = hashlib.sha256()
        total = 0
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if _safe_signature(opened) != signature:
                raise RawSnapshotError("Filesystem Raw Source 在打开前发生变化")
            while True:
                _checkpoint(checkpoint)
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                digest.update(chunk)
            after = os.fstat(stream.fileno())
        if _safe_signature(after) != signature or total != before.st_size:
            raise RawSnapshotError("Filesystem Raw Source 在索引期间发生变化")
    except OSError as error:
        raise RawSnapshotError("无法完整读取 Filesystem Raw Source 文件") from error
    return digest.hexdigest(), total, signature



def _register_git_path(
    path: str,
    kind: str,
    seen: dict[str, tuple[str, str]],
) -> None:
    parts = _safe_parts(path)
    for index in range(len(parts)):
        current = "/".join(parts[:index + 1])
        current_kind = kind if index == len(parts) - 1 else "directory"
        key = current.casefold()
        previous = seen.get(key)
        if previous is None:
            seen[key] = (current, current_kind)
            continue
        previous_path, previous_kind = previous
        if previous_path != current:
            raise RawSnapshotError("Git Raw Source 存在大小写冲突的路径")
        if previous_kind == "file" or current_kind == "file":
            if previous_kind != current_kind:
                raise RawSnapshotError("Git Raw Source 存在文件与目录路径冲突")
            if previous_kind == "file":
                raise RawSnapshotError("Git Raw Source 存在重复文件路径")


def _git_submodule_paths(repo_path: Path, commit: str) -> dict[str, str]:
    """Read submodule paths from the .gitmodules blob pinned by this commit."""
    blob_ref = f"{commit}:.gitmodules"
    try:
        exists = subprocess.run(
            ["git", "-C", str(repo_path), "cat-file", "-e", blob_ref],
            check=False, capture_output=True, timeout=GIT_READ_TIMEOUT_SECONDS,
            env=_git_env(),
        )
        if exists.returncode != 0:
            return {}
        result = subprocess.run(
            [
                "git", "-C", str(repo_path), "config", "--null",
                "--blob", blob_ref, "--get-regexp", r"^submodule\..*\.path$",
            ],
            check=False, capture_output=True, timeout=GIT_READ_TIMEOUT_SECONDS,
            env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RawSnapshotError("无法读取固定 Commit 中的 .gitmodules") from error
    if result.returncode == 1:
        return {}
    if result.returncode != 0:
        raise RawSnapshotError("固定 Commit 中的 .gitmodules 格式无效")
    paths: dict[str, str] = {}
    for record in result.stdout.split(b"\0"):
        if not record:
            continue
        key, separator, raw_path = record.partition(b"\n")
        if not separator:
            raise RawSnapshotError(".gitmodules 子模块配置无法解析")
        try:
            name = key.decode("utf-8")
            relative = raw_path.decode("utf-8")
        except UnicodeDecodeError as error:
            raise RawSnapshotError(".gitmodules 包含无法解析的 UTF-8 路径") from error
        _safe_parts(relative)
        if relative in paths:
            raise RawSnapshotError(f".gitmodules 存在重复的子模块路径：{relative}")
        paths[relative] = name
    return paths


def _resolve_git_submodule(
    parent_path: Path,
    relative_path: str,
    expected_commit: str,
) -> tuple[Path, str]:
    """Resolve an already initialized local submodule; never clone or fetch it."""
    parts = _safe_parts(relative_path)
    child_path = parent_path.joinpath(*parts)
    try:
        reject_symlink_components(child_path)
        info = child_path.lstat()
    except (OSError, PathPolicyError) as error:
        raise RawSnapshotError(f"Git 子模块未初始化或目录不存在：{relative_path}") from error
    if _is_link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
        raise RawSnapshotError(f"Git 子模块不是安全的本地目录：{relative_path}")
    if is_mount_point(child_path):
        raise RawSnapshotError(f"Git 子模块不允许跨越挂载点：{relative_path}")
    try:
        child_root = child_path.resolve(strict=True)
        parent_root = parent_path.resolve(strict=True)
        child_root.relative_to(parent_root)
        root_result = subprocess.run(
            ["git", "-C", str(child_root), "rev-parse", "--show-toplevel"],
            check=True, capture_output=True, text=True, timeout=GIT_TIMEOUT_SECONDS,
            env=_git_env(),
        )
        actual_root = Path(root_result.stdout.strip()).resolve(strict=True)
    except ValueError as error:
        raise RawSnapshotError(f"Git 子模块路径超出父仓库：{relative_path}") from error
    except (OSError, subprocess.SubprocessError) as error:
        raise RawSnapshotError(f"Git 子模块未初始化或不是独立仓库：{relative_path}") from error
    if actual_root != child_root:
        raise RawSnapshotError(f"Git 子模块未初始化或仓库根目录不匹配：{relative_path}")
    try:
        actual_commit = _git_revision(child_root, expected_commit)
    except RawSnapshotError as error:
        raise RawSnapshotError(
            f"Git 子模块目标 Commit 不在本地对象库中：{relative_path} ({expected_commit})"
        ) from error
    if actual_commit != expected_commit.lower():
        raise RawSnapshotError(f"Git 子模块 Commit 与父仓库 Gitlink 不一致：{relative_path}")
    return child_root, actual_commit


def _index_git_repository(
    repo_path: Path,
    prefix: str,
    commit: str,
    depth: int,
    files: dict[str, RawFile],
    repositories: dict[str, RawGitRepository],
    seen_paths: dict[str, tuple[str, str]],
    totals: dict[str, int],
    checkpoint: Callable[[], None] | None,
) -> None:
    if depth > MAX_SUBMODULE_DEPTH:
        raise RawSnapshotError(
            f"Git 子模块嵌套深度超过安全上限 {MAX_SUBMODULE_DEPTH}：{prefix or '.'}"
        )
    if prefix in repositories:
        raise RawSnapshotError(f"Git 子模块路径重复或形成递归引用：{prefix or '.'}")
    if len(repositories) >= MAX_SUBMODULES_PER_SOURCE + 1:
        raise RawSnapshotError(
            f"Git 子模块数量超过每个 Raw Source 的安全上限 {MAX_SUBMODULES_PER_SOURCE}"
        )

    revision = _git_revision(repo_path, commit)
    if revision != commit.lower():
        raise RawSnapshotError(f"Git 仓库 Revision 与固定 Gitlink 不一致：{prefix or '.'}")
    repository = RawGitRepository(
        path=repo_path.resolve(strict=True),
        prefix=prefix,
        revision=revision,
        object_format="sha256" if len(revision) == 64 else "sha1",
    )
    repositories[prefix] = repository

    try:
        result = subprocess.run(
            ["git", "-C", str(repo_path), "ls-tree", "-r", "-l", "-z", revision],
            check=True, capture_output=True, timeout=GIT_TIMEOUT_SECONDS, env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RawSnapshotError(
            f"无法枚举固定 Git Commit 的文件目录：{prefix or '.'}"
        ) from error

    gitlinks: list[tuple[str, str]] = []
    for record in result.stdout.split(b"\0"):
        _checkpoint(checkpoint)
        if not record:
            continue
        try:
            header, path_bytes = record.split(b"\t", 1)
            mode, kind, object_id, size_text = header.decode("ascii").split(" ", 3)
            relative = path_bytes.decode("utf-8")
        except (ValueError, UnicodeDecodeError) as error:
            raise RawSnapshotError("Git Tree 包含无法解析的文件条目") from error
        full_path = f"{prefix}/{relative}" if prefix else relative
        _safe_parts(full_path)

        if kind == "blob" and mode in {"100644", "100755"}:
            try:
                size = int(size_text)
            except ValueError as error:
                raise RawSnapshotError("Git Tree 文件大小字段无效") from error
            if size < 0 or len(object_id) not in {40, 64}:
                raise RawSnapshotError("Git Tree 文件大小或 Blob SHA 无效")
            _register_git_path(full_path, "file", seen_paths)
            if len(files) >= MAX_CATALOG_FILES:
                raise RawSnapshotError(
                    f"Git Raw Source 文件数量超过索引安全上限 {MAX_CATALOG_FILES}"
                )
            files[full_path] = RawFile(
                path=full_path,
                size=size,
                blob_sha=object_id,
                repository_prefix=prefix,
            )
            totals["total_bytes"] += size
        elif kind == "commit" and mode == "160000":
            if len(object_id) not in {40, 64}:
                raise RawSnapshotError("Git Submodule Gitlink SHA 无效")
            _register_git_path(full_path, "directory", seen_paths)
            gitlinks.append((relative, object_id))
        else:
            raise RawSnapshotError(
                f"Git Raw Source 包含符号链接或非普通文件：{full_path}"
            )

    if not gitlinks:
        return

    configured_paths = _git_submodule_paths(repo_path, revision)
    for relative, gitlink_commit in gitlinks:
        _checkpoint(checkpoint)
        if relative not in configured_paths:
            missing_path = f"{prefix}/{relative}" if prefix else relative
            raise RawSnapshotError(
                f"Git Submodule 缺少与 Gitlink 对应的 .gitmodules path：{missing_path}"
            )
        totals["submodules"] += 1
        if totals["submodules"] > MAX_SUBMODULES_PER_SOURCE:
            raise RawSnapshotError(
                f"Git 子模块数量超过每个 Raw Source 的安全上限 {MAX_SUBMODULES_PER_SOURCE}"
            )
        child_prefix = f"{prefix}/{relative}" if prefix else relative
        child_path, child_commit = _resolve_git_submodule(
            repo_path, relative, gitlink_commit,
        )
        _index_git_repository(
            child_path, child_prefix, child_commit, depth + 1,
            files, repositories, seen_paths, totals, checkpoint,
        )


def _build_git_catalog(source_path: Path, source_id: str, ref: str | None,
                       checkpoint: Callable[[], None] | None) -> RawSourceCatalog:
    commit, ref_resolution = _resolve_git_ref(source_path, ref)
    files: dict[str, RawFile] = {}
    repositories: dict[str, RawGitRepository] = {}
    seen_paths: dict[str, tuple[str, str]] = {}
    totals = {"total_bytes": 0, "submodules": 0}
    _index_git_repository(
        source_path, "", commit, 0, files, repositories, seen_paths, totals, checkpoint,
    )
    return RawSourceCatalog(
        source_id=source_id, adapter="git", source_path=source_path,
        revision=commit, file_count=len(files), total_bytes=totals["total_bytes"],
        files=files, object_format="sha256" if len(commit) == 64 else "sha1",
        git_repositories=repositories, requested_ref=ref, ref_resolution=ref_resolution,
    )


def _filesystem_revision(files: dict[str, RawFile]) -> str:
    """Calculate the canonical Filesystem Revision defined by filesystem-source.md."""
    records: list[tuple[bytes, bytes]] = []
    for relative, entry in files.items():
        _safe_parts(relative)
        try:
            encoded_path = quote(relative, safe="/-._~", encoding="utf-8", errors="strict")
            path_bytes = encoded_path.encode("ascii")
        except UnicodeError as error:
            raise RawSnapshotError("Filesystem Raw Source 路径无法按 UTF-8 编码") from error

        digest = entry.sha256
        if (digest is None or len(digest) != 64
                or any(character not in "0123456789abcdef" for character in digest)):
            raise RawSnapshotError("Filesystem Raw Source 缺少有效的文件 SHA-256")
        records.append((path_bytes, digest.encode("ascii")))

    inventory = hashlib.sha256()
    for encoded_path, digest in sorted(records, key=lambda record: record[0]):
        inventory.update(encoded_path)
        inventory.update(b"\t")
        inventory.update(digest)
        inventory.update(b"\n")
    return "sha256:" + inventory.hexdigest()


def _build_filesystem_catalog(source_path: Path, source_id: str,
                              checkpoint: Callable[[], None] | None) -> RawSourceCatalog:
    files: dict[str, RawFile] = {}
    seen: set[str] = set()
    total = 0
    source_is_file = stat.S_ISREG(source_path.lstat().st_mode)
    if source_is_file:
        candidates = [(source_path, source_path.name)]
    else:
        candidates = []
        stack = [(source_path, ())]
        while stack:
            _checkpoint(checkpoint)
            directory, prefix = stack.pop()
            try:
                entries = sorted(os.scandir(directory), key=lambda item: item.name, reverse=True)
            except OSError as error:
                raise RawSnapshotError("无法完整枚举 Filesystem Raw Source") from error
            for entry in entries:
                parts = prefix + (entry.name,)
                relative = "/".join(parts)
                _safe_parts(relative)
                key = relative.casefold()
                if key in seen:
                    raise RawSnapshotError("Filesystem Raw Source 存在重复或大小写冲突的路径")
                seen.add(key)
                path = Path(entry.path)
                try:
                    info = path.lstat()
                except OSError as error:
                    raise RawSnapshotError("Filesystem Raw Source 在索引期间发生变化") from error
                if _is_link_or_reparse(info) or is_mount_point(path):
                    raise RawSnapshotError("Filesystem Raw Source 包含符号链接或挂载点")
                if stat.S_ISDIR(info.st_mode):
                    stack.append((path, parts))
                elif stat.S_ISREG(info.st_mode):
                    candidates.append((path, relative))
                else:
                    raise RawSnapshotError("Filesystem Raw Source 包含特殊文件")

    for path, relative in candidates:
        _checkpoint(checkpoint)
        parts = _safe_parts(relative)
        reject_symlink_components(path)
        current = source_path
        if is_mount_point(current):
            raise RawSnapshotError("Filesystem Raw Source 不允许跨越挂载点")
        if not source_is_file:
            for part in parts:
                current = current / part
                if is_mount_point(current):
                    raise RawSnapshotError("Filesystem Raw Source 不允许跨越挂载点")
        key = relative.casefold()
        if key in seen and source_is_file:
            raise RawSnapshotError("Filesystem Raw Source 文件路径冲突")
        seen.add(key)
        if len(files) >= MAX_CATALOG_FILES:
            raise RawSnapshotError(f"Filesystem Raw Source 文件数量超过索引安全上限 {MAX_CATALOG_FILES}")
        digest, size, signature = _hash_filesystem_file(path, checkpoint)
        files[relative] = RawFile(
            path=relative, size=size, sha256=digest, stat_signature=signature,
        )
        total += size

    revision = _filesystem_revision(files)
    return RawSourceCatalog(
        source_id=source_id, adapter="filesystem", source_path=source_path,
        revision=revision, file_count=len(files),
        total_bytes=total, files=files, source_is_file=source_is_file,
    )


def _directory_index_path(source_id: str, directory: str, page: int = 1) -> str:
    if not directory:
        return f"catalog/{source_id}/root-{page:04d}.json"
    digest = hashlib.sha256(directory.encode("utf-8")).hexdigest()
    return f"catalog/{source_id}/dirs/{digest}/{page:04d}.json"



def _write_directory_indexes(catalog_root: Path, source: RawSourceCatalog) -> None:
    directories: dict[str, dict[str, dict[str, Any]]] = {"": {}}

    # Keep initialized submodule roots visible even when a submodule has no files.
    for repository in sorted(source.git_repositories.values(), key=lambda item: item.prefix):
        if not repository.prefix:
            continue
        parent_parts: list[str] = []
        for name in _safe_parts(repository.prefix):
            parent = "/".join(parent_parts)
            child_parts = parent_parts + [name]
            child_path = "/".join(child_parts)
            existing = directories.setdefault(parent, {}).get(name)
            if existing and existing.get("kind") != "directory":
                raise RawSnapshotError("Raw Source 存在文件与目录路径冲突")
            directories[parent][name] = {
                "name": name, "kind": "directory",
                "index": _directory_index_path(source.source_id, child_path),
            }
            directories.setdefault(child_path, {})
            parent_parts = child_parts

    for relative, file_entry in sorted(source.files.items()):
        parts = _safe_parts(relative)
        parent_parts: list[str] = []
        for name in parts[:-1]:
            parent = "/".join(parent_parts)
            child_parts = parent_parts + [name]
            child_path = "/".join(child_parts)
            child_index = _directory_index_path(source.source_id, child_path)
            existing = directories.setdefault(parent, {}).get(name)
            if existing and existing.get("kind") != "directory":
                raise RawSnapshotError("Raw Source 存在文件与目录路径冲突")
            directories[parent][name] = {
                "name": name, "kind": "directory", "index": child_index,
            }
            directories.setdefault(child_path, {})
            parent_parts = child_parts
        parent = "/".join(parent_parts)
        name = parts[-1]
        if name in directories.setdefault(parent, {}):
            raise RawSnapshotError("Raw Source 存在文件与目录路径冲突")
        entry: dict[str, Any] = {
            "name": name, "kind": "file", "path": relative, "size": file_entry.size,
        }
        if file_entry.blob_sha:
            entry["blob_sha"] = file_entry.blob_sha
        if file_entry.sha256:
            entry["sha256"] = file_entry.sha256
        if source.adapter == "git":
            repository = source.git_repositories.get(file_entry.repository_prefix)
            if repository is None:
                raise RawSnapshotError(f"Git 文件缺少所属仓库元数据：{relative}")
            entry["repository_path"] = repository.prefix
            entry["repository_revision"] = repository.revision
        directories[parent][name] = entry

    for directory, children in directories.items():
        entries = [children[name] for name in sorted(children)]
        pages = [entries[i:i + INDEX_PAGE_SIZE] for i in range(0, len(entries), INDEX_PAGE_SIZE)] or [[]]
        for page_number, page_entries in enumerate(pages, start=1):
            relative_index = _directory_index_path(source.source_id, directory, page_number)
            target = catalog_root / relative_index
            target.parent.mkdir(parents=True, exist_ok=True)
            next_path = (
                _directory_index_path(source.source_id, directory, page_number + 1)
                if page_number < len(pages) else None
            )
            payload = {
                "source_id": source.source_id,
                "directory": directory,
                "page": page_number,
                "entries": page_entries,
                "next": next_path,
            }
            target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            target.chmod(0o444)


def build_raw_catalog(
    knowledge_base: KnowledgeBase,
    workspace_root: Path,
    destination_root: Path,
    *,
    checkpoint: Callable[[], None] | None = None,
    revision_overrides: dict[str, str] | None = None,
) -> RawCatalog:
    """Pin source revisions and build path indexes without copying repository contents.

    Git sources may be opened at an exact historical Commit SHA. Filesystem sources
    can only be reopened when their current inventory still matches the requested
    immutable Revision; this adapter does not retain historical file bytes.
    """
    revision_overrides = revision_overrides or {}
    configured_source_ids = {item.id for item in knowledge_base.raw_sources}
    if set(revision_overrides) - configured_source_ids:
        raise RawSnapshotError("历史 Revision 请求包含未配置的 Raw Source")
    workspace = workspace_root.resolve(strict=True)
    target = _prepare_target(destination_root)
    catalog_root = target / "catalog"
    catalog_root.mkdir(mode=0o700)
    sources: dict[str, RawSourceCatalog] = {}
    manifest_sources: list[dict[str, Any]] = []
    try:
        for source in knowledge_base.raw_sources:
            _checkpoint(checkpoint)
            source_path = resolve_raw_source_path(workspace, source.location)
            reject_symlink_components(source_path)
            if is_mount_point(source_path):
                raise RawSnapshotError("Raw Source 不允许跨越挂载点")
            info = source_path.lstat()
            if stat.S_ISLNK(info.st_mode) or not (
                stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)
            ):
                raise RawSnapshotError("Raw Source 必须是普通文件或目录")
            requested_revision = revision_overrides.get(source.id)
            if source.adapter == "git":
                if not stat.S_ISDIR(info.st_mode):
                    raise RawSnapshotError("Git Raw Source 必须是仓库目录")
                captured = _build_git_catalog(
                    source_path, source.id,
                    requested_revision if requested_revision is not None else source.ref,
                    checkpoint,
                )
            else:
                captured = _build_filesystem_catalog(source_path, source.id, checkpoint)
                if requested_revision is not None and captured.revision != requested_revision:
                    raise RawSnapshotError(
                        f"Filesystem Raw Source 历史 Revision 不可恢复：{source.id}；"
                        "当前文件清单与请求的精确 Revision 不一致"
                    )
            _write_directory_indexes(target, captured)
            sources[source.id] = captured
            source_manifest = {
                "id": captured.source_id,
                "adapter": captured.adapter,
                "revision": captured.revision,
                "file_count": captured.file_count,
                "total_bytes": captured.total_bytes,
                "catalog_path": _directory_index_path(captured.source_id, ""),
                "repositories": [
                    {
                        "path": repository.prefix,
                        "revision": repository.revision,
                        "object_format": repository.object_format,
                    }
                    for repository in sorted(
                        captured.git_repositories.values(),
                        key=lambda item: (item.prefix.count("/"), item.prefix),
                    )
                ],
                "files": [],
            }
            if captured.adapter == "git":
                source_manifest.update({
                    "requested_ref": captured.requested_ref,
                    "resolved_commit": captured.revision,
                    "ref_resolution": captured.ref_resolution,
                })
            manifest_sources.append(source_manifest)

        payload = {
            "schema_version": 2,
            "knowledge_base_id": knowledge_base.knowledge_base_id,
            "sources": manifest_sources,
        }
        canonical = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        manifest = {**payload, "snapshot_id": hashlib.sha256(canonical).hexdigest()}
        for directory, _, _ in os.walk(target, topdown=False):
            Path(directory).chmod(0o555)
        return RawCatalog(
            root=target, catalog_root=catalog_root, manifest=manifest, sources=sources,
        )
    except Exception:
        try:
            cleanup_raw_snapshot(target)
        except Exception:
            pass
        raise



def _validate_git_repository(
    source: RawSourceCatalog,
    repository: RawGitRepository,
) -> None:
    expected_path = (
        source.source_path
        if not repository.prefix
        else source.source_path.joinpath(*_safe_parts(repository.prefix))
    )
    try:
        reject_symlink_components(expected_path)
        if is_mount_point(expected_path):
            raise RawSnapshotError("Git Raw Source 仓库路径不允许跨越挂载点")
        info = expected_path.lstat()
        if _is_link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
            raise RawSnapshotError("Git Raw Source 仓库目录已变化或不安全")
        resolved = expected_path.resolve(strict=True)
        if resolved != repository.path.resolve(strict=True):
            raise RawSnapshotError("Git Raw Source 仓库路径在调查期间发生变化")
        if repository.prefix:
            root_result = subprocess.run(
                ["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
                check=True, capture_output=True, text=True, timeout=GIT_TIMEOUT_SECONDS,
                env=_git_env(),
            )
            if Path(root_result.stdout.strip()).resolve(strict=True) != resolved:
                raise RawSnapshotError("Git 子模块仓库根目录在调查期间发生变化")
        if _git_revision(resolved, repository.revision) != repository.revision:
            raise RawSnapshotError("Git Raw Source Revision 在按需读取前发生变化")
    except RawSnapshotError:
        raise
    except (OSError, PathPolicyError, subprocess.SubprocessError) as error:
        raise RawSnapshotError(
            f"Git Raw Source 仓库不可用或路径不安全：{repository.prefix or '.'}"
        ) from error




def _is_document_path(relative_path: str) -> bool:
    return Path(relative_path).suffix.lower() in SUPPORTED_EXTENSIONS


def _document_view_path(source_id: str, relative_path: str) -> str:
    digest = hashlib.sha256(relative_path.encode("utf-8")).hexdigest()
    return f"documents/{source_id}/{digest}.json"


def _read_catalogued_source_bytes(
    source: RawSourceCatalog,
    relative_path: str,
    entry: RawFile,
    checkpoint: Callable[[], None] | None,
) -> tuple[bytes, str]:
    """Read and verify original bytes for document parsing without exposing them to ACP."""
    if entry.size > MAX_MATERIALIZED_FILE_BYTES:
        raise RawSnapshotError(
            f"文档超过单文件解析上限 {MAX_MATERIALIZED_FILE_BYTES // (1024 * 1024)} MiB："
            f"{relative_path}"
        )
    parts = _safe_parts(relative_path)
    if source.adapter == "git":
        repository = source.git_repositories.get(entry.repository_prefix)
        if repository is None:
            raise RawSnapshotError(f"Git 文件缺少所属仓库：{relative_path}")
        _validate_git_repository(source, repository)
        try:
            result = subprocess.run(
                ["git", "-C", str(repository.path), "cat-file", "blob", entry.blob_sha or ""],
                check=True, capture_output=True, timeout=GIT_READ_TIMEOUT_SECONDS,
                env=_git_env(),
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise RawSnapshotError(f"无法读取固定 Git 文档 Blob：{relative_path}") from error
        data = result.stdout
        if len(data) != entry.size:
            raise RawSnapshotError(f"Git 文档 Blob 大小与固定 Tree 不一致：{relative_path}")
        object_hasher = (
            hashlib.sha256() if repository.object_format == "sha256" else hashlib.sha1()
        )
        object_hasher.update(f"blob {len(data)}\0".encode("ascii"))
        object_hasher.update(data)
        if object_hasher.hexdigest() != entry.blob_sha:
            raise RawSnapshotError(f"Git 文档 Blob 摘要校验失败：{relative_path}")
        _checkpoint(checkpoint)
        return data, hashlib.sha256(data).hexdigest()

    source_file_path = (
        source.source_path
        if source.source_is_file
        else source.source_path.joinpath(*parts)
    )
    try:
        reject_symlink_components(source_file_path)
        current = source.source_path
        if is_mount_point(current):
            raise RawSnapshotError("Filesystem Raw Source 在文档读取期间变成挂载点")
        if not source.source_is_file:
            for part in parts:
                current = current / part
                if is_mount_point(current):
                    raise RawSnapshotError("Filesystem Raw Source 文档读取期间跨越挂载点")
        before = source_file_path.lstat()
        signature = _safe_signature(before)
        if (_is_link_or_reparse(before) or not stat.S_ISREG(before.st_mode)
                or signature != entry.stat_signature):
            raise RawSnapshotError(f"Filesystem 文档在读取前发生变化：{relative_path}")
        chunks: list[bytes] = []
        digest = hashlib.sha256()
        total = 0
        with source_file_path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if _safe_signature(opened) != signature:
                raise RawSnapshotError(f"Filesystem 文档在打开前发生变化：{relative_path}")
            while True:
                _checkpoint(checkpoint)
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > entry.size or total > MAX_MATERIALIZED_FILE_BYTES:
                    raise RawSnapshotError(f"Filesystem 文档读取长度超过固定索引：{relative_path}")
                digest.update(chunk)
                chunks.append(chunk)
            after = os.fstat(stream.fileno())
        if _safe_signature(after) != signature or total != entry.size:
            raise RawSnapshotError(f"Filesystem 文档在读取期间发生变化：{relative_path}")
    except RawSnapshotError:
        raise
    except (OSError, PathPolicyError) as error:
        raise RawSnapshotError(f"无法读取 Filesystem 文档：{relative_path}") from error
    raw_sha256 = digest.hexdigest()
    if raw_sha256 != entry.sha256:
        raise RawSnapshotError(f"Filesystem 文档 SHA-256 与固定索引不一致：{relative_path}")
    return b"".join(chunks), raw_sha256


def materialize_raw_file(
    catalog: RawCatalog,
    source_id: str,
    relative_path: str,
    raw_view: Path,
    *,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Read one catalogued file from its pinned source and copy it into the ACP view."""
    source = catalog.sources.get(source_id)
    if source is None:
        raise RawSnapshotError(f"请求了本轮未授权的 Raw Source：{source_id}")
    parts = _safe_parts(relative_path)
    entry = source.files.get(relative_path)
    if entry is None:
        raise RawSnapshotError(f"文件不在固定 Raw Catalog 中：{source_id}/{relative_path}")
    if Path(relative_path).suffix.lower() in UNSUPPORTED_DOCUMENT_EXTENSIONS:
        raise RawSnapshotError(f"暂不支持读取 .doc 或 .pdf 文档：{relative_path}")
    if entry.size > MAX_MATERIALIZED_FILE_BYTES:
        raise RawSnapshotError(
            f"文件超过单文件按需读取上限 {MAX_MATERIALIZED_FILE_BYTES // (1024 * 1024)} MiB：{relative_path}"
        )
    if _is_document_path(relative_path):
        raw_data, raw_sha256 = _read_catalogued_source_bytes(
            source, relative_path, entry, checkpoint,
        )
        try:
            parsed = parse_document_bytes(raw_data, relative_path)
        except DocumentParserError as error:
            raise RawSnapshotError(f"无法解析工程文档 {relative_path}：{error}") from error
        if parsed["source"]["sha256"] != raw_sha256:
            raise RawSnapshotError(f"解析结果与原始文档 SHA-256 不一致：{relative_path}")
        materialized_path = _document_view_path(source_id, relative_path)
        target = raw_view / materialized_path
        if target.exists() or target.is_symlink():
            raise RawSnapshotError(f"文档已经物化，拒绝重复读取：{relative_path}")
        if not target.resolve(strict=False).is_relative_to(raw_view.resolve(strict=True)):
            raise RawSnapshotError("解析文档目标路径超出隔离目录")
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(parsed, ensure_ascii=False, indent=2).encode("utf-8")
        if len(payload) > MAX_MATERIALIZED_FILE_BYTES:
            raise RawSnapshotError(
                f"解析后的文档超过单文件物化上限 {MAX_MATERIALIZED_FILE_BYTES // (1024 * 1024)} MiB："
                f"{relative_path}"
            )
        try:
            with target.open("xb") as output:
                output.write(payload)
            target.chmod(0o444)
        except Exception:
            target.unlink(missing_ok=True)
            raise
        return {
            "path": relative_path,
            "size": entry.size,
            "sha256": raw_sha256,
            "content_type": "document",
            "materialized_path": materialized_path,
            "materialized_size": len(payload),
            "materialized_sha256": hashlib.sha256(payload).hexdigest(),
            "parser_version": PARSER_VERSION,
            "document_block_count": parsed["block_count"],
            **({
                "blob_sha": entry.blob_sha,
                "repository_path": source.git_repositories[entry.repository_prefix].prefix,
                "repository_revision": source.git_repositories[entry.repository_prefix].revision,
            } if entry.blob_sha else {}),
        }
    resolved_raw_view = raw_view.resolve(strict=True)
    source_root = resolved_raw_view / "sources" / source_id
    if not source_root.resolve(strict=False).is_relative_to(resolved_raw_view):
        raise RawSnapshotError("Raw Source 隔离目录路径无效")
    if not source_root.exists():
        source_root.mkdir(parents=True, mode=0o700, exist_ok=True)
    resolved_source_root = source_root.resolve(strict=True)
    if not resolved_source_root.is_relative_to(resolved_raw_view):
        raise RawSnapshotError("Raw Source 隔离目录路径无效")
    target = resolved_source_root.joinpath(*parts)
    if target.exists() or target.is_symlink():
        raise RawSnapshotError(f"文件已经物化，拒绝重复读取：{relative_path}")
    if not target.resolve(strict=False).is_relative_to(resolved_source_root):
        raise RawSnapshotError("Raw Source 目标路径超出隔离目录")
    target.parent.mkdir(parents=True, exist_ok=True)
    _checkpoint(checkpoint)
    digest = hashlib.sha256()
    try:
        if source.adapter == "git":
            repository = source.git_repositories.get(entry.repository_prefix)
            if repository is None:
                raise RawSnapshotError(f"Git 文件缺少所属仓库：{relative_path}")
            _validate_git_repository(source, repository)
            try:
                result = subprocess.run(
                    ["git", "-C", str(repository.path), "cat-file", "blob", entry.blob_sha or ""],
                    check=True, capture_output=True, timeout=GIT_READ_TIMEOUT_SECONDS,
                    env=_git_env(),
                )
            except (OSError, subprocess.SubprocessError) as error:
                raise RawSnapshotError(
                    f"无法从固定 Git 仓库读取 Blob：{relative_path} ({repository.revision})"
                ) from error
            data = result.stdout
            if len(data) != entry.size:
                raise RawSnapshotError(f"Git Blob 大小与固定 Tree 不一致：{relative_path}")
            git_hasher = hashlib.sha256() if repository.object_format == "sha256" else hashlib.sha1()
            git_hasher.update(f"blob {len(data)}\0".encode("ascii"))
            git_hasher.update(data)
            if git_hasher.hexdigest() != entry.blob_sha:
                raise RawSnapshotError(f"Git Blob 对象摘要校验失败：{relative_path}")
            digest.update(data)
            with target.open("xb") as output:
                output.write(data)
        else:
            try:
                before = entry.stat_signature
                source_file_path = (
                    source.source_path
                    if source.source_is_file
                    else source.source_path.joinpath(*parts)
                )
                reject_symlink_components(source_file_path)
                current = source.source_path
                if is_mount_point(current):
                    raise RawSnapshotError("Filesystem Raw Source 在调查期间变成挂载点")
                if not source.source_is_file:
                    for part in parts:
                        current = current / part
                        if is_mount_point(current):
                            raise RawSnapshotError("Filesystem Raw Source 在调查期间跨越挂载点")
                info = source_file_path.lstat()
                if _is_link_or_reparse(info):
                    raise RawSnapshotError("Filesystem Raw Source 在调查期间变成符号链接或重解析点")
                if (before is None or not stat.S_ISREG(info.st_mode)
                        or _safe_signature(info) != before):
                    raise RawSnapshotError(f"Filesystem Raw Source 在按需读取前发生变化：{relative_path}")
                with source_file_path.open("rb") as input_stream, target.open("xb") as output:
                    opened = os.fstat(input_stream.fileno())
                    if _safe_signature(opened) != before:
                        raise RawSnapshotError(f"Filesystem Raw Source 在打开前发生变化：{relative_path}")
                    written = 0
                    while True:
                        _checkpoint(checkpoint)
                        chunk = input_stream.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > entry.size:
                            raise RawSnapshotError(f"Filesystem Raw Source 读取长度异常：{relative_path}")
                        digest.update(chunk)
                        output.write(chunk)
                    after = os.fstat(input_stream.fileno())
                if _safe_signature(after) != before or written != entry.size:
                    raise RawSnapshotError(f"Filesystem Raw Source 在按需读取期间发生变化：{relative_path}")
            except OSError as error:
                raise RawSnapshotError(f"无法按需读取 Filesystem Raw Source：{relative_path}") from error
            if digest.hexdigest() != entry.sha256:
                raise RawSnapshotError(f"Filesystem Raw Source SHA-256 与固定索引不一致：{relative_path}")
        target.chmod(0o444)
    except Exception:
        target.unlink(missing_ok=True)
        raise

    repository = (
        source.git_repositories.get(entry.repository_prefix)
        if source.adapter == "git" else None
    )
    return {
        "path": relative_path,
        "size": entry.size,
        "sha256": digest.hexdigest(),
        **({"blob_sha": entry.blob_sha} if entry.blob_sha else {}),
        **({
            "repository_path": repository.prefix,
            "repository_revision": repository.revision,
        } if repository else {}),
    }




def _git_search_prefix(
    path_prefix: str,
    repository_prefix: str,
    child_repository_prefixes: list[str],
) -> str | None:
    if not repository_prefix:
        local_prefix = path_prefix
    elif not path_prefix or path_prefix == repository_prefix:
        local_prefix = ""
    elif repository_prefix.startswith(path_prefix + "/"):
        local_prefix = ""
    elif path_prefix.startswith(repository_prefix + "/"):
        local_prefix = path_prefix[len(repository_prefix) + 1:]
    else:
        return None

    # A parent Git tree stores a submodule as one Gitlink, not as searchable files.
    # Search the child repository instead whenever the requested prefix enters it.
    if local_prefix and any(
        local_prefix == child or local_prefix.startswith(child + "/")
        for child in child_repository_prefixes
    ):
        return None
    return local_prefix


def search_raw_source(
    catalog: RawCatalog,
    source_id: str,
    query: str,
    path_prefix: str = "",
    max_results: int = 50,
    *,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Search every pinned repository in a logical Raw Source without materializing files."""
    source = catalog.sources.get(source_id)
    if source is None:
        raise RawSnapshotError(f"搜索请求引用了本轮未授权的 Raw Source：{source_id}")
    query = query.strip()
    if (not query or len(query) > 256 or "\x00" in query
            or any(ord(ch) < 32 for ch in query)):
        raise RawSnapshotError("Raw Source 搜索词无效或超过 256 个字符")
    if not 1 <= max_results <= MAX_SEARCH_RESULTS:
        raise RawSnapshotError(f"Raw Source 搜索结果上限必须在 1 到 {MAX_SEARCH_RESULTS} 之间")

    prefix = path_prefix.rstrip("/")
    if prefix:
        _safe_parts(prefix)
        if not any(path == prefix or path.startswith(prefix + "/") for path in source.files):
            raise RawSnapshotError(f"搜索目录不在本轮固定 Catalog 中：{source_id}/{prefix}")

    matches: list[dict[str, Any]] = []
    truncated = False
    scanned_files = 0
    scanned_bytes = 0

    if source.adapter == "git":
        repositories = sorted(
            source.git_repositories.values(),
            key=lambda item: (item.prefix.count("/"), item.prefix),
        )
        output_bytes = 0
        for repository_index, repository in enumerate(repositories):
            _checkpoint(checkpoint)
            child_prefixes = [
                item.prefix[len(repository.prefix) + 1:] if repository.prefix
                else item.prefix
                for item in repositories
                if item.prefix and (
                    not repository.prefix or item.prefix.startswith(repository.prefix + "/")
                )
            ]
            local_prefix = _git_search_prefix(
                prefix, repository.prefix, child_prefixes,
            )
            if local_prefix is None:
                continue
            _validate_git_repository(source, repository)
            command = [
                "git", "-c", "core.quotePath=false", "-C", str(repository.path),
                "grep", "-n", "-I", "-F", "--max-count=1", "--full-name",
                "-e", query, repository.revision, "--",
            ]
            if local_prefix:
                command.append(local_prefix)
            command.extend(
                f":(exclude,icase,glob)**/*{extension}"
                for extension in sorted(UNSUPPORTED_DOCUMENT_EXTENSIONS | SUPPORTED_EXTENSIONS)
            )
            try:
                result = subprocess.run(
                    command, check=False, capture_output=True,
                    timeout=GIT_SEARCH_TIMEOUT_SECONDS, env=_git_env(),
                )
            except (OSError, subprocess.SubprocessError) as error:
                raise RawSnapshotError(
                    f"无法在固定 Git Revision 中搜索 Raw Source：{repository.prefix or '.'}"
                ) from error
            if result.returncode not in {0, 1}:
                raise RawSnapshotError(
                    f"Git Raw Source 搜索失败：{repository.prefix or '.'}"
                )
            output = result.stdout
            remaining = MAX_SEARCH_OUTPUT_BYTES - output_bytes
            if len(output) > remaining:
                output = output[:remaining]
                if output and not output.endswith(b"\n"):
                    output = output[:output.rfind(b"\n") + 1] if b"\n" in output else b""
                truncated = True
            output_bytes += len(output)
            lines = output.splitlines()
            for line_index, raw_line in enumerate(lines):
                _checkpoint(checkpoint)
                try:
                    decoded = raw_line.decode("utf-8", errors="replace")
                    fields = decoded.split(":", 3)
                    if len(fields) == 4 and fields[0] == repository.revision:
                        _, file_name, line_text, snippet = fields
                    else:
                        file_name, line_text, snippet = decoded.split(":", 2)
                    line_number = int(line_text)
                    _safe_parts(file_name)
                    full_path = (
                        f"{repository.prefix}/{file_name}"
                        if repository.prefix else file_name
                    )
                    _safe_parts(full_path)
                except (ValueError, UnicodeDecodeError) as error:
                    raise RawSnapshotError("Git Raw Source 搜索结果无法解析") from error
                entry = source.files.get(full_path)
                if entry is None or entry.repository_prefix != repository.prefix:
                    continue
                matches.append({
                    "source_id": source_id,
                    "revision": source.revision,
                    "repository_path": repository.prefix,
                    "repository_revision": repository.revision,
                    "path": full_path,
                    "line": line_number,
                    "snippet": snippet[:500],
                })
                if len(matches) >= max_results:
                    if line_index < len(lines) - 1 or repository_index < len(repositories) - 1:
                        truncated = True
                    break
            if len(matches) >= max_results or output_bytes >= MAX_SEARCH_OUTPUT_BYTES:
                break
        document_files = 0
        document_bytes = 0
        for relative, entry in sorted(source.files.items()):
            _checkpoint(checkpoint)
            if not _is_document_path(relative):
                continue
            if prefix and not (relative == prefix or relative.startswith(prefix + "/")):
                continue
            if len(matches) >= max_results:
                truncated = True
                break
            if document_files >= MAX_SEARCH_FILES_PER_REQUEST:
                truncated = True
                break
            if document_bytes + entry.size > MAX_SEARCH_BYTES_PER_REQUEST:
                truncated = True
                break
            raw_data, raw_sha256 = _read_catalogued_source_bytes(
                source, relative, entry, checkpoint,
            )
            try:
                parsed = parse_document_bytes(raw_data, relative)
                if parsed["source"]["sha256"] != raw_sha256:
                    raise RawSnapshotError(f"解析文档摘要与原始字节不一致：{relative}")
                document_matches = search_document(
                    parsed, query, max_results=max_results - len(matches),
                )
            except DocumentParserError as error:
                raise RawSnapshotError(f"无法搜索工程文档 {relative}：{error}") from error
            repository = source.git_repositories.get(entry.repository_prefix)
            for match in document_matches:
                matches.append({
                    "source_id": source_id,
                    "revision": source.revision,
                    "repository_path": repository.prefix if repository else "",
                    "repository_revision": repository.revision if repository else source.revision,
                    "path": relative,
                    "document": True,
                    "document_format": parsed["source"]["format"],
                    "locator": match["locator"],
                    "kind": match["kind"],
                    "snippet": match["snippet"],
                })
            document_files += 1
            document_bytes += entry.size
            if len(matches) >= max_results:
                truncated = True
                break
    else:
        query_bytes = query.encode("utf-8")
        for relative, entry in sorted(source.files.items()):
            _checkpoint(checkpoint)
            if prefix and not (relative == prefix or relative.startswith(prefix + "/")):
                continue
            if Path(relative).suffix.lower() in UNSUPPORTED_DOCUMENT_EXTENSIONS:
                continue
            if scanned_files >= MAX_SEARCH_FILES_PER_REQUEST:
                truncated = True
                break
            if scanned_bytes + entry.size > MAX_SEARCH_BYTES_PER_REQUEST:
                truncated = True
                break
            if _is_document_path(relative):
                raw_data, raw_sha256 = _read_catalogued_source_bytes(
                    source, relative, entry, checkpoint,
                )
                try:
                    parsed = parse_document_bytes(raw_data, relative)
                    if parsed["source"]["sha256"] != raw_sha256:
                        raise RawSnapshotError(f"解析文档摘要与原始字节不一致：{relative}")
                    document_matches = search_document(
                        parsed, query, max_results=max_results - len(matches),
                    )
                except DocumentParserError as error:
                    raise RawSnapshotError(f"无法搜索工程文档 {relative}：{error}") from error
                for match in document_matches:
                    matches.append({
                        "source_id": source_id,
                        "revision": source.revision,
                        "path": relative,
                        "document": True,
                        "document_format": parsed["source"]["format"],
                        "locator": match["locator"],
                        "kind": match["kind"],
                        "snippet": match["snippet"],
                    })
                scanned_files += 1
                scanned_bytes += entry.size
                if len(matches) >= max_results:
                    truncated = True
                    break
                continue
            parts = _safe_parts(relative)
            file_path = (
                source.source_path
                if source.source_is_file
                else source.source_path.joinpath(*parts)
            )
            try:
                reject_symlink_components(file_path)
                current = source.source_path
                if is_mount_point(current):
                    raise RawSnapshotError("Filesystem Raw Source 在搜索期间变成挂载点")
                if not source.source_is_file:
                    for part in parts:
                        current = current / part
                        if is_mount_point(current):
                            raise RawSnapshotError("Filesystem Raw Source 搜索期间跨越挂载点")
                before = file_path.lstat()
                signature = _safe_signature(before)
                if not stat.S_ISREG(before.st_mode) or signature != entry.stat_signature:
                    raise RawSnapshotError(f"Filesystem Raw Source 在搜索前发生变化：{relative}")
                digest = hashlib.sha256()
                file_matches: list[dict[str, Any]] = []
                line_number = 0
                with file_path.open("rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if _safe_signature(opened) != signature:
                        raise RawSnapshotError(f"Filesystem Raw Source 在搜索打开前发生变化：{relative}")
                    for line in stream:
                        _checkpoint(checkpoint)
                        digest.update(line)
                        line_number += 1
                        if query_bytes in line and len(matches) + len(file_matches) < max_results:
                            file_matches.append({
                                "source_id": source_id,
                                "revision": source.revision,
                                "path": relative,
                                "line": line_number,
                                "snippet": line.decode("utf-8", errors="replace").rstrip("\r\n")[:500],
                            })
                    after = os.fstat(stream.fileno())
                if _safe_signature(after) != signature or digest.hexdigest() != entry.sha256:
                    raise RawSnapshotError(f"Filesystem Raw Source 搜索内容与固定 Revision 不一致：{relative}")
            except OSError as error:
                raise RawSnapshotError(f"无法搜索 Filesystem Raw Source：{relative}") from error
            scanned_files += 1
            scanned_bytes += entry.size
            matches.extend(file_matches)
            if len(matches) >= max_results:
                truncated = True
                break

    return {
        "source_id": source_id,
        "revision": source.revision,
        "query": query,
        "path_prefix": prefix,
        "matches": matches,
        "truncated": truncated,
        "scanned_files": scanned_files if source.adapter == "filesystem" else None,
        "scanned_bytes": scanned_bytes if source.adapter == "filesystem" else None,
    }


def cleanup_raw_snapshot(snapshot_root: Path) -> None:
    """Remove a catalog or view created by this module, including read-only files."""
    if snapshot_root.is_symlink():
        raise RawSnapshotError("拒绝清理符号链接形式的 Raw Snapshot")
    if not snapshot_root.exists():
        return
    if not snapshot_root.is_dir():
        raise RawSnapshotError("Raw Snapshot 清理目标不是目录")
    for directory, dirnames, filenames in os.walk(snapshot_root, topdown=False, followlinks=False):
        current = Path(directory)
        for name in filenames:
            item = current / name
            if item.is_symlink():
                item.unlink()
            else:
                item.chmod(0o600)
        for name in dirnames:
            item = current / name
            if item.is_symlink():
                item.unlink()
            else:
                item.chmod(0o700)
        current.chmod(0o700)
    shutil.rmtree(snapshot_root)
