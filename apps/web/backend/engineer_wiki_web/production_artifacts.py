from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from .markdown_footnotes import footnote_definitions
from .models import KnowledgeBase
from .deepquery_snapshot import RawSnapshotError, build_raw_catalog, cleanup_raw_snapshot
from .snapshot_service import SnapshotError, SnapshotService, _json_digest
from .run_store import RunStore, _timestamp


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _sha256(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _source_catalog_digest(source_catalog) -> str:
    files = [
        {
            "path": item.path,
            "size": item.size,
            "blob_sha": item.blob_sha,
            "sha256": item.sha256,
            "repository_prefix": item.repository_prefix,
        }
        for _, item in sorted(source_catalog.files.items())
    ]
    payload = {
        "source_id": source_catalog.source_id,
        "adapter": source_catalog.adapter,
        "revision": source_catalog.revision,
        "files": files,
        "repositories": [
            {
                "path": item.prefix,
                "revision": item.revision,
                "object_format": item.object_format,
            }
            for item in sorted(
                source_catalog.git_repositories.values(),
                key=lambda item: (item.prefix.count("/"), item.prefix),
            )
        ],
    }
    return _sha256(_canonical(payload))


def _read_snapshot_manifest(service: SnapshotService, knowledge_base_id: str, snapshot_id: str) -> dict:
    paths = service._artifact_paths(knowledge_base_id, snapshot_id)
    service._assert_safe_artifact_path(paths["snapshot"], expect_directory=True)
    manifest_path = paths["snapshot"] / "manifest.json"
    relative = manifest_path.relative_to(service.workspace_root).as_posix()
    manifest = service._read_artifact_json(relative)
    if manifest.get("snapshot_id") != snapshot_id or manifest.get("snapshot_scheme") != "wiki-inventory-v1":
        raise SnapshotError("Snapshot Manifest 与请求的内容版本不匹配。", "ARTIFACT_CORRUPT", 503)
    _, actual_inventory, actual_snapshot, _, actual_bytes = service._inventory(paths["snapshot"] / "wiki")
    actual_files = [
        {
            "path": relative,
            "size": source.stat().st_size,
            "sha256": digest,
        }
        for relative, (source, digest) in sorted(actual_inventory.items())
    ]
    if (
        actual_snapshot != snapshot_id
        or manifest.get("files") != actual_files
        or manifest.get("file_count") != len(actual_files)
        or manifest.get("total_bytes") != actual_bytes
    ):
        raise SnapshotError("Artifact Store Snapshot 内容摘要或文件清单不匹配。", "ARTIFACT_CORRUPT", 503)
    return manifest


def _evidence_for_file(path: Path) -> list[dict]:
    """Read complete Evidence metadata from Markdown footnote definitions."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return []
    definitions, _ = footnote_definitions(lines)

    result = []
    allowed = {"source", "revision", "locator", "kind", "file_sha256", "parser_version"}
    for body in definitions.values():
        if not re.search(r"\b(?:source|revision|locator)\s*=", body):
            continue
        fields: dict[str, str] = {}
        valid = True
        for part in body.split(";"):
            if not part.strip():
                continue
            match = re.fullmatch(r"\s*([a-z_][a-z_0-9]*)\s*=\s*(.*?)\s*", part)
            if not match:
                valid = False
                break
            key, value = match.groups()
            if key not in allowed or key in fields or not value:
                valid = False
                break
            fields[key] = value
        if not valid or not {"source", "revision", "locator"} <= fields.keys():
            continue
        item = {
            "source_id": fields["source"],
            "revision_id": fields["revision"],
            "locator": fields["locator"],
        }
        for field in ("kind", "file_sha256", "parser_version"):
            if field in fields:
                item[field] = fields[field]
        result.append(item)
    return sorted(
        result,
        key=lambda item: (
            item["source_id"], item["revision_id"], item["locator"],
            item.get("file_sha256", ""), item.get("parser_version", ""), item.get("kind", ""),
        ),
    )


def _catalog_failure_code(error: Exception) -> str:
    cause = error.__cause__
    if isinstance(cause, (TimeoutError, subprocess.TimeoutExpired)):
        return "RETRYABLE_ERROR"
    if isinstance(cause, PermissionError) or isinstance(error, PermissionError):
        return "RAW_ACCESS_DENIED"
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        return "RETRYABLE_ERROR"
    if isinstance(error, FileNotFoundError):
        return "REVISION_UNAVAILABLE"
    if isinstance(error, RawSnapshotError):
        message = str(error)
        if any(token in message for token in ("符号链接", "挂载点", "路径不安全", "路径超出", "不允许跨越")):
            return "RAW_ACCESS_DENIED"
        if any(token in message for token in ("摘要校验失败", "SHA-256 与固定索引不一致", "Blob 对象摘要校验失败")):
            return "CONTRADICTED"
        if isinstance(cause, subprocess.SubprocessError):
            return "RETRYABLE_ERROR"
        return "REVISION_UNAVAILABLE"
    if isinstance(error, OSError):
        return "RETRYABLE_ERROR"
    return "REVISION_UNAVAILABLE"


def _catalog_digest_for_revision(
    service: SnapshotService,
    knowledge_base: KnowledgeBase,
    raw_catalog,
    source_config,
    source_id: str,
    revision_id: str,
    checkpoint: Callable[[], None] | None,
) -> tuple[str | None, str | None]:
    current = raw_catalog.sources.get(source_id)
    if current is not None and current.revision == revision_id:
        return _source_catalog_digest(current), None
    # Filesystem revisions are inventory digests, not retained content archives.
    # They can only be reopened while the live source still matches exactly.
    if source_config is None:
        return None, "RAW_ACCESS_DENIED"
    if source_config.adapter != "git":
        return None, "REVISION_UNAVAILABLE"
    workspace_root = getattr(service, "workspace_root", None)
    if workspace_root is None:
        return None, "REVISION_UNAVAILABLE"
    temporary_root = Path(tempfile.mkdtemp(prefix="engineer-wiki-evidence-catalog-"))
    catalog = None
    try:
        single_source_kb = knowledge_base.model_copy(update={"raw_sources": [source_config]})
        catalog = build_raw_catalog(
            single_source_kb,
            workspace_root,
            temporary_root / "catalog",
            checkpoint=checkpoint,
            revision_overrides={source_id: revision_id},
        )
        historical = catalog.sources.get(source_id)
        if historical is None or historical.revision != revision_id:
            return None, "REVISION_UNAVAILABLE"
        return _source_catalog_digest(historical), None
    except (RawSnapshotError, OSError) as error:
        return None, _catalog_failure_code(error)
    finally:
        if catalog is not None:
            try:
                cleanup_raw_snapshot(catalog.root)
            except Exception:
                pass
        shutil.rmtree(temporary_root, ignore_errors=True)


def _merge_base_dependency_items(items: list[dict]) -> dict:
    """Conservatively merge dependency bindings from multiple Base ancestors."""
    raw_source_ids = sorted({
        source_id
        for item in items
        for source_id in item.get("raw_source_ids", [])
    })
    evidence_refs = [
        ref
        for item in items
        for ref in item.get("evidence_refs", [])
        if isinstance(ref, dict)
    ]
    revision_refs = [
        ref
        for item in items
        for ref in item.get("revision_refs", [])
        if isinstance(ref, dict)
    ]
    classifications = [item.get("classification") for item in items]
    if "unknown" in classifications or any(
        value not in {"raw_derived", "declared_non_raw"} for value in classifications
    ):
        classification = "unknown"
    elif "raw_derived" in classifications or raw_source_ids:
        classification = "raw_derived"
    elif classifications and all(value == "declared_non_raw" for value in classifications):
        classification = "declared_non_raw"
    else:
        classification = "unknown"
    return {
        "classification": classification,
        "raw_source_ids": raw_source_ids,
        "evidence_refs": evidence_refs,
        "revision_refs": revision_refs,
    }


def build_candidate_manifests(
    service: SnapshotService,
    knowledge_base: KnowledgeBase,
    base_dependency: dict,
    base_snapshot_manifest: dict,
    candidate_inventory: dict,
    candidate_snapshot_id: str,
    raw_catalog,
    *,
    file_classifications: dict[str, list[str]] | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> tuple[dict, dict, str]:
    """Build conservative dependency / visibility manifests.

    Existing same-path content keeps its full Raw dependency. Unique byte-identical
    moves inherit the original dependency. Ambiguous, modified non-Raw, and new
    unreferenced files are quarantined rather than implicitly declassified.
    """
    configured = {item.id: item for item in knowledge_base.raw_sources}
    file_classifications = file_classifications or {}
    unknown_classification_paths = set(file_classifications) - set(candidate_inventory)
    if unknown_classification_paths:
        raise SnapshotError(
            "文件分类引用了不在当前 Wiki 清单中的路径：" + ", ".join(sorted(unknown_classification_paths)[:5]),
            "CANDIDATE_CLASSIFICATION_INVALID",
            422,
        )
    base_dependencies = {
        item["path"]: item for item in base_dependency.get("path_dependencies", [])
        if isinstance(item, dict) and isinstance(item.get("path"), str)
    }
    base_files = {
        item["path"]: item for item in base_snapshot_manifest.get("files", [])
        if isinstance(item, dict) and isinstance(item.get("path"), str)
    }
    base_by_digest: dict[str, list[str]] = {}
    for path, item in base_files.items():
        digest = item.get("sha256")
        if isinstance(digest, str):
            base_by_digest.setdefault(digest, []).append(path)

    path_dependencies = []
    file_lineage = []
    all_dependencies: set[str] = set()
    all_evidence: dict[tuple[str, str, str], dict] = {}
    catalog_digest_cache: dict[tuple[str, str], tuple[str | None, str | None]] = {}
    counts = {"raw_derived": 0, "declared_non_raw": 0, "unknown": 0}
    base_wiki_root = None
    base_evidence_cache: dict[str, list[dict]] = {}
    try:
        base_snapshot_id = base_dependency.get("snapshot_id")
        if base_snapshot_id and hasattr(service, "_artifact_paths"):
            base_paths = service._artifact_paths(
                knowledge_base.knowledge_base_id, base_snapshot_id
            )
            service._assert_safe_artifact_path(base_paths["snapshot"], expect_directory=True)
            base_wiki_root = base_paths["snapshot"] / "wiki"
            service._assert_safe_artifact_path(base_wiki_root, expect_directory=True)
    except (AttributeError, KeyError, OSError, SnapshotError):
        base_wiki_root = None

    def base_evidence_for(base_path: str) -> list[dict]:
        if base_path not in base_evidence_cache:
            if base_wiki_root is None:
                base_evidence_cache[base_path] = []
            else:
                source_path = base_wiki_root.joinpath(*PurePosixPath(base_path).parts)
                try:
                    service._assert_safe_artifact_path(source_path, expect_directory=False)
                except (AttributeError, OSError, SnapshotError):
                    base_evidence_cache[base_path] = []
                else:
                    base_evidence_cache[base_path] = (
                        _evidence_for_file(source_path)
                        if source_path.is_file() and source_path.suffix.lower() == ".md"
                        else []
                    )
        return base_evidence_cache[base_path]

    for relative, (_, digest) in sorted(candidate_inventory.items()):
        same_path = base_dependencies.get(relative)
        base_file = base_files.get(relative)
        lineage_path = relative if same_path is not None else None
        lineage_paths = [relative] if same_path is not None else []
        relation = None
        inherited = same_path
        if same_path is not None:
            relation = (
                "same_path_unchanged"
                if base_file and base_file.get("sha256") == digest
                else "same_path_modified"
            )
        else:
            matches = base_by_digest.get(digest, [])
            if len(matches) == 1:
                lineage_path = matches[0]
                lineage_paths = [lineage_path]
                inherited = base_dependencies.get(lineage_path)
                relation = "copied" if lineage_path in candidate_inventory else "moved"
            elif len(matches) > 1:
                lineage_paths = list(matches)
                inherited_items = [base_dependencies.get(item) for item in matches]
                inherited_items = [item for item in inherited_items if item]
                relation = "merged"
                if inherited_items:
                    inherited = _merge_base_dependency_items(inherited_items)

        evidence_refs = _evidence_for_file(candidate_inventory[relative][0]) if relative.lower().endswith(".md") else []
        if same_path is None and lineage_path is None and evidence_refs:
            candidate_evidence_keys = {
                (item.get("source_id"), item.get("revision_id"), item.get("locator"))
                for item in evidence_refs
            }
            evidence_matches = []
            for base_path, base_item in base_dependencies.items():
                base_evidence_keys = {
                    (item.get("source_id"), item.get("revision_id"), item.get("locator"))
                    for item in base_item.get("evidence_refs", [])
                }
                if candidate_evidence_keys.intersection(base_evidence_keys):
                    evidence_matches.append(base_path)
            if len(evidence_matches) == 1:
                lineage_path = evidence_matches[0]
                lineage_paths = [lineage_path]
                inherited = base_dependencies.get(lineage_path)
                relation = "copied" if lineage_path in candidate_inventory else "moved"
            elif len(evidence_matches) > 1:
                # A merged page must inherit the union of every Base lineage it cites.
                lineage_paths = sorted(evidence_matches)
                inherited = _merge_base_dependency_items([
                    base_dependencies[path] for path in lineage_paths
                ])
                relation = "merged"
        declared_sources = file_classifications.get(relative)
        if declared_sources is not None:
            if len(declared_sources) != len(set(declared_sources)):
                raise SnapshotError(
                    f"文件分类包含重复 Raw Source：{relative}",
                    "CANDIDATE_CLASSIFICATION_INVALID",
                    422,
                )
            invalid_declared_sources = set(declared_sources) - set(configured)
            if invalid_declared_sources:
                raise SnapshotError(
                    f"文件分类引用了未配置的 Raw Source：{relative}",
                    "CANDIDATE_CLASSIFICATION_INVALID",
                    422,
                )
        inherited_evidence = list((inherited or {}).get("evidence_refs", []))
        base_evidence_by_key = {}
        for base_path in lineage_paths:
            for item in base_evidence_for(base_path):
                key = (item.get("source_id"), item.get("revision_id"), item.get("locator"))
                if all(isinstance(value, str) and value for value in key):
                    base_evidence_by_key[key] = item
        enriched_inherited = []
        for item in inherited_evidence:
            if not isinstance(item, dict):
                continue
            key = (item.get("source_id"), item.get("revision_id"), item.get("locator"))
            enriched_inherited.append({**item, **base_evidence_by_key.get(key, {})})
        inherited_keys = {
            (item.get("source_id"), item.get("revision_id"), item.get("locator"))
            for item in enriched_inherited
        }
        enriched_inherited.extend(
            item for key, item in base_evidence_by_key.items() if key not in inherited_keys
        )
        merged_evidence: dict[tuple[str, str, str], dict] = {}
        metadata_conflicts = []
        for item in enriched_inherited + evidence_refs:
            if not isinstance(item, dict):
                continue
            key = (item.get("source_id"), item.get("revision_id"), item.get("locator"))
            if not all(isinstance(value, str) and value for value in key):
                continue
            previous = merged_evidence.get(key)
            if previous is None:
                merged_evidence[key] = dict(item)
                continue
            for field in ("file_sha256", "parser_version", "kind"):
                old_value = previous.get(field)
                new_value = item.get(field)
                if old_value and new_value and old_value != new_value:
                    metadata_conflicts.append({
                        "source_id": key[0], "revision_id": key[1],
                        "locator": key[2], "field": field,
                    })
                elif not old_value and new_value:
                    previous[field] = new_value
        evidence_list = [merged_evidence[key] for key in sorted(merged_evidence)]
        if declared_sources is not None:
            evidence_sources = {item["source_id"] for item in evidence_list}
            if set(declared_sources) - evidence_sources:
                raise SnapshotError(
                    f"Raw Source 声明必须由该页面的 Evidence 支持：{relative}",
                    "CANDIDATE_CLASSIFICATION_INVALID",
                    422,
                )
        dependencies = set((inherited or {}).get("raw_source_ids", []))
        dependencies.update(item["source_id"] for item in evidence_list)
        if declared_sources is not None:
            dependencies.update(declared_sources)
        invalid_sources = dependencies - set(configured)

        previous_classification = (inherited or {}).get("classification")
        if invalid_sources or previous_classification == "unknown":
            classification = "unknown"
        elif previous_classification == "raw_derived" or evidence_list or dependencies:
            classification = "raw_derived"
        elif relative in file_classifications:
            # An explicit empty declaration is a declassification assertion. The API
            # requires kb.declassify before accepting it when Raw Sources exist.
            classification = "declared_non_raw"
        elif previous_classification == "declared_non_raw" and relation in {
            "same_path_unchanged", "copied", "moved", "merged",
        }:
            classification = "declared_non_raw"
        else:
            classification = "unknown"

        all_dependencies.update(dependencies)
        counts[classification] += 1
        revision_refs = sorted({
            (item["source_id"], item["revision_id"])
            for item in evidence_list
        })
        for source_id, revision_id in revision_refs:
            source_config = configured.get(source_id)
            cache_key = (source_id, revision_id)
            if cache_key not in catalog_digest_cache:
                catalog_digest_cache[cache_key] = _catalog_digest_for_revision(
                    service, knowledge_base, raw_catalog, source_config,
                    source_id, revision_id, checkpoint,
                )
            catalog_digest, catalog_failure_code = catalog_digest_cache[cache_key]
            key = (source_id, source_config.adapter if source_config else "unknown", revision_id)
            record = {
                "source_id": source_id,
                "adapter": source_config.adapter if source_config else "unknown",
                "revision": revision_id,
                "catalog_manifest_sha256": catalog_digest,
            }
            if catalog_failure_code is not None:
                record["catalog_failure_code"] = catalog_failure_code
            previous = all_evidence.get(key)
            if previous is not None and previous["catalog_manifest_sha256"] != catalog_digest:
                record["catalog_manifest_sha256"] = None
                record["catalog_failure_code"] = "CONTRADICTED"
            all_evidence[key] = record

        path_dependencies.append({
            "path": relative,
            "classification": classification,
            "raw_source_ids": sorted(dependencies),
            "evidence_source_ids": sorted({item["source_id"] for item in evidence_list}),
            "evidence_refs": evidence_list,
            "revision_refs": [
                {"source_id": source_id, "revision_id": revision_id}
                for source_id, revision_id in revision_refs
            ],
            "evidence_metadata_conflicts": metadata_conflicts,
        })
        if relation:
            lineage_ancestors = sorted(set(
                lineage_paths or ([lineage_path] if lineage_path else [])
            ))
            for base_path in lineage_ancestors:
                file_lineage.append({
                    "path": relative,
                    "base_snapshot_id": base_dependency.get("snapshot_id"),
                    "base_path": base_path,
                    "relation": relation,
                })

    evidence_payload = [
        all_evidence[key]
        for key in sorted(all_evidence)
    ]
    evidence_set_id = _sha256(_canonical(evidence_payload))
    classification_status = "unclassified" if counts["unknown"] else "complete"
    visibility_mode = (
        "quarantined" if classification_status == "unclassified"
        else "source_intersection" if all_dependencies
        else "kb_readers"
    )
    dependency_payload = {
        "manifest_version": 1,
        "snapshot_id": candidate_snapshot_id,
        "path_dependencies": path_dependencies,
        "candidate_evidence_revision_set": evidence_payload,
        "unknown_paths": [
            item["path"] for item in path_dependencies
            if item["classification"] == "unknown"
        ],
        "revision_set": [
            {"source_id": source_id, "revision_id": revision_id}
            for source_id, revision_id in sorted({
                (item["source_id"], item["revision"])
                for item in evidence_payload
            })
        ],
        "source_config_digests": {
            source_id: service._raw_source_config_digest(configured[source_id])
            for source_id in sorted(all_dependencies)
            if source_id in configured
        },
        "file_lineage": file_lineage,
        "dependency_reduction_approval_ids": [],
        "candidate_evidence_revision_set_id": evidence_set_id,
        "raw_source_ids": sorted(all_dependencies),
        "classification_status": classification_status,
        "counts": counts,
    }
    dependency_id = _json_digest(dependency_payload)
    dependency_manifest = {
        **dependency_payload,
        "dependency_manifest_id": dependency_id,
    }
    visibility_payload = {
        "manifest_version": 1,
        "visibility_mode": visibility_mode,
        "classification_status": classification_status,
        "target_scope": (
            "quarantined" if visibility_mode == "quarantined"
            else "kb_readers_with_all_raw_grants" if visibility_mode == "source_intersection"
            else "all_kb_readers"
        ),
        "policy_version": service.POLICY_VERSION,
        "dependency_manifest_id": dependency_id,
        "snapshot_id": candidate_snapshot_id,
    }
    visibility_id = _json_digest(visibility_payload)
    visibility_manifest = {
        **visibility_payload,
        "visibility_manifest_id": visibility_id,
    }
    return dependency_manifest, visibility_manifest, evidence_set_id




def find_dependency_reductions(
    base_dependency: dict,
    candidate_dependency: dict,
) -> list[str]:
    """Return Base paths whose Raw dependencies are not retained by their descendants.

    A content-identical rename or copy is represented by Candidate file_lineage.
    Checking only equal path names would incorrectly treat a moved Raw-derived page
    as a dependency reduction, even though its restrictions follow the content.
    """
    base_paths = {
        item["path"]: set(item.get("raw_source_ids", []))
        for item in base_dependency.get("path_dependencies", [])
        if item.get("raw_source_ids")
    }
    candidate_paths = {
        item["path"]: set(item.get("raw_source_ids", []))
        for item in candidate_dependency.get("path_dependencies", [])
    }
    lineage_by_base: dict[str, set[str]] = {}
    for item in candidate_dependency.get("file_lineage", []):
        base_path = item.get("base_path")
        candidate_path = item.get("path")
        if isinstance(base_path, str) and isinstance(candidate_path, str):
            lineage_by_base.setdefault(base_path, set()).add(candidate_path)

    reductions = []
    for base_path, required_sources in base_paths.items():
        descendants = lineage_by_base.get(base_path)
        if not descendants:
            # Older Candidate manifests may not carry file_lineage. Keep the
            # conservative same-path behavior for those records.
            descendants = {base_path} if base_path in candidate_paths else set()
        if not descendants or not all(
            required_sources.issubset(candidate_paths.get(path, set()))
            for path in descendants
        ):
            reductions.append(base_path)
    return sorted(reductions)

def freeze_candidate_snapshot(
    service: SnapshotService,
    run_store: RunStore,
    knowledge_base: KnowledgeBase,
    actor_id: str,
    base_release_sequence: int,
    candidate_wiki: Path,
    candidate_id: str,
    base_dependency: dict,
    base_snapshot_manifest: dict,
    raw_catalog,
    *,
    file_classifications: dict[str, list[str]] | None = None,
    base_visibility_manifest: dict | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> dict:
    if checkpoint is not None:
        checkpoint()
    _, inventory, snapshot_id, _, total_bytes = service._inventory(candidate_wiki)
    if not any(path.lower().endswith(".md") for path in inventory):
        raise SnapshotError("候选 Wiki 至少需要一个 Markdown 页面。", "CANDIDATE_EMPTY_WIKI", 422)
    dependency_manifest, visibility_manifest, evidence_set_id = build_candidate_manifests(
        service, knowledge_base, base_dependency, base_snapshot_manifest,
        inventory, snapshot_id, raw_catalog,
        file_classifications=file_classifications,
        checkpoint=checkpoint,
    )
    dependency_id = dependency_manifest["dependency_manifest_id"]
    visibility_id = visibility_manifest["visibility_manifest_id"]
    if snapshot_id == base_dependency.get("snapshot_id") and (
        base_visibility_manifest is None
        or (
            dependency_id == base_dependency.get("dependency_manifest_id")
            and visibility_id == base_visibility_manifest.get("visibility_manifest_id")
        )
    ):
        raise SnapshotError(
            "Candidate 的 Snapshot、Dependency 和 Visibility 均与当前 Published Head 相同，无需创建新 Release。",
            "CANDIDATE_NO_CHANGES",
            422,
        )
    paths = service._artifact_paths(knowledge_base.knowledge_base_id, snapshot_id)
    for directory in (
        paths["snapshot"].parent,
        paths["dependency_dir"],
        paths["visibility_dir"],
        paths["kb_root"] / "candidates" / candidate_id / "reports",
    ):
        service._ensure_directory(directory)

    staging_parent = service._ensure_directory(service.artifact_root / ".staging")
    staging_root = staging_parent / ("candidate-" + uuid.uuid4().hex)
    staging_root.mkdir()
    try:
        staged_snapshot = staging_root / "snapshot"
        staged_wiki = staged_snapshot / "wiki"
        staged_wiki.mkdir(parents=True)
        files = []
        for relative, (source, expected_digest) in sorted(inventory.items()):
            if checkpoint is not None:
                checkpoint()
            digest, size = service._copy_verified(
                source,
                staged_wiki.joinpath(*PurePosixPath(relative).parts),
                expected_digest,
                checkpoint=checkpoint,
            )
            files.append({"path": relative, "size": size, "sha256": digest})

        if checkpoint is not None:
            checkpoint()
        _, _, source_after, _, _ = service._inventory(candidate_wiki)
        _, _, copied_snapshot, _, copied_bytes = service._inventory(staged_wiki)
        if source_after != snapshot_id or copied_snapshot != snapshot_id or copied_bytes != total_bytes:
            raise SnapshotError(
                "候选 Wiki 在冻结期间发生变化，拒绝创建 Candidate。",
                "CANDIDATE_SOURCE_CHANGED",
                409,
            )
        snapshot_manifest = {
            "manifest_version": 1,
            "snapshot_scheme": "wiki-inventory-v1",
            "snapshot_id": snapshot_id,
            "file_count": len(files),
            "total_bytes": total_bytes,
            "files": files,
        }
        service._write_json(staged_snapshot / "manifest.json", snapshot_manifest)

        if paths["snapshot"].exists() or paths["snapshot"].is_symlink():
            existing = _read_snapshot_manifest(service, knowledge_base.knowledge_base_id, snapshot_id)
            if (
                existing.get("files") != files
                or existing.get("file_count") != len(files)
                or existing.get("total_bytes") != total_bytes
            ):
                raise SnapshotError("Artifact Store 中存在冲突的 Candidate Snapshot。", "ARTIFACT_CORRUPT", 503)
        else:
            os.replace(staged_snapshot, paths["snapshot"])
            service._make_read_only(paths["snapshot"])

        dependency_path = paths["dependency_dir"] / f"{dependency_id.removeprefix('sha256:')}.json"
        visibility_path = paths["visibility_dir"] / f"{visibility_id.removeprefix('sha256:')}.json"
        for target, manifest, expected_id, id_field in (
            (dependency_path, dependency_manifest, dependency_id, "dependency_manifest_id"),
            (visibility_path, visibility_manifest, visibility_id, "visibility_manifest_id"),
        ):
            if target.exists():
                relative = target.relative_to(service.workspace_root).as_posix()
                existing = service._read_artifact_json(relative)
                if existing != manifest or existing.get(id_field) != expected_id:
                    raise SnapshotError("Candidate Manifest ID 与内容不匹配。", "ARTIFACT_CORRUPT", 503)
            else:
                service._write_json(target, manifest)

        snapshot_relative = (paths["snapshot"] / "manifest.json").relative_to(service.workspace_root).as_posix()
        dependency_relative = dependency_path.relative_to(service.workspace_root).as_posix()
        visibility_relative = visibility_path.relative_to(service.workspace_root).as_posix()
        created_at = _timestamp()
        with run_store._transaction() as connection:
            existing_snapshot = connection.execute(
                "SELECT * FROM snapshots WHERE knowledge_base_id=? AND snapshot_id=?",
                (knowledge_base.knowledge_base_id, snapshot_id),
            ).fetchone()
            if existing_snapshot is None:
                connection.execute(
                    """INSERT INTO snapshots
                       (knowledge_base_id,snapshot_id,snapshot_scheme,manifest_path,
                        file_count,total_bytes,created_by,created_at,source_path)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        knowledge_base.knowledge_base_id, snapshot_id, "wiki-inventory-v1",
                        snapshot_relative, len(files), total_bytes, actor_id, created_at,
                        knowledge_base.path,
                    ),
                )
            elif (
                existing_snapshot["manifest_path"] != snapshot_relative
                or existing_snapshot["file_count"] != len(files)
                or existing_snapshot["total_bytes"] != total_bytes
            ):
                raise SnapshotError("Candidate Snapshot 元数据与现有记录冲突。", "ARTIFACT_CORRUPT", 503)

            connection.execute(
                """INSERT OR IGNORE INTO snapshot_dependency_manifests
                   (dependency_manifest_id,knowledge_base_id,snapshot_id,manifest_path,
                    classification_status,created_by,created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    dependency_id, knowledge_base.knowledge_base_id, snapshot_id,
                    dependency_relative, dependency_manifest["classification_status"],
                    actor_id, created_at,
                ),
            )
            connection.execute(
                """INSERT OR IGNORE INTO snapshot_visibility_manifests
                   (visibility_manifest_id,knowledge_base_id,snapshot_id,
                    dependency_manifest_id,manifest_path,visibility_mode,
                    classification_status,target_scope,policy_version,created_by,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    visibility_id, knowledge_base.knowledge_base_id, snapshot_id,
                    dependency_id, visibility_relative, visibility_manifest["visibility_mode"],
                    visibility_manifest["classification_status"], visibility_manifest["target_scope"],
                    visibility_manifest["policy_version"], actor_id, created_at,
                ),
            )
            dependency_row = connection.execute(
                "SELECT manifest_path,snapshot_id FROM snapshot_dependency_manifests WHERE dependency_manifest_id=?",
                (dependency_id,),
            ).fetchone()
            visibility_row = connection.execute(
                "SELECT manifest_path,snapshot_id,dependency_manifest_id FROM snapshot_visibility_manifests WHERE visibility_manifest_id=?",
                (visibility_id,),
            ).fetchone()
            if (
                dependency_row is None or dependency_row["manifest_path"] != dependency_relative
                or dependency_row["snapshot_id"] != snapshot_id
                or visibility_row is None or visibility_row["manifest_path"] != visibility_relative
                or visibility_row["snapshot_id"] != snapshot_id
                or visibility_row["dependency_manifest_id"] != dependency_id
            ):
                raise SnapshotError("Candidate Manifest 数据库绑定不一致。", "ARTIFACT_CORRUPT", 503)

        return {
            "snapshot_id": snapshot_id,
            "file_count": len(files),
            "total_bytes": total_bytes,
            "manifest": snapshot_manifest,
            "dependency_manifest": dependency_manifest,
            "visibility_manifest": visibility_manifest,
            "candidate_evidence_revision_set_id": evidence_set_id,
            "candidate_wiki": paths["snapshot"] / "wiki",
            "base_release_sequence": base_release_sequence,
            "report_root": paths["kb_root"] / "candidates" / candidate_id / "reports",
        }
    finally:
        if staging_root.exists():
            shutil.rmtree(staging_root, ignore_errors=True)


def write_report(service: SnapshotService, path: Path, report: dict) -> str:
    report_id = report.get("report_id")
    if report_id is None:
        report_id = f"report_{uuid.uuid4().hex}"
        report["report_id"] = report_id
    if not isinstance(report_id, str) or not re.fullmatch(r"report_[0-9a-f]{32}", report_id):
        raise ValueError("Report ID 格式无效")
    report.setdefault("report_version", 1)
    report.setdefault("created_at", _timestamp())
    immutable_path = path.with_name(f"{path.stem}-{report_id}{path.suffix}")
    if immutable_path.exists() or immutable_path.is_symlink():
        raise SnapshotError("Validation Report 已存在，拒绝覆盖不可变报告。", "REPORT_ALREADY_EXISTS", 409)
    service._write_json(immutable_path, report)
    return immutable_path.relative_to(service.workspace_root).as_posix()
