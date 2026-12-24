from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import stat
import uuid
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field
from .authorization import AuthorizationStore, Principal
from .paths import PathPolicyError, is_mount_point, resolve_workspace_path
from .run_store import IdempotencyConflict, RunStore, _timestamp


class SnapshotError(RuntimeError):
    def __init__(self, message: str, code: str = "SNAPSHOT_ERROR", status_code: int = 409):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class InitialImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    contract_version: str = Field(pattern=r"^1$")
    idempotency_key: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    reason: str = Field(min_length=1, max_length=1000)
    # An empty list explicitly classifies a file as non-Raw. Missing paths remain unknown.
    file_classifications: dict[str, list[str]] = Field(default_factory=dict)


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _json_digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical_json(value)).hexdigest()


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _is_link_or_reparse(path: Path, info: os.stat_result) -> bool:
    attrs = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    is_junction = getattr(os.path, "isjunction", None)
    return stat.S_ISLNK(info.st_mode) or bool(attrs & reparse_flag) or bool(is_junction and is_junction(path))


class SnapshotService:
    """Create immutable, content-addressed Wiki snapshots and the initial published Head."""

    MAX_FILES = 50_000
    MAX_ENTRIES = 100_000
    MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
    POLICY_VERSION = "visibility-v1"

    def __init__(self, run_store: RunStore, workspace_root: Path) -> None:
        self.run_store = run_store
        self.workspace_root = Path(workspace_root).resolve(strict=True)
        self.runtime_root = self.workspace_root / "runtime"
        self.artifact_root = self.runtime_root / "artifacts"

    @staticmethod
    def _validator_class():
        repo_root = Path(__file__).resolve().parents[4]
        validator_path = (
            repo_root / "packages" / "wiki-skills" / "skills" / "wiki-lint"
            / "scripts" / "validate.py"
        )
        if not validator_path.is_file():
            raise SnapshotError(
                "平台内置 wiki-lint Validator 不可用，拒绝导入。",
                "IMPORT_VALIDATOR_UNAVAILABLE",
                503,
            )
        spec = importlib.util.spec_from_file_location(
            "engineer_wiki_embedded_validator", validator_path
        )
        if spec is None or spec.loader is None:
            raise SnapshotError(
                "无法加载平台内置 wiki-lint Validator。",
                "IMPORT_VALIDATOR_UNAVAILABLE",
                503,
            )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.Validator

    def _assert_safe_artifact_path(self, path: Path, *, expect_directory: bool) -> Path:
        try:
            relative = Path(path).relative_to(self.workspace_root)
        except ValueError as error:
            raise SnapshotError("Artifact Store 路径超出 workspace_root。", "ARTIFACT_PATH_UNSAFE", 503) from error
        current = self.workspace_root
        parts = relative.parts
        for index, part in enumerate(parts):
            current = current / part
            try:
                info = current.lstat()
            except OSError as error:
                raise SnapshotError("Artifact Store 路径不存在或不可读取。", "ARTIFACT_CORRUPT", 503) from error
            is_last = index == len(parts) - 1
            if (
                _is_link_or_reparse(current, info)
                or is_mount_point(current)
                or (not is_last and not stat.S_ISDIR(info.st_mode))
                or (is_last and expect_directory and not stat.S_ISDIR(info.st_mode))
                or (is_last and not expect_directory and not stat.S_ISREG(info.st_mode))
            ):
                raise SnapshotError("Artifact Store 路径包含链接、挂载点或非预期文件类型。", "ARTIFACT_PATH_UNSAFE", 503)
        return current

    def _ensure_directory(self, path: Path) -> Path:
        path = Path(path)
        try:
            relative = path.relative_to(self.workspace_root)
        except ValueError as error:
            raise SnapshotError("Artifact Store 路径超出 workspace_root。", "ARTIFACT_PATH_UNSAFE", 403) from error
        current = self.workspace_root
        for part in relative.parts:
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                try:
                    current.mkdir()
                except FileExistsError:
                    pass
                info = current.lstat()
            except OSError as error:
                raise SnapshotError("无法检查 Artifact Store 目录。", "ARTIFACT_STORE_UNAVAILABLE", 503) from error
            if _is_link_or_reparse(current, info) or not stat.S_ISDIR(info.st_mode) or is_mount_point(current):
                raise SnapshotError("Artifact Store 路径包含链接、非目录或挂载点。", "ARTIFACT_PATH_UNSAFE", 403)
        return current

    def _preflight_tree(self, root: Path) -> tuple[int, int]:
        try:
            root_info = root.lstat()
        except OSError as error:
            raise SnapshotError("Wiki Import Source 不存在或不可读取。", "IMPORT_SOURCE_UNAVAILABLE", 422) from error
        if _is_link_or_reparse(root, root_info) or not stat.S_ISDIR(root_info.st_mode) or is_mount_point(root):
            raise SnapshotError("Wiki Import Source 必须是普通目录且不能是挂载点。", "IMPORT_PATH_UNSAFE", 422)

        pending = [root]
        entries_seen = 0
        file_count = 0
        total_bytes = 0
        while pending:
            directory = pending.pop()
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        path = Path(entry.path)
                        info = entry.stat(follow_symlinks=False)
                        if _is_link_or_reparse(path, info):
                            raise SnapshotError(f"Wiki 包含链接或 reparse point：{path.name}", "IMPORT_PATH_UNSAFE", 422)
                        if entry.name == ".git":
                            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                                raise SnapshotError("Wiki 的 .git 元数据不是普通文件或目录。", "IMPORT_PATH_UNSAFE", 422)
                            continue
                        entries_seen += 1
                        if entries_seen > self.MAX_ENTRIES:
                            raise SnapshotError("Wiki 目录项数量超过导入安全上限。", "IMPORT_TOO_LARGE", 413)
                        if stat.S_ISDIR(info.st_mode):
                            if is_mount_point(path):
                                raise SnapshotError("Wiki 包含跨挂载点目录。", "IMPORT_PATH_UNSAFE", 422)
                            pending.append(path)
                        elif stat.S_ISREG(info.st_mode):
                            file_count += 1
                            total_bytes += info.st_size
                            if file_count > self.MAX_FILES or total_bytes > self.MAX_TOTAL_BYTES:
                                raise SnapshotError("Wiki 文件数量或总大小超过导入安全上限。", "IMPORT_TOO_LARGE", 413)
                        else:
                            raise SnapshotError("Wiki 包含特殊文件，拒绝导入。", "IMPORT_PATH_UNSAFE", 422)
            except SnapshotError:
                raise
            except OSError as error:
                raise SnapshotError("无法安全遍历 Wiki Import Source。", "IMPORT_SOURCE_UNREADABLE", 422) from error
        return file_count, total_bytes

    def _inventory(self, root: Path):
        file_count, total_bytes = self._preflight_tree(root)
        validator = self._validator_class()
        try:
            inventory, snapshot_id, directories = validator.inventory_directory(root)
        except Exception as error:
            raise SnapshotError(
                f"Wiki 目录清单校验失败：{error}",
                "IMPORT_INVENTORY_BLOCKED",
                422,
            ) from error
        inventory_bytes = 0
        for path, _ in inventory.values():
            info = path.lstat()
            if _is_link_or_reparse(path, info) or not stat.S_ISREG(info.st_mode):
                raise SnapshotError("Wiki 文件清单包含链接或非普通文件。", "IMPORT_PATH_UNSAFE", 422)
            inventory_bytes += info.st_size
        if len(inventory) != file_count or inventory_bytes != total_bytes:
            raise SnapshotError("Wiki 在安全预检与完整清单之间发生变化。", "IMPORT_SOURCE_CHANGED", 409)
        for relative in directories:
            if relative == ".":
                continue
            directory = root.joinpath(*PurePosixPath(relative).parts)
            if is_mount_point(directory):
                raise SnapshotError(f"Wiki 包含挂载点：{relative}", "IMPORT_PATH_UNSAFE", 422)
        return validator, inventory, snapshot_id, directories, total_bytes

    @staticmethod
    def _copy_verified(source: Path, destination: Path, expected_digest: str, checkpoint: Callable[[], None] | None = None) -> tuple[str, int]:
        try:
            if source.resolve(strict=True) != source.absolute():
                raise SnapshotError("Wiki 文件路径包含链接目录。", "IMPORT_PATH_UNSAFE", 422)
            path_info = source.lstat()
            if _is_link_or_reparse(source, path_info) or not stat.S_ISREG(path_info.st_mode):
                raise SnapshotError("导入源包含非普通文件或链接。", "IMPORT_PATH_UNSAFE", 422)
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(source), flags)
        except SnapshotError:
            raise
        except OSError as error:
            raise SnapshotError("无法安全打开 Wiki 文件。", "IMPORT_SOURCE_UNREADABLE", 422) from error

        digest = hashlib.sha256()
        total = 0
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or _file_identity(path_info) != _file_identity(before):
                raise SnapshotError("Wiki 文件在打开前已变化。", "IMPORT_SOURCE_CHANGED", 409)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with os.fdopen(fd, "rb", closefd=False) as reader, destination.open("xb") as writer:
                while True:
                    if checkpoint is not None:
                        checkpoint()
                    chunk = reader.read(1024 * 1024)
                    if not chunk:
                        break
                    writer.write(chunk)
                    digest.update(chunk)
                    total += len(chunk)
                writer.flush()
                os.fsync(writer.fileno())
            after = os.fstat(fd)
            current = source.lstat()
            if (
                _file_identity(before) != _file_identity(after)
                or _file_identity(current) != _file_identity(after)
                or _is_link_or_reparse(source, current)
                or source.resolve(strict=True) != source.absolute()
                or total != after.st_size
            ):
                raise SnapshotError("Wiki 文件在复制期间发生变化。", "IMPORT_SOURCE_CHANGED", 409)
        except SnapshotError:
            raise
        except OSError as error:
            raise SnapshotError("复制 Wiki 文件失败。", "IMPORT_COPY_FAILED", 503) from error
        finally:
            os.close(fd)

        actual = digest.hexdigest()
        if actual != expected_digest:
            raise SnapshotError("Wiki 文件内容与导入前清单不一致。", "IMPORT_SOURCE_CHANGED", 409)
        return actual, total

    @staticmethod
    def _write_json(path: Path, value: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            with temporary.open("xb") as stream:
                stream.write(_canonical_json(value) + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            try:
                os.chmod(path, 0o444)
            except OSError:
                pass
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _evidence_sources(markdown_path: Path) -> dict[str, dict[str, set[str]]]:
        try:
            lines = markdown_path.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError):
            return {}
        definitions: dict[str, str] = {}
        current_id: str | None = None
        for line in lines:
            definition = re.match(r"^\s{0,3}\[\^([^\]]+)\]:\s*(.*)$", line)
            if definition:
                current_id, body = definition.groups()
                definitions[current_id] = body
            elif current_id and (line.startswith("    ") or line.startswith("\t")):
                definitions[current_id] += " " + line.strip()
            else:
                current_id = None
        sources: dict[str, dict[str, set[str]]] = {}
        for body in definitions.values():
            if not re.search(r"\b(?:source|revision|locator)\s*=", body):
                continue
            fields: dict[str, str] = {}
            for part in body.split(";"):
                match = re.fullmatch(r"\s*([a-z_][a-z_0-9]*)\s*=\s*(.*?)\s*", part)
                if match:
                    fields[match.group(1)] = match.group(2)
            if {"source", "revision", "locator"} <= fields.keys():
                sources.setdefault(fields["source"], {}).setdefault(fields["revision"], set()).add(fields["locator"])
        return sources

    @staticmethod
    def _raw_source_config_digest(source) -> str:
        return _json_digest({
            "id": source.id,
            "adapter": source.adapter,
            "location": source.location,
            "ref": source.ref,
        })

    def raw_source_config_drift(self, head: dict, configured_sources: list) -> set[str]:
        dependencies = head["dependency_manifest"]
        expected = dependencies.get("source_config_digests", {})
        current = {source.id: self._raw_source_config_digest(source) for source in configured_sources}
        return {
            source_id for source_id in dependencies.get("raw_source_ids", [])
            if expected.get(source_id) != current.get(source_id)
        }

    def _classify_files(
        self,
        wiki_root: Path,
        inventory: dict[str, tuple[Path, str]],
        configured_sources: dict,
        declarations: dict[str, list[str]],
    ) -> tuple[dict, dict]:
        unknown_paths = set(declarations) - set(inventory)
        if unknown_paths:
            raise SnapshotError(
                "文件分类引用了不在导入清单中的路径：" + ", ".join(sorted(unknown_paths)[:5]),
                "IMPORT_CLASSIFICATION_INVALID",
                422,
            )
        configured_source_ids = set(configured_sources)
        path_dependencies = []
        all_dependencies: set[str] = set()
        all_revision_refs: set[tuple[str, str]] = set()
        counts = {"raw_derived": 0, "declared_non_raw": 0, "unknown": 0}
        for relative in sorted(inventory):
            declared = declarations.get(relative, [])
            if len(declared) != len(set(declared)):
                raise SnapshotError(f"文件分类包含重复 Raw Source：{relative}", "IMPORT_CLASSIFICATION_INVALID", 422)
            invalid_sources = set(declared) - configured_source_ids
            if invalid_sources:
                raise SnapshotError(
                    f"文件分类引用了未配置的 Raw Source：{relative}",
                    "IMPORT_CLASSIFICATION_INVALID",
                    422,
                )
            evidence_revisions = (
                self._evidence_sources(wiki_root.joinpath(*PurePosixPath(relative).parts))
                if relative.lower().endswith(".md") else {}
            )
            evidence_source_ids = set(evidence_revisions)
            unavailable_evidence = evidence_source_ids - configured_source_ids
            dependencies = set(declared) | (evidence_source_ids & configured_source_ids)
            if unavailable_evidence:
                classification = "unknown"
            elif evidence_source_ids:
                classification = "raw_derived"
            elif relative in declarations:
                classification = "raw_derived" if dependencies else "declared_non_raw"
            else:
                classification = "unknown"
            revision_refs = [
                {"source_id": source_id, "revision_id": revision_id}
                for source_id in sorted(evidence_revisions)
                for revision_id in sorted(evidence_revisions[source_id])
            ]
            evidence_refs = [
                {
                    "source_id": source_id,
                    "revision_id": revision_id,
                    "locator": locator,
                }
                for source_id in sorted(evidence_revisions)
                for revision_id in sorted(evidence_revisions[source_id])
                for locator in sorted(evidence_revisions[source_id][revision_id])
            ]
            all_revision_refs.update(
                (item["source_id"], item["revision_id"]) for item in revision_refs
            )
            counts[classification] += 1
            all_dependencies.update(dependencies)
            path_dependencies.append({
                "path": relative,
                "classification": classification,
                "raw_source_ids": sorted(dependencies),
                "evidence_source_ids": sorted(evidence_source_ids),
                "evidence_refs": evidence_refs,
                "revision_refs": revision_refs,
            })

        classification_status = "unclassified" if counts["unknown"] else "complete"
        visibility_mode = (
            "quarantined" if classification_status == "unclassified"
            else "source_intersection" if all_dependencies
            else "kb_readers"
        )
        dependency_payload = {
            "manifest_version": 1,
            "snapshot_id": None,
            "path_dependencies": path_dependencies,
            "unknown_paths": [
                item["path"] for item in path_dependencies
                if item["classification"] == "unknown"
            ],
            "revision_set": [
                {"source_id": source_id, "revision_id": revision_id}
                for source_id, revision_id in sorted(all_revision_refs)
            ],
            "source_config_digests": {
                source_id: self._raw_source_config_digest(configured_sources[source_id])
                for source_id in sorted(all_dependencies)
            },
            "file_lineage": [],
            "dependency_reduction_approval_ids": [],
        }
        return (
            {
                **dependency_payload,
                "classification_status": classification_status,
                "counts": counts,
                "raw_source_ids": sorted(all_dependencies),
            },
            {
                "manifest_version": 1,
                "visibility_mode": visibility_mode,
                "classification_status": classification_status,
                "target_scope": (
                    "quarantined" if visibility_mode == "quarantined"
                    else "kb_readers_with_all_raw_grants" if visibility_mode == "source_intersection"
                    else "all_kb_readers"
                ),
                "policy_version": self.POLICY_VERSION,
            },
        )

    def _artifact_paths(self, knowledge_base_id: str, snapshot_id: str) -> dict[str, Path]:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", knowledge_base_id):
            raise SnapshotError("知识库标识无效。", "ARTIFACT_PATH_UNSAFE", 503)
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", snapshot_id):
            raise SnapshotError("快照标识无效。", "ARTIFACT_PATH_UNSAFE", 503)
        digest = snapshot_id.removeprefix("sha256:")
        kb_root = self.artifact_root / "knowledge-bases" / knowledge_base_id
        return {
            "kb_root": kb_root,
            "snapshot": kb_root / "snapshots" / digest,
            "dependency_dir": kb_root / "dependency-manifests",
            "visibility_dir": kb_root / "visibility-manifests",
        }

    def _freeze_snapshot(
        self,
        knowledge_base_id: str,
        source_root: Path,
        inventory: dict[str, tuple[Path, str]],
        snapshot_id: str,
        total_bytes: int,
        staging_root: Path,
    ) -> tuple[Path, dict]:
        staged_snapshot = staging_root / "snapshot"
        staged_wiki = staged_snapshot / "wiki"
        staged_wiki.mkdir(parents=True)
        files = []
        for relative, (source, expected_digest) in sorted(inventory.items()):
            digest, size = self._copy_verified(
                source,
                staged_wiki.joinpath(*PurePosixPath(relative).parts),
                expected_digest,
            )
            files.append({"path": relative, "size": size, "sha256": digest})

        _, _, source_after, _, _ = self._inventory(source_root)
        validator, copied_inventory, copied_snapshot, _, copied_bytes = self._inventory(staged_wiki)
        if source_after != snapshot_id or copied_snapshot != snapshot_id or copied_bytes != total_bytes:
            raise SnapshotError("Wiki 在导入期间发生变化，拒绝冻结。", "IMPORT_SOURCE_CHANGED", 409)

        lint_report = validator(staged_wiki).run()
        if lint_report.get("deterministic_status") != "PASS":
            raise SnapshotError(
                "Wiki 确定性 Lint 未通过，拒绝建立正式 Head。",
                "IMPORT_LINT_BLOCKED",
                422,
            )

        manifest = {
            "manifest_version": 1,
            "snapshot_scheme": "wiki-inventory-v1",
            "snapshot_id": snapshot_id,
            "file_count": len(files),
            "total_bytes": total_bytes,
            "files": files,
            "lint": {
                "validator_version": lint_report.get("validator_version"),
                "deterministic_status": lint_report.get("deterministic_status"),
                "evidence_content_status": lint_report.get("evidence_content_status", "NOT_CHECKED"),
                "summary": lint_report.get("summary", {}),
            },
        }
        self._write_json(staged_snapshot / "manifest.json", manifest)
        return staged_snapshot, {"manifest": manifest, "lint_report": lint_report}

    @staticmethod
    def _make_read_only(root: Path) -> None:
        for directory, subdirectories, files in os.walk(root, topdown=False):
            for filename in files:
                try:
                    os.chmod(Path(directory) / filename, 0o444)
                except OSError:
                    pass
            for name in subdirectories:
                try:
                    os.chmod(Path(directory) / name, 0o555)
                except OSError:
                    pass
            try:
                os.chmod(directory, 0o555)
            except OSError:
                pass

    def resolve_import_source(self, knowledge_base) -> Path:
        """Resolve the configured Wiki source while rejecting links and mount points."""
        try:
            current = self.workspace_root
            for component in PurePosixPath(knowledge_base.path).parts:
                current = current / component
                info = current.lstat()
                if _is_link_or_reparse(current, info) or is_mount_point(current):
                    raise SnapshotError(
                        "Wiki Import Source 路径包含链接或挂载点。",
                        "IMPORT_PATH_UNSAFE",
                        422,
                    )
            return resolve_workspace_path(self.workspace_root, knowledge_base.path)
        except SnapshotError:
            raise
        except (PathPolicyError, OSError, ValueError) as error:
            raise SnapshotError(
                "配置的 Wiki Import Source 不可用或不安全。",
                "IMPORT_SOURCE_UNAVAILABLE",
                422,
            ) from error

    def import_initial(
        self,
        knowledge_base,
        actor: Principal,
        request: InitialImportRequest,
        *,
        source_root_override: Path | None = None,
    ) -> dict:
        acl = AuthorizationStore(self.run_store)
        if not actor.is_system_admin and not acl.has_kb_permission(
            actor, knowledge_base.knowledge_base_id, "kb.import"
        ):
            raise SnapshotError("缺少知识库导入权限。", "PERMISSION_DENIED", 403)

        source_root = (
            source_root_override
            if source_root_override is not None
            else self.resolve_import_source(knowledge_base)
        )

        _, inventory, snapshot_id, _, total_bytes = self._inventory(source_root)
        if not any(path.lower().endswith(".md") for path in inventory):
            raise SnapshotError("Import Source 至少需要一个 Markdown 页面。", "IMPORT_EMPTY_WIKI", 422)

        configured_sources = {source.id: source for source in knowledge_base.raw_sources}
        import_id = "import_" + uuid.uuid4().hex
        staging_parent = self._ensure_directory(self.artifact_root / ".staging")
        staging_root = staging_parent / import_id
        staging_root.mkdir()
        try:
            staged_snapshot, frozen = self._freeze_snapshot(
                knowledge_base.knowledge_base_id,
                source_root,
                inventory,
                snapshot_id,
                total_bytes,
                staging_root,
            )
            dependency_payload, visibility_payload = self._classify_files(
                staged_snapshot / "wiki",
                inventory,
                configured_sources,
                request.file_classifications,
            )
            visibility_mode = visibility_payload["visibility_mode"]
            head_status = "quarantined" if visibility_mode == "quarantined" else "published"
            requires_declassification = (
                visibility_mode == "kb_readers"
                or (
                    bool(knowledge_base.raw_sources)
                    and dependency_payload["counts"]["declared_non_raw"] > 0
                )
            )
            if requires_declassification and not acl.has_kb_permission(
                actor, knowledge_base.knowledge_base_id, "kb.declassify"
            ):
                raise SnapshotError(
                    "将初始知识库内容开放给全部 KB Reader 需要 kb.declassify 授权。",
                    "KB_DECLASSIFY_REQUIRED",
                    403,
                )
            if visibility_mode == "source_intersection":
                for source_id in dependency_payload["raw_source_ids"]:
                    if not acl.has_raw_read(actor, knowledge_base.knowledge_base_id, source_id):
                        raise SnapshotError(
                            f"导入者缺少 Raw Source 读取授权：{source_id}",
                            "RAW_ACCESS_DENIED",
                            403,
                        )
            dependency_payload["snapshot_id"] = snapshot_id
            dependency_id = _json_digest(dependency_payload)
            dependency_manifest = {
                **dependency_payload,
                "dependency_manifest_id": dependency_id,
            }
            visibility_payload["dependency_manifest_id"] = dependency_id
            visibility_payload["snapshot_id"] = snapshot_id
            visibility_id = _json_digest(visibility_payload)
            visibility_manifest = {
                **visibility_payload,
                "visibility_manifest_id": visibility_id,
            }

            paths = self._artifact_paths(knowledge_base.knowledge_base_id, snapshot_id)
            for directory in (paths["snapshot"].parent, paths["dependency_dir"], paths["visibility_dir"]):
                self._ensure_directory(directory)

            try:
                snapshot_info = paths["snapshot"].lstat()
                if _is_link_or_reparse(paths["snapshot"], snapshot_info) or not stat.S_ISDIR(snapshot_info.st_mode):
                    raise SnapshotError("Artifact Store Snapshot 路径不安全。", "ARTIFACT_PATH_UNSAFE", 503)
                snapshot_exists = True
            except FileNotFoundError:
                snapshot_exists = False
            if snapshot_exists:
                try:
                    manifest_path = paths["snapshot"] / "manifest.json"
                    self._assert_safe_artifact_path(manifest_path, expect_directory=False)
                    existing_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    _, _, existing_snapshot, _, _ = self._inventory(paths["snapshot"] / "wiki")
                except (OSError, ValueError, KeyError, SnapshotError) as error:
                    raise SnapshotError("Artifact Store 中存在损坏的同名 Snapshot。", "ARTIFACT_CORRUPT", 503) from error
                expected_manifest = frozen["manifest"]
                if (
                    existing_manifest.get("snapshot_id") != snapshot_id
                    or existing_snapshot != snapshot_id
                    or existing_manifest.get("snapshot_scheme") != "wiki-inventory-v1"
                    or existing_manifest.get("file_count") != expected_manifest["file_count"]
                    or existing_manifest.get("total_bytes") != expected_manifest["total_bytes"]
                    or existing_manifest.get("files") != expected_manifest["files"]
                ):
                    raise SnapshotError("Artifact Store Snapshot Manifest 与内容摘要不匹配。", "ARTIFACT_CORRUPT", 503)
                shutil.rmtree(staging_root, ignore_errors=True)
            else:
                os.replace(staged_snapshot, paths["snapshot"])
                self._make_read_only(paths["snapshot"])
                shutil.rmtree(staging_root, ignore_errors=True)

            dependency_path = paths["dependency_dir"] / f"{dependency_id.removeprefix('sha256:')}.json"
            visibility_path = paths["visibility_dir"] / f"{visibility_id.removeprefix('sha256:')}.json"
            if dependency_path.exists():
                self._assert_safe_artifact_path(dependency_path, expect_directory=False)
                existing = json.loads(dependency_path.read_text(encoding="utf-8"))
                if existing != dependency_manifest:
                    raise SnapshotError("Dependency Manifest ID 冲突。", "ARTIFACT_CORRUPT", 503)
            else:
                self._write_json(dependency_path, dependency_manifest)
            if visibility_path.exists():
                self._assert_safe_artifact_path(visibility_path, expect_directory=False)
                existing = json.loads(visibility_path.read_text(encoding="utf-8"))
                if existing != visibility_manifest:
                    raise SnapshotError("Visibility Manifest ID 冲突。", "ARTIFACT_CORRUPT", 503)
            else:
                self._write_json(visibility_path, visibility_manifest)

            relative_paths = {
                "snapshot": paths["snapshot"].relative_to(self.workspace_root).as_posix(),
                "manifest": (paths["snapshot"] / "manifest.json").relative_to(self.workspace_root).as_posix(),
                "dependency": dependency_path.relative_to(self.workspace_root).as_posix(),
                "visibility": visibility_path.relative_to(self.workspace_root).as_posix(),
                "wiki": (paths["snapshot"] / "wiki").relative_to(self.workspace_root).as_posix(),
            }
            # The Search index is a required read artifact. Build it from the
            # immutable copy before publishing the initial Head; a failed build
            # must leave the configured source and published pointer untouched.
            if head_status == "published":
                from .graph import build_graph
                from .reader import load_snapshot_data
                from .search import prepare_search_index

                indexed_kb = knowledge_base.model_copy(update={"path": relative_paths["wiki"]})
                indexed_snapshot = load_snapshot_data(
                    indexed_kb, self.workspace_root, use_cache=False
                )
                if indexed_snapshot["snapshot_id"] != snapshot_id:
                    raise SnapshotError(
                        "Initial Import Reader Snapshot 与 Artifact Store 不一致。",
                        "SNAPSHOT_INDEX_MISMATCH",
                        503,
                    )
                prepare_search_index(indexed_kb, self.workspace_root, indexed_snapshot)
                graph_index = build_graph(indexed_kb, indexed_snapshot)
                if graph_index.get("snapshot_id") != snapshot_id:
                    raise SnapshotError(
                        "Initial Import Graph Index 与 Artifact Store 不一致。",
                        "SNAPSHOT_INDEX_MISMATCH",
                        503,
                    )

            request_payload = {
                "knowledge_base_id": knowledge_base.knowledge_base_id,
                "snapshot_id": snapshot_id,
                "dependency_manifest_id": dependency_id,
                "visibility_manifest_id": visibility_id,
                "reason": request.reason,
                "contract_version": request.contract_version,
            }
            request_digest = _json_digest(request_payload)
            visibility_mode = visibility_manifest["visibility_mode"]
            head_status = "quarantined" if visibility_mode == "quarantined" else "published"
            release_id = "release_" + uuid.uuid4().hex
            created_at = _timestamp()

            with self.run_store._transaction() as connection:
                previous_request = connection.execute(
                    """SELECT request_digest,result_json FROM initial_import_requests
                       WHERE knowledge_base_id=? AND idempotency_key=?""",
                    (knowledge_base.knowledge_base_id, request.idempotency_key),
                ).fetchone()
                if previous_request is not None:
                    if previous_request["request_digest"] != request_digest:
                        raise IdempotencyConflict("Initial Import 幂等键已用于不同请求。")
                    result = json.loads(previous_request["result_json"])
                    return {**result, "created": False, "no_op": True}

                head = connection.execute(
                    "SELECT * FROM knowledge_base_heads WHERE knowledge_base_id=?",
                    (knowledge_base.knowledge_base_id,),
                ).fetchone()
                if head is not None:
                    same = (
                        head["current_snapshot_id"] == snapshot_id
                        and head["current_visibility_manifest_id"] == visibility_id
                    )
                    if not same:
                        raise SnapshotError(
                            "知识库已经初始化；后续目录变更必须进入 Candidate / Review 流程，不能覆盖正式 Head。",
                            "KB_ALREADY_IMPORTED",
                            409,
                        )
                    result = {
                        "knowledge_base_id": knowledge_base.knowledge_base_id,
                        "snapshot_id": snapshot_id,
                        "dependency_manifest_id": dependency_id,
                        "visibility_manifest_id": visibility_id,
                        "visibility_mode": visibility_mode,
                        "status": head["status"],
                        "release_sequence": head["release_sequence"],
                        "created": False,
                        "no_op": True,
                        "lint": frozen["lint_report"],
                        "classification": dependency_manifest["counts"],
                    }
                else:
                    connection.execute(
                        """INSERT INTO snapshots
                           (knowledge_base_id,snapshot_id,snapshot_scheme,manifest_path,
                            file_count,total_bytes,created_by,created_at,source_path)
                           VALUES (?,?,?,?,?,?,?,?,?)""",
                        (
                            knowledge_base.knowledge_base_id,
                            snapshot_id,
                            "wiki-inventory-v1",
                            relative_paths["manifest"],
                            len(inventory),
                            total_bytes,
                            actor.principal_id,
                            created_at,
                            knowledge_base.path,
                        ),
                    )
                    connection.execute(
                        """INSERT INTO snapshot_dependency_manifests
                           (dependency_manifest_id,knowledge_base_id,snapshot_id,manifest_path,
                            classification_status,created_by,created_at)
                           VALUES (?,?,?,?,?,?,?)""",
                        (
                            dependency_id,
                            knowledge_base.knowledge_base_id,
                            snapshot_id,
                            relative_paths["dependency"],
                            dependency_manifest["classification_status"],
                            actor.principal_id,
                            created_at,
                        ),
                    )
                    connection.execute(
                        """INSERT INTO snapshot_visibility_manifests
                           (visibility_manifest_id,knowledge_base_id,snapshot_id,
                            dependency_manifest_id,manifest_path,visibility_mode,
                            classification_status,target_scope,policy_version,created_by,created_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            visibility_id,
                            knowledge_base.knowledge_base_id,
                            snapshot_id,
                            dependency_id,
                            relative_paths["visibility"],
                            visibility_mode,
                            visibility_manifest["classification_status"],
                            visibility_manifest["target_scope"],
                            visibility_manifest["policy_version"],
                            actor.principal_id,
                            created_at,
                        ),
                    )
                    connection.execute(
                        """INSERT INTO release_events
                           (release_id,knowledge_base_id,sequence,action,from_snapshot_id,
                            to_snapshot_id,target_visibility_manifest_id,rollback_target_release_id,
                            base_release_sequence,candidate_id,approval_id,idempotency_key,
                            actor_principal_id,reason,created_at)
                           VALUES (?,?,1,'initial_import',NULL,?,?,NULL,NULL,NULL,NULL,?,?,?,?)""",
                        (
                            release_id,
                            knowledge_base.knowledge_base_id,
                            snapshot_id,
                            visibility_id,
                            request.idempotency_key,
                            actor.principal_id,
                            request.reason,
                            created_at,
                        ),
                    )
                    connection.execute(
                        """INSERT INTO knowledge_base_heads
                           (knowledge_base_id,current_snapshot_id,current_visibility_manifest_id,
                            release_sequence,status,updated_at,updated_by)
                           VALUES (?,?,?,?,?,?,?)""",
                        (
                            knowledge_base.knowledge_base_id,
                            snapshot_id,
                            visibility_id,
                            1,
                            head_status,
                            created_at,
                            actor.principal_id,
                        ),
                    )
                    result = {
                        "knowledge_base_id": knowledge_base.knowledge_base_id,
                        "snapshot_id": snapshot_id,
                        "dependency_manifest_id": dependency_id,
                        "visibility_manifest_id": visibility_id,
                        "visibility_mode": visibility_mode,
                        "status": head_status,
                        "release_sequence": 1,
                        "created": True,
                        "no_op": False,
                        "lint": frozen["lint_report"],
                        "classification": dependency_manifest["counts"],
                    }

                connection.execute(
                    """INSERT INTO initial_import_requests
                       (knowledge_base_id,idempotency_key,request_digest,snapshot_id,
                        dependency_manifest_id,visibility_manifest_id,result_json,created_by,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        knowledge_base.knowledge_base_id,
                        request.idempotency_key,
                        request_digest,
                        snapshot_id,
                        dependency_id,
                        visibility_id,
                        json.dumps(result, ensure_ascii=False, sort_keys=True),
                        actor.principal_id,
                        created_at,
                    ),
                )
                AuthorizationStore._audit(
                    connection,
                    actor,
                    "kb.initial_import",
                    "knowledge_base",
                    knowledge_base.knowledge_base_id,
                    "changed" if result["created"] else "allowed",
                    request.reason,
                    {
                        "snapshot_id": snapshot_id,
                        "dependency_manifest_id": dependency_id,
                        "visibility_manifest_id": visibility_id,
                        "visibility_mode": visibility_mode,
                        "release_sequence": result["release_sequence"],
                    },
                )
            return result
        except (SnapshotError, IdempotencyConflict):
            raise
        except (OSError, sqlite3.Error, ValueError) as error:
            raise SnapshotError("Initial Import 失败；正式 Head 未发生变更。", "IMPORT_FAILED", 503) from error
        finally:
            if staging_root.exists():
                shutil.rmtree(staging_root, ignore_errors=True)

    def _validate_kb_readers_release(
        self,
        connection: sqlite3.Connection,
        release: dict,
        snapshot_id: str,
        visibility_manifest_id: str,
    ) -> None:
        """Require a durable declassification decision for the exact published visibility."""
        seen: set[str] = set()
        current = release
        for _ in range(1000):
            release_id = current.get("release_id")
            if (
                not isinstance(release_id, str)
                or not release_id
                or release_id in seen
                or current.get("to_snapshot_id") != snapshot_id
                or current.get("target_visibility_manifest_id") != visibility_manifest_id
            ):
                raise SnapshotError(
                    "kb_readers Release 缺少与当前 Snapshot / Visibility Manifest 精确绑定的授权决定。",
                    "VISIBILITY_APPROVAL_INVALID",
                    503,
                )
            seen.add(release_id)
            action = current.get("action")
            if action == "initial_import":
                request = connection.execute(
                    """SELECT snapshot_id,dependency_manifest_id,visibility_manifest_id,
                              result_json,created_by
                       FROM initial_import_requests
                       WHERE knowledge_base_id=? AND idempotency_key=?""",
                    (current["knowledge_base_id"], current["idempotency_key"]),
                ).fetchone()
                audit = connection.execute(
                    """SELECT metadata_json FROM audit_events
                       WHERE actor_principal_id=? AND action='kb.initial_import'
                         AND target_type='knowledge_base' AND target_id=? AND reason=?
                       ORDER BY created_at DESC,event_id DESC LIMIT 1""",
                    (
                        current["actor_principal_id"],
                        current["knowledge_base_id"],
                        current["reason"],
                    ),
                ).fetchone()
                if request is None or audit is None:
                    raise SnapshotError(
                        "初始 kb_readers Release 缺少经 kb.declassify 授权的导入记录。",
                        "VISIBILITY_APPROVAL_INVALID",
                        503,
                    )
                try:
                    result = json.loads(request["result_json"])
                    metadata = json.loads(audit["metadata_json"])
                except (TypeError, ValueError):
                    result, metadata = {}, {}
                if not isinstance(result, dict) or not isinstance(metadata, dict) or (
                    request["created_by"] != current["actor_principal_id"]
                    or request["snapshot_id"] != snapshot_id
                    or request["visibility_manifest_id"] != visibility_manifest_id
                    or result.get("snapshot_id") != snapshot_id
                    or result.get("visibility_manifest_id") != visibility_manifest_id
                    or result.get("visibility_mode") != "kb_readers"
                    or metadata.get("snapshot_id") != snapshot_id
                    or metadata.get("visibility_manifest_id") != visibility_manifest_id
                    or metadata.get("visibility_mode") != "kb_readers"
                    or metadata.get("release_sequence") != current["sequence"]
                ):
                    raise SnapshotError(
                        "初始 kb_readers 导入记录与当前 Visibility Manifest 不一致。",
                        "VISIBILITY_APPROVAL_INVALID",
                        503,
                    )
                return
            if action == "publish":
                approval_id = current.get("approval_id")
                candidate_id = current.get("candidate_id")
                if not isinstance(approval_id, str) or not approval_id or not isinstance(candidate_id, str):
                    raise SnapshotError(
                        "kb_readers Publish Release 缺少 Approval / Candidate 绑定。",
                        "VISIBILITY_APPROVAL_INVALID",
                        503,
                    )
                approval = connection.execute(
                    """SELECT * FROM review_decisions
                       WHERE approval_id=? AND candidate_id=? AND decision='approve'""",
                    (approval_id, candidate_id),
                ).fetchone()
                if approval is None:
                    raise SnapshotError(
                        "kb_readers Publish Release 引用的 Approval 不存在。",
                        "VISIBILITY_APPROVAL_INVALID",
                        503,
                    )
                round_row = connection.execute(
                    """SELECT * FROM review_rounds
                       WHERE review_round_id=? AND candidate_id=?""",
                    (approval["review_round_id"], candidate_id),
                ).fetchone()
                candidate = connection.execute(
                    "SELECT * FROM candidates WHERE candidate_id=?",
                    (candidate_id,),
                ).fetchone()
                if (
                    approval["visibility_manifest_id"] != visibility_manifest_id
                    or approval["candidate_snapshot_id"] != snapshot_id
                    or approval["target_visibility_scope"] != "kb_readers"
                    or round_row is None
                    or round_row["status"] != "published"
                    or round_row["visibility_manifest_id"] != visibility_manifest_id
                    or round_row["candidate_snapshot_id"] != snapshot_id
                    or candidate is None
                    or candidate["visibility_manifest_id"] != visibility_manifest_id
                    or candidate["candidate_snapshot_id"] != snapshot_id
                    or candidate["status"] != "published"
                ):
                    raise SnapshotError(
                        "kb_readers Approval 未批准当前 Candidate 的精确 Visibility Manifest。",
                        "VISIBILITY_APPROVAL_INVALID",
                        503,
                    )
                return
            if action != "rollback":
                break
            target_id = current.get("rollback_target_release_id")
            if not isinstance(target_id, str) or not target_id:
                break
            target = connection.execute(
                """SELECT * FROM release_events
                   WHERE release_id=? AND knowledge_base_id=?""",
                (target_id, current["knowledge_base_id"]),
            ).fetchone()
            if target is None or int(target["sequence"]) >= int(current["sequence"]):
                break
            current = dict(target)
        raise SnapshotError(
            "kb_readers Release 无法追溯到有效的初始 declassification 或 Review Approval。",
            "VISIBILITY_APPROVAL_INVALID",
            503,
        )

    def get_visibility_bundle(
        self,
        knowledge_base_id: str,
        snapshot_id: str,
        visibility_manifest_id: str,
    ) -> dict:
        """Resolve an immutable historical Visibility / Dependency Manifest pair."""
        if not all(isinstance(value, str) and value for value in (
            knowledge_base_id, snapshot_id, visibility_manifest_id
        )):
            raise SnapshotError("历史 Wiki 版本绑定缺失。", "HISTORICAL_VISIBILITY_UNAVAILABLE", 403)
        with self.run_store._connection() as connection:
            visibility_row = connection.execute(
                """SELECT v.*,d.manifest_path AS dependency_manifest_path,
                          d.dependency_manifest_id AS joined_dependency_manifest_id,
                          d.classification_status AS dependency_classification_status
                   FROM snapshot_visibility_manifests v
                   JOIN snapshot_dependency_manifests d
                     ON d.knowledge_base_id=v.knowledge_base_id
                    AND d.dependency_manifest_id=v.dependency_manifest_id
                   WHERE v.knowledge_base_id=? AND v.snapshot_id=?
                     AND v.visibility_manifest_id=?""",
                (knowledge_base_id, snapshot_id, visibility_manifest_id),
            ).fetchone()
            if visibility_row is None:
                raise SnapshotError(
                    "历史 Snapshot 与 Visibility Manifest 不存在匹配关系。",
                    "HISTORICAL_VISIBILITY_INVALID",
                    403,
                )
            release_row = connection.execute(
                """SELECT * FROM release_events
                   WHERE knowledge_base_id=? AND to_snapshot_id=?
                     AND target_visibility_manifest_id=?
                   ORDER BY sequence DESC LIMIT 1""",
                (knowledge_base_id, snapshot_id, visibility_manifest_id),
            ).fetchone()
        visibility = self._read_artifact_json(visibility_row["manifest_path"])
        dependency = self._read_artifact_json(visibility_row["dependency_manifest_path"])
        visibility_payload = {
            key: value for key, value in visibility.items()
            if key != "visibility_manifest_id"
        }
        dependency_payload = {
            key: value for key, value in dependency.items()
            if key != "dependency_manifest_id"
        }
        source_ids = dependency.get("raw_source_ids")
        mode = visibility.get("visibility_mode")
        if (
            visibility.get("visibility_manifest_id") != visibility_manifest_id
            or _json_digest(visibility_payload) != visibility_manifest_id
            or visibility.get("snapshot_id") != snapshot_id
            or dependency.get("snapshot_id") != snapshot_id
            or dependency.get("dependency_manifest_id") != visibility.get("dependency_manifest_id")
            or visibility_row["joined_dependency_manifest_id"] != visibility.get("dependency_manifest_id")
            or _json_digest(dependency_payload) != visibility.get("dependency_manifest_id")
            or visibility_row["classification_status"] != visibility.get("classification_status")
            or visibility_row["dependency_classification_status"] != dependency.get("classification_status")
            or visibility.get("classification_status") != dependency.get("classification_status")
            or not isinstance(source_ids, list)
            or any(not isinstance(source_id, str) or not source_id for source_id in source_ids)
            or source_ids != sorted(set(source_ids))
            or mode not in {"kb_readers", "source_intersection", "quarantined"}
            or (mode == "source_intersection") != bool(source_ids)
            or (mode == "quarantined") != (visibility.get("classification_status") == "unclassified")
            or visibility.get("target_scope") != (
                "quarantined" if mode == "quarantined"
                else "kb_readers_with_all_raw_grants" if mode == "source_intersection"
                else "all_kb_readers"
            )
            or visibility.get("policy_version") != self.POLICY_VERSION
            or release_row is None
        ):
            raise SnapshotError(
                "历史 Visibility / Dependency Manifest 校验失败。",
                "HISTORICAL_VISIBILITY_INVALID",
                403,
            )
        if mode == "kb_readers":
            with self.run_store._connection() as connection:
                self._validate_kb_readers_release(
                    connection, dict(release_row), snapshot_id, visibility_manifest_id
                )
        return {
            "visibility_manifest": visibility,
            "dependency_manifest": dependency,
            "release": dict(release_row),
        }

    def get_head(self, knowledge_base_id: str) -> dict | None:
        with self.run_store._connection() as connection:
            row = connection.execute(
                "SELECT * FROM knowledge_base_heads WHERE knowledge_base_id=?",
                (knowledge_base_id,),
            ).fetchone()
            if row is None:
                return None
            release_row = connection.execute(
                """SELECT * FROM release_events
                   WHERE knowledge_base_id=? AND sequence=?""",
                (knowledge_base_id, row["release_sequence"]),
            ).fetchone()
            visibility_row = connection.execute(
                """SELECT manifest_path,dependency_manifest_id FROM snapshot_visibility_manifests
                   WHERE visibility_manifest_id=? AND knowledge_base_id=?""",
                (row["current_visibility_manifest_id"], knowledge_base_id),
            ).fetchone()
            dependency_row = connection.execute(
                """SELECT manifest_path FROM snapshot_dependency_manifests
                   WHERE dependency_manifest_id=? AND knowledge_base_id=?""",
                (visibility_row["dependency_manifest_id"], knowledge_base_id),
            ).fetchone() if visibility_row else None
        if release_row is None or (
            release_row["to_snapshot_id"] != row["current_snapshot_id"]
            or release_row["target_visibility_manifest_id"] != row["current_visibility_manifest_id"]
        ):
            raise SnapshotError(
                "Published Head 没有匹配的不可变 Release Event。",
                "HEAD_CORRUPT",
                503,
            )
        if visibility_row is None or dependency_row is None:
            raise SnapshotError("Published Head 引用的 Manifest 不完整。", "HEAD_CORRUPT", 503)
        visibility = self._read_artifact_json(visibility_row["manifest_path"])
        dependency = self._read_artifact_json(dependency_row["manifest_path"])
        dependency_payload = {
            key: value for key, value in dependency.items()
            if key != "dependency_manifest_id"
        }
        visibility_payload = {
            key: value for key, value in visibility.items()
            if key != "visibility_manifest_id"
        }
        visibility_mode = visibility.get("visibility_mode")
        source_ids = dependency.get("raw_source_ids")
        if (
            visibility.get("visibility_manifest_id") != row["current_visibility_manifest_id"]
            or _json_digest(visibility_payload) != row["current_visibility_manifest_id"]
            or visibility.get("snapshot_id") != row["current_snapshot_id"]
            or dependency.get("dependency_manifest_id") != visibility.get("dependency_manifest_id")
            or _json_digest(dependency_payload) != visibility.get("dependency_manifest_id")
            or dependency.get("snapshot_id") != row["current_snapshot_id"]
            or visibility.get("classification_status") != dependency.get("classification_status")
            or not isinstance(source_ids, list)
            or any(not isinstance(source_id, str) or not source_id for source_id in source_ids)
            or source_ids != sorted(set(source_ids))
            or (row["status"] == "quarantined") != (visibility_mode == "quarantined")
            or (visibility_mode == "quarantined") != (visibility.get("classification_status") == "unclassified")
            or (visibility_mode == "source_intersection" and not source_ids)
            or (visibility_mode == "kb_readers" and source_ids)
            or visibility_mode not in {"kb_readers", "source_intersection", "quarantined"}
            or visibility.get("target_scope") != (
                "quarantined" if visibility_mode == "quarantined"
                else "kb_readers_with_all_raw_grants" if visibility_mode == "source_intersection"
                else "all_kb_readers"
            )
            or visibility.get("policy_version") != self.POLICY_VERSION
        ):
            raise SnapshotError("Published Head 与 Visibility / Dependency Manifest 不一致。", "HEAD_CORRUPT", 503)
        if visibility_mode == "kb_readers":
            with self.run_store._connection() as connection:
                self._validate_kb_readers_release(
                    connection,
                    dict(release_row),
                    row["current_snapshot_id"],
                    row["current_visibility_manifest_id"],
                )
        return {
            **dict(row),
            "current_release": dict(release_row),
            "visibility_manifest": visibility,
            "dependency_manifest": dependency,
        }

    def _read_artifact_json(self, relative_path: str) -> dict:
        candidate = self.workspace_root / Path(relative_path)
        try:
            self._assert_safe_artifact_path(self.artifact_root, expect_directory=True)
            self._assert_safe_artifact_path(candidate, expect_directory=False)
            resolved = candidate.resolve(strict=True)
            if not resolved.is_relative_to(self.artifact_root.resolve(strict=True)):
                raise SnapshotError("Manifest 路径超出 Artifact Store。", "ARTIFACT_PATH_UNSAFE", 503)
            value = json.loads(resolved.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError("Manifest root must be an object")
            return value
        except SnapshotError:
            raise
        except (OSError, ValueError, json.JSONDecodeError) as error:
            raise SnapshotError("无法读取 Artifact Manifest。", "ARTIFACT_CORRUPT", 503) from error

    def wiki_relative_path(self, knowledge_base_id: str, snapshot_id: str) -> str:
        paths = self._artifact_paths(knowledge_base_id, snapshot_id)
        wiki = paths["snapshot"] / "wiki"
        self._assert_safe_artifact_path(self.artifact_root, expect_directory=True)
        self._assert_safe_artifact_path(wiki, expect_directory=True)
        return wiki.relative_to(self.workspace_root).as_posix()
