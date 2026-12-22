"""Deterministic source revision computation and safe repository file walking.

Follows Engineer Wiki's Source / Revision contract:
- Git repositories pin the immutable commit SHA when clean (or fall back to
  Filesystem Revision v1 when dirty or outside Git so derived indexes never
  misrepresent uncommitted working-tree bytes as a clean Git commit).
- Filesystem Revision v1 hashes raw file bytes sorted by URL-encoded POSIX
  relative path, matching engineer-llm-wiki's canonical inventory algorithm.
"""

from __future__ import annotations

import hashlib
import stat
import subprocess
from pathlib import Path
from urllib.parse import quote

from .models import SourceRevision

IGNORED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        "dist",
        "build",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".baseline",
        "runtime",
    }
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def iter_safe_files(
    root: Path,
    *,
    include_extensions: frozenset[str] | None = None,
    max_file_bytes: int = 2 * 1024 * 1024,
) -> list[tuple[str, Path]]:
    """Walk ordinary non-symlink files inside root, returning sorted (posix_rel, Path)."""
    resolved_root = root.expanduser().resolve(strict=True)
    results: list[tuple[str, Path]] = []

    def _walk(current: Path) -> None:
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for entry in entries:
            if entry.name in IGNORED_DIRS:
                continue
            try:
                info = entry.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode):
                continue
            if stat.S_ISDIR(info.st_mode):
                _walk(entry)
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            if info.st_size > max_file_bytes:
                continue
            if include_extensions is not None and entry.suffix.lower() not in include_extensions:
                continue
            rel = entry.relative_to(resolved_root).as_posix()
            results.append((rel, entry))

    _walk(resolved_root)
    results.sort(key=lambda item: item[0])
    return results


def compute_filesystem_revision(root: Path, files: list[tuple[str, Path]] | None = None) -> str:
    """Compute canonical Filesystem Revision v1 (`sha256:<hex>`)."""
    resolved_root = root.expanduser().resolve(strict=True)
    file_list = files if files is not None else iter_safe_files(resolved_root)
    entries: list[tuple[str, str]] = []
    for rel, path in file_list:
        encoded = quote(rel, safe="/")
        entries.append((encoded, sha256_file(path)))
    entries.sort(key=lambda item: item[0].encode("utf-8"))
    manifest = "".join(f"{enc}\t{digest}\n" for enc, digest in entries).encode("utf-8")
    return f"sha256:{sha256_bytes(manifest)}"


def _git_command(root: Path, args: list[str], timeout: float = 10.0) -> str | None:
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=str(root),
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
    return completed.stdout.strip()


def resolve_source_revision(
    root: Path,
    *,
    source_id: str = "local-repo",
    prefer_git: bool = True,
) -> SourceRevision:
    """Resolve an immutable SourceRevision for a repository root.

    If `root` is the top-level of a clean Git repository and `prefer_git` is True,
    pin the exact 40-char commit SHA (`adapter="git"`). If the working tree has
    uncommitted changes or is a subdirectory / non-Git directory, compute a
    deterministic Filesystem Revision (`adapter="filesystem"`) so the revision
    always matches the exact indexed bytes.
    """
    resolved_root = root.expanduser().resolve(strict=True)
    if prefer_git:
        git_top = _git_command(resolved_root, ["rev-parse", "--show-toplevel"])
        if git_top and Path(git_top).resolve() == resolved_root:
            head_sha = _git_command(resolved_root, ["rev-parse", "HEAD"])
            status = _git_command(resolved_root, ["status", "--porcelain"])
            if head_sha and len(head_sha) in {40, 64}:
                if status == "":
                    return SourceRevision(
                        source_id=source_id,
                        adapter="git",
                        revision=head_sha,
                        root_path=str(resolved_root),
                        is_dirty=False,
                    )
                fs_rev = compute_filesystem_revision(resolved_root)
                return SourceRevision(
                    source_id=source_id,
                    adapter="filesystem",
                    revision=fs_rev,
                    root_path=str(resolved_root),
                    is_dirty=True,
                )
    fs_rev = compute_filesystem_revision(resolved_root)
    return SourceRevision(
        source_id=source_id,
        adapter="filesystem",
        revision=fs_rev,
        root_path=str(resolved_root),
        is_dirty=False,
    )
