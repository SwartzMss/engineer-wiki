from __future__ import annotations

import difflib
import hashlib
import json
import re
import sqlite3
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

from .authorization import AuthorizationDenied, AuthorizationStore, Principal
from .markdown_footnotes import fenced_line_mask, footnote_definitions
from .publication_models import PublishRequest, ReviewDecisionRequest, RollbackRequest
from .production_artifacts import find_dependency_reductions
from .run_store import IdempotencyConflict, RunNotFound, RunStateConflict, RunStore, _timestamp
from .snapshot_service import SnapshotError, SnapshotService, _json_digest


_REQUIRED_REPORTS = {"lint", "source_verification", "ai_review", "agent_runtime"}
_SHA256 = hashlib.sha256


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _json_value(value: str | None, default):
    if not value:
        return default
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return default
    return parsed


def _finding_id(report_id: str, index: int, finding: dict) -> str:
    payload = {
        "report_id": report_id,
        "index": index,
        "path": finding.get("path"),
        "source_id": finding.get("source_id"),
        "revision": finding.get("revision"),
        "locator": finding.get("locator"),
        "status": finding.get("status"),
        "failure_code": finding.get("failure_code"),
    }
    return "finding_" + _SHA256(_canonical(payload)).hexdigest()


def _ai_finding_id(report_id: str, index: int, finding: dict) -> str:
    payload = {
        "report_id": report_id,
        "index": index,
        "severity": finding.get("severity"),
        "path": finding.get("path"),
        "message": finding.get("message"),
    }
    return "ai_finding_" + _SHA256(_canonical(payload)).hexdigest()


def _report_summary(bundle: dict) -> dict:
    summaries = {}
    for report_type, payload in bundle["reports"].items():
        findings = payload.get("findings", [])
        summaries[report_type] = {
            "report_id": bundle["report_rows"][report_type]["report_id"],
            "status": payload.get("status"),
            "summary": payload.get("summary"),
            "coverage": payload.get("coverage"),
            "finding_count": len(findings) if isinstance(findings, list) else None,
            "outcome": payload.get("outcome"),
            "tool_version": payload.get("tool_version"),
            "report_version": payload.get("report_version"),
            "created_at": payload.get("created_at"),
        }
    return summaries


class PublicationService:
    """Review, immutable Approval, atomic Publish and append-only Rollback."""

    POLICY_VERSION = "review-v1"

    def __init__(
        self,
        run_store: RunStore,
        workspace_root: Path,
        knowledge_base,
    ) -> None:
        self.run_store = run_store
        self.snapshot = SnapshotService(run_store, workspace_root)
        self.knowledge_base = knowledge_base
        self.knowledge_base_id = knowledge_base.knowledge_base_id

    @staticmethod
    def _active_user(connection: sqlite3.Connection, actor: Principal) -> sqlite3.Row:
        row = connection.execute(
            "SELECT user_id,display_name,is_admin,enabled FROM users WHERE user_id=?",
            (actor.user_id,),
        ).fetchone()
        if row is None or not row["enabled"]:
            raise AuthorizationDenied("authenticated")
        return row

    @staticmethod
    def _has_permission(
        connection: sqlite3.Connection,
        actor: Principal,
        knowledge_base_id: str,
        permission: str,
        *,
        is_system_admin: bool,
    ) -> bool:
        if permission == "kb.read" and is_system_admin:
            return True
        roles = connection.execute(
            """SELECT role FROM principal_kb_roles
               WHERE principal_id=? AND knowledge_base_id=?""",
            (actor.principal_id, knowledge_base_id),
        ).fetchall()
        if any(
            permission in AuthorizationStore.ROLE_PERMISSIONS.get(row["role"], frozenset())
            for row in roles
        ):
            return True
        if permission in AuthorizationStore.SPECIAL_PERMISSIONS:
            row = connection.execute(
                """SELECT 1 FROM principal_permissions
                   WHERE principal_id=? AND knowledge_base_id=? AND permission=?
                     AND revoked_at IS NULL""",
                (actor.principal_id, knowledge_base_id, permission),
            ).fetchone()
            return row is not None
        return False

    @classmethod
    def _require_permission(
        cls,
        connection: sqlite3.Connection,
        actor: Principal,
        knowledge_base_id: str,
        permission: str,
        *,
        is_system_admin: bool,
    ) -> None:
        if not cls._has_permission(
            connection, actor, knowledge_base_id, permission,
            is_system_admin=is_system_admin,
        ):
            raise AuthorizationDenied(permission)

    @staticmethod
    def _principal_for_id(
        connection: sqlite3.Connection,
        principal_id: str,
    ) -> tuple[Principal, sqlite3.Row]:
        if not isinstance(principal_id, str) or not principal_id.startswith("principal_"):
            raise RunStateConflict("Approval 的 Principal ID 无效。", "APPROVAL_STALE")
        user_id = "user_" + principal_id.removeprefix("principal_")
        row = connection.execute(
            "SELECT * FROM users WHERE user_id=?",
            (user_id,),
        ).fetchone()
        if row is None or not row["enabled"]:
            raise RunStateConflict("Approval 审核人账号已禁用或不存在。", "APPROVAL_STALE")
        reviewer = Principal.from_user(dict(row))
        if reviewer.principal_id != principal_id:
            raise RunStateConflict("Approval Principal 与本地账号绑定不一致。", "APPROVAL_STALE")
        return reviewer, row

    @staticmethod
    def _has_raw_grant(
        connection: sqlite3.Connection,
        actor: Principal,
        knowledge_base_id: str,
        source_id: str,
    ) -> bool:
        row = connection.execute(
            """SELECT 1 FROM raw_source_grants
               WHERE principal_id=? AND knowledge_base_id=? AND raw_source_id=?
                 AND permission='raw.read' AND revoked_at IS NULL""",
            (actor.principal_id, knowledge_base_id, source_id),
        ).fetchone()
        return row is not None

    def _validate_source_bindings(self, dependency: dict) -> list[str]:
        source_ids = dependency.get("raw_source_ids")
        if not isinstance(source_ids, list) or source_ids != sorted(set(source_ids)):
            raise SnapshotError(
                "Dependency Manifest 的 Raw Source 集合无效。",
                "VISIBILITY_MANIFEST_INVALID",
                503,
            )
        configured = {source.id: source for source in self.knowledge_base.raw_sources}
        digests = dependency.get("source_config_digests")
        if not isinstance(digests, dict) or set(digests) != set(source_ids):
            raise SnapshotError(
                "Dependency Manifest 缺少或多出 Raw Source 配置绑定。",
                "VISIBILITY_MANIFEST_INVALID",
                503,
            )
        for source_id in source_ids:
            source = configured.get(source_id)
            if source is None:
                raise RunStateConflict(
                    "Candidate 引用的 Raw Source 已不在当前 allow-list。",
                    code="RAW_ACCESS_DENIED",
                )
            expected = digests.get(source_id)
            actual = self.snapshot._raw_source_config_digest(source)
            if not isinstance(expected, str) or expected != actual:
                raise RunStateConflict(
                    "Candidate 的 Raw Source 配置与当前配置不一致。",
                    code="RAW_SOURCE_CONFIG_CHANGED",
                )
        return source_ids

    def _require_source_grants(
        self,
        connection: sqlite3.Connection,
        actor: Principal,
        source_ids: list[str],
    ) -> None:
        for source_id in source_ids:
            if not self._has_raw_grant(
                connection, actor, self.knowledge_base_id, source_id,
            ):
                raise AuthorizationDenied("raw.read")

    def _load_snapshot_bundle(
        self,
        snapshot_id: str,
        visibility_manifest_id: str,
        *,
        expected_dependency_manifest_id: str | None = None,
    ) -> dict:
        with self.run_store._connection() as connection:
            snapshot_row = connection.execute(
                """SELECT * FROM snapshots
                   WHERE knowledge_base_id=? AND snapshot_id=?""",
                (self.knowledge_base_id, snapshot_id),
            ).fetchone()
            visibility_row = connection.execute(
                """SELECT * FROM snapshot_visibility_manifests
                   WHERE knowledge_base_id=? AND visibility_manifest_id=?""",
                (self.knowledge_base_id, visibility_manifest_id),
            ).fetchone()
            if snapshot_row is None or visibility_row is None:
                raise SnapshotError(
                    "Snapshot 或 Visibility Manifest 不存在。",
                    "VISIBILITY_MANIFEST_INVALID",
                    503,
                )
            dependency_id = visibility_row["dependency_manifest_id"]
            if expected_dependency_manifest_id is not None and dependency_id != expected_dependency_manifest_id:
                raise SnapshotError(
                    "Visibility Manifest 与 Candidate Dependency Manifest 不匹配。",
                    "VISIBILITY_MANIFEST_INVALID",
                    503,
                )
            dependency_row = connection.execute(
                """SELECT * FROM snapshot_dependency_manifests
                   WHERE knowledge_base_id=? AND dependency_manifest_id=?""",
                (self.knowledge_base_id, dependency_id),
            ).fetchone()
            if dependency_row is None:
                raise SnapshotError(
                    "Dependency Manifest 不存在。",
                    "VISIBILITY_MANIFEST_INVALID",
                    503,
                )
            snapshot_row = dict(snapshot_row)
            dependency_row = dict(dependency_row)
            visibility_row = dict(visibility_row)

        snapshot_manifest = self.snapshot._read_artifact_json(snapshot_row["manifest_path"])
        dependency = self.snapshot._read_artifact_json(dependency_row["manifest_path"])
        visibility = self.snapshot._read_artifact_json(visibility_row["manifest_path"])

        snapshot_root = self.snapshot.workspace_root / Path(snapshot_row["manifest_path"]).parent
        wiki_root = snapshot_root / "wiki"
        self.snapshot._assert_safe_artifact_path(snapshot_root, expect_directory=True)
        self.snapshot._assert_safe_artifact_path(wiki_root, expect_directory=True)
        _, inventory, actual_snapshot_id, _, total_bytes = self.snapshot._inventory(wiki_root)
        actual_files = [
            {
                "path": relative,
                "size": source.stat().st_size,
                "sha256": digest,
            }
            for relative, (source, digest) in sorted(inventory.items())
        ]
        if (
            actual_snapshot_id != snapshot_id
            or snapshot_manifest.get("snapshot_id") != snapshot_id
            or snapshot_manifest.get("snapshot_scheme") != "wiki-inventory-v1"
            or snapshot_manifest.get("files") != actual_files
            or snapshot_manifest.get("file_count") != len(actual_files)
            or snapshot_manifest.get("total_bytes") != total_bytes
            or snapshot_row["file_count"] != len(actual_files)
            or snapshot_row["total_bytes"] != total_bytes
        ):
            raise SnapshotError(
                "不可变 Snapshot 内容与 Manifest 不一致。",
                "CANDIDATE_NOT_FROZEN",
                503,
            )

        dependency_payload = {
            key: value for key, value in dependency.items()
            if key != "dependency_manifest_id"
        }
        visibility_payload = {
            key: value for key, value in visibility.items()
            if key != "visibility_manifest_id"
        }
        dependency_id = dependency_row["dependency_manifest_id"]
        visibility_id = visibility_row["visibility_manifest_id"]
        if (
            dependency.get("dependency_manifest_id") != dependency_id
            or _json_digest(dependency_payload) != dependency_id
            or dependency.get("snapshot_id") != snapshot_id
            or dependency_row["snapshot_id"] != snapshot_id
            or visibility.get("visibility_manifest_id") != visibility_id
            or _json_digest(visibility_payload) != visibility_id
            or visibility.get("snapshot_id") != snapshot_id
            or visibility_row["snapshot_id"] != snapshot_id
            or visibility.get("dependency_manifest_id") != dependency_id
            or visibility_row["dependency_manifest_id"] != dependency_id
            or visibility.get("classification_status") != dependency.get("classification_status")
            or visibility.get("policy_version") != self.snapshot.POLICY_VERSION
        ):
            raise SnapshotError(
                "Dependency / Visibility Manifest 摘要或数据库绑定不一致。",
                "VISIBILITY_MANIFEST_INVALID",
                503,
            )

        if dependency.get("dependency_reduction_approval_ids"):
            raise SnapshotError(
                "Candidate 引用了尚未由 Review Runtime 实现的 Dependency Reduction Approval。",
                "DEPENDENCY_REDUCTION_DENIED",
                409,
            )
        source_ids = dependency.get("raw_source_ids")
        unknown_paths = dependency.get("unknown_paths")
        path_dependencies = dependency.get("path_dependencies")
        evidence_set = dependency.get("candidate_evidence_revision_set")
        evidence_set_id = dependency.get("candidate_evidence_revision_set_id")
        if (
            not isinstance(source_ids, list)
            or any(not isinstance(item, str) or not item for item in source_ids)
            or source_ids != sorted(set(source_ids))
            or not isinstance(unknown_paths, list)
            or any(not isinstance(item, str) or not item for item in unknown_paths)
            or not isinstance(path_dependencies, list)
            or any(
                not isinstance(item, dict)
                or not isinstance(item.get("path"), str)
                or not isinstance(item.get("raw_source_ids", []), list)
                or not isinstance(item.get("evidence_refs", []), list)
                or not isinstance(item.get("revision_refs", []), list)
                or any(not isinstance(source_id, str) or not source_id for source_id in item.get("raw_source_ids", []))
                or item.get("raw_source_ids", []) != sorted(set(item.get("raw_source_ids", [])))
                or item.get("classification") not in {"raw_derived", "declared_non_raw", "unknown"}
                for item in path_dependencies
            )
            or (
                evidence_set is not None
                and (
                    not isinstance(evidence_set, list)
                    or evidence_set_id != _json_digest(evidence_set)
                )
            )
            or (evidence_set is None and evidence_set_id is not None)
        ):
            raise SnapshotError(
                "Dependency Manifest 内容结构或 Evidence Revision Set 无效。",
                "VISIBILITY_MANIFEST_INVALID",
                503,
            )
        union_sources = sorted({
            source_id
            for item in path_dependencies if isinstance(item, dict)
            for source_id in item.get("raw_source_ids", [])
            if isinstance(source_id, str)
        })
        actual_unknown = sorted(
            item.get("path") for item in path_dependencies
            if isinstance(item, dict) and item.get("classification") == "unknown"
            and isinstance(item.get("path"), str)
        )
        if union_sources != source_ids or sorted(unknown_paths) != actual_unknown:
            raise SnapshotError(
                "Dependency Manifest 的路径依赖汇总不一致。",
                "VISIBILITY_MANIFEST_INVALID",
                503,
            )

        mode = visibility.get("visibility_mode")
        expected_scope = {
            "source_intersection": "kb_readers_with_all_raw_grants",
            "kb_readers": "all_kb_readers",
            "quarantined": "quarantined",
        }.get(mode)
        if (
            mode not in {"source_intersection", "kb_readers", "quarantined"}
            or visibility.get("target_scope") != expected_scope
            or (mode == "quarantined") != bool(unknown_paths)
            or (mode == "quarantined") != (dependency.get("classification_status") == "unclassified")
            or (mode == "source_intersection" and not source_ids)
            or (mode == "kb_readers" and source_ids)
        ):
            raise SnapshotError(
                "Visibility Manifest 的发布范围或分类状态不合法。",
                "VISIBILITY_MANIFEST_INVALID",
                503,
            )
        self._validate_source_bindings(dependency)
        return {
            "snapshot_row": snapshot_row,
            "snapshot_manifest": snapshot_manifest,
            "dependency_row": dependency_row,
            "dependency_manifest": dependency,
            "visibility_row": visibility_row,
            "visibility_manifest": visibility,
            "wiki_root": wiki_root,
        }

    def _candidate_context(self, candidate_id: str) -> dict:
        with self.run_store._connection() as connection:
            row = connection.execute(
                """SELECT c.*,j.owner_id,j.knowledge_base_id,j.operation
                   FROM candidates c JOIN production_jobs j ON j.job_id=c.job_id
                   WHERE c.candidate_id=? AND j.knowledge_base_id=?""",
                (candidate_id, self.knowledge_base_id),
            ).fetchone()
            if row is None:
                raise RunNotFound("Candidate 不存在")
            reports = connection.execute(
                """SELECT report_id,report_type,status,agent_load_state,report_path,created_at
                   FROM validation_reports WHERE candidate_id=? ORDER BY report_type""",
                (candidate_id,),
            ).fetchall()
        return {**dict(row), "reports": [dict(item) for item in reports]}

    def _load_access_manifest(
        self,
        snapshot_id: str,
        visibility_manifest_id: str,
        *,
        expected_dependency_manifest_id: str | None = None,
    ) -> dict:
        with self.run_store._connection() as connection:
            snapshot_row = connection.execute(
                "SELECT * FROM snapshots WHERE knowledge_base_id=? AND snapshot_id=?",
                (self.knowledge_base_id, snapshot_id),
            ).fetchone()
            visibility_row = connection.execute(
                """SELECT * FROM snapshot_visibility_manifests
                   WHERE knowledge_base_id=? AND visibility_manifest_id=?""",
                (self.knowledge_base_id, visibility_manifest_id),
            ).fetchone()
            if visibility_row is None:
                raise SnapshotError("Visibility Manifest 不存在。", "VISIBILITY_MANIFEST_INVALID", 503)
            dependency_id = visibility_row["dependency_manifest_id"]
            dependency_row = connection.execute(
                """SELECT * FROM snapshot_dependency_manifests
                   WHERE knowledge_base_id=? AND dependency_manifest_id=?""",
                (self.knowledge_base_id, dependency_id),
            ).fetchone()
        if snapshot_row is None or dependency_row is None:
            raise SnapshotError("Snapshot 或 Dependency Manifest 不存在。", "VISIBILITY_MANIFEST_INVALID", 503)
        if (
            visibility_row["snapshot_id"] != snapshot_id
            or dependency_row["snapshot_id"] != snapshot_id
            or (expected_dependency_manifest_id is not None and dependency_id != expected_dependency_manifest_id)
        ):
            raise SnapshotError("Snapshot / Dependency / Visibility 绑定不一致。", "VISIBILITY_MANIFEST_INVALID", 503)
        dependency = self.snapshot._read_artifact_json(dependency_row["manifest_path"])
        visibility = self.snapshot._read_artifact_json(visibility_row["manifest_path"])
        dependency_payload = {
            key: value for key, value in dependency.items() if key != "dependency_manifest_id"
        }
        visibility_payload = {
            key: value for key, value in visibility.items() if key != "visibility_manifest_id"
        }
        if (
            dependency.get("dependency_manifest_id") != dependency_id
            or _json_digest(dependency_payload) != dependency_id
            or visibility.get("visibility_manifest_id") != visibility_manifest_id
            or _json_digest(visibility_payload) != visibility_manifest_id
            or dependency.get("snapshot_id") != snapshot_id
            or visibility.get("snapshot_id") != snapshot_id
            or visibility.get("dependency_manifest_id") != dependency_id
            or visibility_row["visibility_mode"] != visibility.get("visibility_mode")
        ):
            raise SnapshotError("Dependency / Visibility Manifest 摘要校验失败。", "VISIBILITY_MANIFEST_INVALID", 503)
        self._validate_source_bindings(dependency)
        source_ids = dependency.get("raw_source_ids")
        mode = visibility.get("visibility_mode")
        if (
            not isinstance(source_ids, list)
            or any(not isinstance(item, str) or not item for item in source_ids)
            or source_ids != sorted(set(source_ids))
            or (mode == "source_intersection" and not source_ids)
            or (mode == "kb_readers" and source_ids)
            or mode not in {"source_intersection", "kb_readers", "quarantined"}
        ):
            raise SnapshotError("Visibility Manifest 的 Source 绑定无效。", "VISIBILITY_MANIFEST_INVALID", 503)
        return {
            "snapshot_row": dict(snapshot_row),
            "dependency_row": dict(dependency_row),
            "visibility_row": dict(visibility_row),
            "dependency": dependency,
            "visibility": visibility,
        }

    def _preflight_candidate_access(
        self,
        candidate_id: str,
        actor: Principal,
        *,
        require_reviewer: bool = False,
    ) -> dict:
        candidate = self._candidate_context(candidate_id)
        with self.run_store._connection() as connection:
            user = self._active_user(connection, actor)
            is_admin = bool(user["is_admin"])
            reviewer = self._has_permission(
                connection, actor, self.knowledge_base_id, "kb.review",
                is_system_admin=is_admin,
            )
            owner_producer = (
                candidate["owner_id"] == actor.principal_id
                and self._has_permission(
                    connection, actor, self.knowledge_base_id, "kb.produce",
                    is_system_admin=is_admin,
                )
            )
            if (require_reviewer and not reviewer) or (not require_reviewer and not (reviewer or owner_producer)):
                raise AuthorizationDenied("kb.review" if require_reviewer else "candidate.read")
            base_release = connection.execute(
                """SELECT * FROM release_events
                   WHERE knowledge_base_id=? AND sequence=? AND to_snapshot_id=?""",
                (
                    self.knowledge_base_id,
                    candidate["base_release_sequence"],
                    candidate["base_snapshot_id"],
                ),
            ).fetchone()
            if base_release is None:
                raise RunStateConflict(
                    "Candidate Base Release 不存在或与冻结基线不一致。",
                    "APPROVAL_STALE",
                )
            base_access = self._load_access_manifest(
                candidate["base_snapshot_id"],
                base_release["target_visibility_manifest_id"],
            )
            candidate_access = self._load_access_manifest(
                candidate["candidate_snapshot_id"],
                candidate["visibility_manifest_id"],
                expected_dependency_manifest_id=candidate["dependency_manifest_id"],
            )
            for access in (base_access, candidate_access):
                mode = access["visibility"]["visibility_mode"]
                if mode == "quarantined":
                    raise RunStateConflict("隔离 Snapshot 不允许读取 Candidate Diff。", "KB_QUARANTINED")
                if mode == "source_intersection":
                    self._require_source_grants(
                        connection, actor, access["dependency"].get("raw_source_ids", []),
                    )
        return candidate

    def _load_candidate_bundle(self, candidate_id: str) -> dict:
        candidate = self._candidate_context(candidate_id)
        with self.run_store._connection() as connection:
            base_release = connection.execute(
                """SELECT * FROM release_events
                   WHERE knowledge_base_id=? AND sequence=? AND to_snapshot_id=?""",
                (
                    self.knowledge_base_id,
                    candidate["base_release_sequence"],
                    candidate["base_snapshot_id"],
                ),
            ).fetchone()
        if base_release is None:
            raise RunStateConflict(
                "Candidate Base Release 不存在或与冻结基线不一致。",
                "APPROVAL_STALE",
            )
        base_artifact_bundle = self._load_snapshot_bundle(
            candidate["base_snapshot_id"],
            base_release["target_visibility_manifest_id"],
        )
        if base_artifact_bundle["visibility_manifest"].get("visibility_mode") == "quarantined":
            raise RunStateConflict("隔离状态的 Base Snapshot 不允许进入 Review。", "KB_QUARANTINED")
        artifact_bundle = self._load_snapshot_bundle(
            candidate["candidate_snapshot_id"],
            candidate["visibility_manifest_id"],
            expected_dependency_manifest_id=candidate["dependency_manifest_id"],
        )
        base_dependency = base_artifact_bundle["dependency_manifest"]
        candidate_dependency = artifact_bundle["dependency_manifest"]
        base_raw_ids = set(base_dependency.get("raw_source_ids", []))
        candidate_raw_ids = set(candidate_dependency.get("raw_source_ids", []))
        path_reductions = find_dependency_reductions(
            base_dependency, candidate_dependency,
        )
        if base_raw_ids - candidate_raw_ids or path_reductions:
            raise SnapshotError(
                "Candidate 试图删除或缩小 Base 页面 Raw 依赖范围，但尚无可验证的逐项 Dependency Reduction Approval。",
                "DEPENDENCY_REDUCTION_DENIED",
                409,
            )
        if (
            candidate["candidate_evidence_revision_set_id"]
            != artifact_bundle["dependency_manifest"].get("candidate_evidence_revision_set_id")
        ):
            raise SnapshotError(
                "Candidate Evidence Revision Set 与 Dependency Manifest 不一致。",
                "CANDIDATE_NOT_FROZEN",
                503,
            )

        report_rows = {item["report_type"]: item for item in candidate["reports"]}
        if set(report_rows) != _REQUIRED_REPORTS:
            raise RunStateConflict(
                "Candidate 缺少完整的四类验证报告。",
                code="REPORT_MISSING",
            )
        bindings = {
            "base_snapshot_id": candidate["base_snapshot_id"],
            "candidate_snapshot_id": candidate["candidate_snapshot_id"],
            "job_input_revision_set_id": candidate["job_input_revision_set_id"],
            "candidate_evidence_revision_set_id": candidate["candidate_evidence_revision_set_id"],
            "dependency_manifest_id": candidate["dependency_manifest_id"],
            "visibility_manifest_id": candidate["visibility_manifest_id"],
        }
        reports = {}
        for report_type, row in report_rows.items():
            payload = self.snapshot._read_artifact_json(row["report_path"])
            if (
                payload.get("report_id") != row["report_id"]
                or payload.get("report_type") != report_type
                or row["status"] != payload.get("status")
                or any(payload.get(key) != value for key, value in bindings.items())
            ):
                raise RunStateConflict(
                    f"{report_type} 报告内容或快照绑定不一致。",
                    code="REPORT_BINDING_MISMATCH",
                )
            reports[report_type] = payload

        report_set = {
            report_type: report_rows[report_type]["report_id"]
            for report_type in sorted(_REQUIRED_REPORTS)
        }
        return {
            "candidate": candidate,
            "artifact_bundle": artifact_bundle,
            "dependency": artifact_bundle["dependency_manifest"],
            "visibility": artifact_bundle["visibility_manifest"],
            "base_artifact_bundle": base_artifact_bundle,
            "base_dependency": base_artifact_bundle["dependency_manifest"],
            "base_visibility": base_artifact_bundle["visibility_manifest"],
            "base_dependency_manifest_id": base_artifact_bundle["dependency_row"]["dependency_manifest_id"],
            "base_visibility_manifest_id": base_artifact_bundle["visibility_row"]["visibility_manifest_id"],
            "reports": reports,
            "report_rows": report_rows,
            "report_set": report_set,
        }

    def _ensure_review_round(
        self,
        connection: sqlite3.Connection,
        bundle: dict,
    ) -> dict:
        candidate = bundle["candidate"]
        row = connection.execute(
            """SELECT * FROM review_rounds
               WHERE candidate_id=? AND round_number=1""",
            (candidate["candidate_id"],),
        ).fetchone()
        report_set_json = json.dumps(bundle["report_set"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        bindings = (
            candidate["base_snapshot_id"],
            candidate["base_release_sequence"],
            bundle["base_dependency_manifest_id"],
            bundle["base_visibility_manifest_id"],
            candidate["candidate_snapshot_id"],
            candidate["job_input_revision_set_id"],
            candidate["candidate_evidence_revision_set_id"],
            candidate["dependency_manifest_id"],
            candidate["visibility_manifest_id"],
            report_set_json,
        )
        if row is None:
            now = _timestamp()
            round_id = "review_round_" + uuid.uuid4().hex
            connection.execute(
                """INSERT INTO review_rounds (
                    review_round_id,candidate_id,knowledge_base_id,round_number,
                    base_snapshot_id,base_release_sequence,base_dependency_manifest_id,
                    base_visibility_manifest_id,candidate_snapshot_id,job_input_revision_set_id,
                    candidate_evidence_revision_set_id,dependency_manifest_id,visibility_manifest_id,
                    report_set_json,policy_version,status,created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open',?)""",
                (
                    round_id,candidate["candidate_id"],self.knowledge_base_id,1,
                    *bindings[:9],bindings[9],self.POLICY_VERSION,now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM review_rounds WHERE review_round_id=?",
                (round_id,),
            ).fetchone()
        else:
            actual = (
                row["base_snapshot_id"], row["base_release_sequence"],
                row["base_dependency_manifest_id"], row["base_visibility_manifest_id"],
                row["candidate_snapshot_id"], row["job_input_revision_set_id"],
                row["candidate_evidence_revision_set_id"], row["dependency_manifest_id"],
                row["visibility_manifest_id"], row["report_set_json"],
            )
            if actual != bindings or row["policy_version"] != self.POLICY_VERSION:
                raise RunStateConflict(
                    "Review Round 与 Candidate / Report 绑定不一致。",
                    code="APPROVAL_STALE",
                )
        return dict(row)

    def _require_candidate_read(
        self,
        connection: sqlite3.Connection,
        actor: Principal,
        bundle: dict,
    ) -> None:
        user = self._active_user(connection, actor)
        candidate = bundle["candidate"]
        reviewer = self._has_permission(
            connection, actor, self.knowledge_base_id, "kb.review",
            is_system_admin=bool(user["is_admin"]),
        )
        owner_producer = (
            candidate["owner_id"] == actor.principal_id
            and self._has_permission(
                connection, actor, self.knowledge_base_id, "kb.produce",
                is_system_admin=bool(user["is_admin"]),
            )
        )
        if not reviewer and not owner_producer:
            raise AuthorizationDenied("kb.review")
        if bundle["visibility"].get("visibility_mode") not in {"source_intersection", "kb_readers"}:
            raise RunStateConflict("隔离 Candidate 不可作为普通审核对象读取。", "KB_QUARANTINED")
        if bundle["base_visibility"].get("visibility_mode") == "source_intersection":
            self._require_source_grants(
                connection, actor, bundle["base_dependency"].get("raw_source_ids", []),
            )
        elif bundle["base_visibility"].get("visibility_mode") != "kb_readers":
            raise RunStateConflict("Base Snapshot 处于隔离状态，不能读取 Candidate Diff。", "KB_QUARANTINED")
        if bundle["visibility"].get("visibility_mode") == "source_intersection":
            self._require_source_grants(
                connection, actor, bundle["dependency"].get("raw_source_ids", []),
            )

    def _build_candidate_diff(self, bundle: dict) -> dict:
        base_manifest = bundle["base_artifact_bundle"]["snapshot_manifest"]
        candidate_manifest = bundle["artifact_bundle"]["snapshot_manifest"]
        base_files = {item["path"]: item for item in base_manifest.get("files", [])}
        candidate_files = {item["path"]: item for item in candidate_manifest.get("files", [])}
        paths = sorted(set(base_files) | set(candidate_files))
        changes = []
        counts = {"added": 0, "modified": 0, "deleted": 0}
        diff_budget = 512 * 1024
        max_text_file = 256 * 1024
        max_files = 100
        truncated = False

        def read_markdown(root: Path, relative: str, size: int) -> str | None:
            if not relative.lower().endswith(".md") or size > max_text_file:
                return None
            safe_relative = PurePosixPath(relative)
            if safe_relative.is_absolute() or "\\" in relative or any(part in {"", ".", ".."} for part in safe_relative.parts):
                raise SnapshotError("Snapshot Diff 路径不安全。", "SNAPSHOT_PATH_UNSAFE", 503)
            source = root.joinpath(*safe_relative.parts)
            self.snapshot._assert_safe_artifact_path(source, expect_directory=False)
            try:
                return source.read_text(encoding="utf-8-sig")
            except (UnicodeError, OSError):
                return None

        for relative in paths:
            before = base_files.get(relative)
            after = candidate_files.get(relative)
            if before is None:
                change_type = "added"
            elif after is None:
                change_type = "deleted"
            elif before.get("sha256") != after.get("sha256"):
                change_type = "modified"
            else:
                continue
            counts[change_type] += 1
            if len(changes) >= max_files:
                truncated = True
                continue
            item = {
                "path": relative,
                "change_type": change_type,
                "base_sha256": before.get("sha256") if before else None,
                "candidate_sha256": after.get("sha256") if after else None,
                "diff": None,
                "diff_unavailable_reason": None,
            }
            base_size = int(before.get("size", 0)) if before else 0
            candidate_size = int(after.get("size", 0)) if after else 0
            if not relative.lower().endswith(".md"):
                item["diff_unavailable_reason"] = "仅对 Markdown 文件提供文本 Diff。"
            elif max(base_size, candidate_size) > max_text_file:
                item["diff_unavailable_reason"] = "文件超过文本 Diff 大小上限。"
            elif diff_budget <= 0:
                item["diff_unavailable_reason"] = "Candidate Diff 总量超过展示上限。"
                truncated = True
            else:
                old_text = read_markdown(
                    bundle["base_artifact_bundle"]["wiki_root"], relative, base_size,
                ) if before else ""
                new_text = read_markdown(
                    bundle["artifact_bundle"]["wiki_root"], relative, candidate_size,
                ) if after else ""
                if old_text is None or new_text is None:
                    item["diff_unavailable_reason"] = "文件不是有效 UTF-8 Markdown 或无法安全读取。"
                else:
                    diff_text = "".join(difflib.unified_diff(
                        old_text.splitlines(keepends=True),
                        new_text.splitlines(keepends=True),
                        fromfile=f"base/{relative}",
                        tofile=f"candidate/{relative}",
                    ))
                    if len(diff_text.encode("utf-8")) > diff_budget:
                        item["diff_unavailable_reason"] = "单个文件 Diff 超过剩余展示预算。"
                        truncated = True
                    else:
                        item["diff"] = diff_text
                        diff_budget -= len(diff_text.encode("utf-8"))
            changes.append(item)
        return {
            "summary": counts,
            "files": changes,
            "truncated": truncated,
            "diff_budget_bytes": 512 * 1024,
        }

    def _build_evidence_statement_context(self, bundle: dict) -> dict[tuple[str, str, str, str], dict]:
        """Map immutable Evidence references to the Markdown statement that cites them."""
        contexts = {}
        wiki_root = bundle["artifact_bundle"]["wiki_root"]
        for path_item in bundle["dependency"].get("path_dependencies", []):
            if not isinstance(path_item, dict):
                continue
            relative = path_item.get("path")
            references = path_item.get("evidence_refs", [])
            if not isinstance(relative, str) or not isinstance(references, list) or not references:
                continue
            safe_relative = PurePosixPath(relative)
            if (
                safe_relative.is_absolute()
                or "\\" in relative
                or any(part in {"", ".", ".."} for part in safe_relative.parts)
            ):
                raise SnapshotError("Evidence 页面路径不安全。", "SNAPSHOT_PATH_UNSAFE", 503)
            source = wiki_root.joinpath(*safe_relative.parts)
            self.snapshot._assert_safe_artifact_path(source, expect_directory=False)
            try:
                if source.stat().st_size > 1024 * 1024:
                    continue
                lines = source.read_text(encoding="utf-8-sig").splitlines()
            except (OSError, UnicodeError):
                continue

            definitions, definition_lines = footnote_definitions(lines)
            fenced = fenced_line_mask(lines)

            for reference in references:
                if not isinstance(reference, dict):
                    continue
                key = (
                    relative,
                    reference.get("source_id"),
                    reference.get("revision_id"),
                    reference.get("locator"),
                )
                if not all(isinstance(value, str) and value for value in key):
                    continue
                matching_ids = []
                for footnote_id, body in definitions.items():
                    fields = {}
                    valid = True
                    for part in body.split(";"):
                        if not part.strip():
                            continue
                        match = re.fullmatch(r"\s*([a-z_][a-z_0-9]*)\s*=\s*(.*?)\s*", part)
                        if not match:
                            valid = False
                            break
                        name, value = match.groups()
                        if name in fields:
                            valid = False
                            break
                        fields[name] = value
                    if valid and (
                        fields.get("source") == reference.get("source_id")
                        and fields.get("revision") == reference.get("revision_id")
                        and fields.get("locator") == reference.get("locator")
                    ):
                        matching_ids.append(footnote_id)

                excerpts = []
                for footnote_id in matching_ids:
                    marker = re.compile(r"\[\^" + re.escape(footnote_id) + r"\]")
                    for line_number, line in enumerate(lines):
                        if line_number in definition_lines or fenced[line_number] or not marker.search(line):
                            continue
                        excerpt = line.strip()
                        if excerpt:
                            excerpts.append(excerpt[:600])
                        if len(excerpts) >= 3:
                            break
                    if len(excerpts) >= 3:
                        break
                contexts[key] = {
                    "footnote_id": matching_ids[0] if matching_ids else None,
                    "statement_excerpt": " … ".join(excerpts) if excerpts else None,
                }
        return contexts

    def get_candidate(self, candidate_id: str, actor: Principal, *, include_diff: bool = True) -> dict:
        self._preflight_candidate_access(candidate_id, actor)
        bundle = self._load_candidate_bundle(candidate_id)
        with self.run_store._transaction() as connection:
            self._require_candidate_read(connection, actor, bundle)
            review_round = self._ensure_review_round(connection, bundle)
            decisions = connection.execute(
                """SELECT decision_id,approval_id,decision,principal_id,
                          base_snapshot_id,base_release_sequence,base_dependency_manifest_id,
                          base_visibility_manifest_id,candidate_snapshot_id,job_input_revision_set_id,
                          candidate_evidence_revision_set_id,dependency_manifest_id,visibility_manifest_id,
                          target_visibility_scope,reason,report_summary_json,
                          evidence_classifications_json,waivers_json,
                          ai_review_acknowledgements_json,dependency_reduction_approvals_json,created_at
                   FROM review_decisions WHERE candidate_id=?
                   ORDER BY created_at,decision_id""",
                (candidate_id,),
            ).fetchall()
        evidence_context = self._build_evidence_statement_context(bundle)
        public_reports = {}
        for report_type, payload in bundle["reports"].items():
            public_payload = dict(payload)
            if report_type == "source_verification":
                findings = []
                for index, finding in enumerate(payload.get("findings", [])):
                    if isinstance(finding, dict):
                        evidence_key = (
                            finding.get("path"),
                            finding.get("source_id"),
                            finding.get("revision"),
                            finding.get("locator"),
                        )
                        findings.append({
                            **finding,
                            **evidence_context.get(evidence_key, {}),
                            "finding_id": _finding_id(
                                bundle["report_rows"][report_type]["report_id"], index, finding,
                            ),
                        })
                public_payload["findings"] = findings
            elif report_type == "ai_review":
                findings = []
                for index, finding in enumerate(payload.get("findings", [])):
                    if isinstance(finding, dict):
                        findings.append({**finding, "finding_id": _ai_finding_id(
                            bundle["report_rows"][report_type]["report_id"], index, finding,
                        )})
                public_payload["findings"] = findings
            public_reports[report_type] = public_payload
        return {
            "candidate": {
                **{
                    key: bundle["candidate"][key]
                    for key in (
                        "candidate_id","job_id","knowledge_base_id","operation",
                        "base_snapshot_id","base_release_sequence","candidate_snapshot_id",
                        "job_input_revision_set_id","candidate_evidence_revision_set_id",
                        "dependency_manifest_id","visibility_manifest_id","status","created_at",
                    )
                },
                "base_dependency_manifest_id": bundle["base_dependency_manifest_id"],
                "base_visibility_manifest_id": bundle["base_visibility_manifest_id"],
            },
            "dependency_manifest": bundle["dependency"],
            "visibility_manifest": bundle["visibility"],
            "base_dependency_manifest": bundle["base_dependency"],
            "base_visibility_manifest": bundle["base_visibility"],
            "diff": self._build_candidate_diff(bundle) if include_diff else None,
            "review_round": review_round,
            "reports": public_reports,
            "decisions": [self._public_decision(row) for row in decisions],
        }

    def list_candidates(
        self,
        actor: Principal,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """Return lightweight metadata for review-accessible Candidates without write locks or full-disk hashing."""
        if not 1 <= limit <= 100:
            raise ValueError("limit 必须在 1 到 100 之间")
        with self.run_store._connection() as connection:
            user = self._active_user(connection, actor)
            is_system_admin = bool(user["is_admin"])
            self._require_permission(
                connection, actor, self.knowledge_base_id, "kb.review",
                is_system_admin=is_system_admin,
            )
            rows = connection.execute(
                """SELECT c.candidate_id,c.job_id,j.knowledge_base_id,j.operation,
                          c.base_snapshot_id,c.base_release_sequence,
                          c.candidate_snapshot_id,c.job_input_revision_set_id,
                          c.candidate_evidence_revision_set_id,
                          c.dependency_manifest_id,c.visibility_manifest_id,
                          c.status,c.created_at,
                          bv.dependency_manifest_id AS base_dependency_manifest_id,
                          r.target_visibility_manifest_id AS base_visibility_manifest_id,
                          d.manifest_path AS dependency_manifest_path,
                          bd.manifest_path AS base_dependency_manifest_path
                   FROM candidates c
                   JOIN production_jobs j ON j.job_id=c.job_id
                   LEFT JOIN release_events r
                     ON r.knowledge_base_id=j.knowledge_base_id
                    AND r.sequence=c.base_release_sequence
                   LEFT JOIN snapshot_visibility_manifests bv
                     ON bv.knowledge_base_id=j.knowledge_base_id
                    AND bv.visibility_manifest_id=r.target_visibility_manifest_id
                   LEFT JOIN snapshot_dependency_manifests d
                     ON d.knowledge_base_id=j.knowledge_base_id
                    AND d.dependency_manifest_id=c.dependency_manifest_id
                   LEFT JOIN snapshot_dependency_manifests bd
                     ON bd.knowledge_base_id=j.knowledge_base_id
                    AND bd.dependency_manifest_id=bv.dependency_manifest_id
                   WHERE j.knowledge_base_id=?
                     AND (? IS NULL OR c.status=?)
                   ORDER BY c.created_at DESC,c.candidate_id DESC LIMIT ?""",
                (self.knowledge_base_id, status, status, limit),
            ).fetchall()
            configured_ids = {source.id for source in self.knowledge_base.raw_sources}
            visible = []
            for row in rows:
                if not row["dependency_manifest_path"] or not row["base_dependency_manifest_path"]:
                    continue
                try:
                    dependency = self.snapshot._read_artifact_json(row["dependency_manifest_path"])
                    base_dependency = self.snapshot._read_artifact_json(row["base_dependency_manifest_path"])
                except (SnapshotError, OSError, ValueError):
                    continue
                required_sources = (
                    set(dependency.get("raw_source_ids", []))
                    | set(base_dependency.get("raw_source_ids", []))
                )
                drifted = (
                    self.snapshot.raw_source_config_drift(
                        {"dependency_manifest": dependency}, self.knowledge_base.raw_sources
                    )
                    | self.snapshot.raw_source_config_drift(
                        {"dependency_manifest": base_dependency}, self.knowledge_base.raw_sources
                    )
                )
                allowed = True
                for source_id in sorted(required_sources):
                    if source_id not in configured_ids or source_id in drifted:
                        allowed = False
                        break
                    grant = connection.execute(
                        """SELECT 1 FROM raw_source_grants
                           WHERE principal_id=? AND knowledge_base_id=? AND raw_source_id=?
                             AND permission='raw.read' AND revoked_at IS NULL""",
                        (actor.principal_id, self.knowledge_base_id, source_id),
                    ).fetchone()
                    if grant is None:
                        allowed = False
                        break
                if not allowed:
                    continue
                visible.append({
                    "candidate_id": row["candidate_id"],
                    "job_id": row["job_id"],
                    "knowledge_base_id": row["knowledge_base_id"],
                    "operation": row["operation"],
                    "base_snapshot_id": row["base_snapshot_id"],
                    "base_release_sequence": row["base_release_sequence"],
                    "candidate_snapshot_id": row["candidate_snapshot_id"],
                    "job_input_revision_set_id": row["job_input_revision_set_id"],
                    "candidate_evidence_revision_set_id": row["candidate_evidence_revision_set_id"],
                    "dependency_manifest_id": row["dependency_manifest_id"],
                    "visibility_manifest_id": row["visibility_manifest_id"],
                    "status": row["status"],
                    "created_at": row["created_at"],
                    "base_dependency_manifest_id": row["base_dependency_manifest_id"],
                    "base_visibility_manifest_id": row["base_visibility_manifest_id"],
                })
        return visible

    def list_publishable_candidates(
        self,
        actor: Principal,
        *,
        limit: int = 50,
    ) -> list[dict]:
        """Return metadata-only summaries for approved Candidates awaiting publication.

        This deliberately does not load Candidate bundles, manifests, reports, Evidence,
        or Raw content. A Publisher can discover work without receiving review access.
        """
        if not 1 <= limit <= 100:
            raise ValueError("limit 必须在 1 到 100 之间")
        with self.run_store._connection() as connection:
            user = self._active_user(connection, actor)
            self._require_permission(
                connection, actor, self.knowledge_base_id, "kb.publish",
                is_system_admin=bool(user["is_admin"]),
            )
            rows = connection.execute(
                """SELECT
                       c.candidate_id,
                       j.operation,
                       c.status,
                       c.base_snapshot_id,
                       c.base_release_sequence,
                       rd.approval_id,
                       rd.created_at AS approved_at,
                       c.created_at
                   FROM candidates c
                   JOIN production_jobs j ON j.job_id=c.job_id
                   JOIN knowledge_base_heads h
                     ON h.knowledge_base_id=j.knowledge_base_id
                   JOIN review_rounds rr
                     ON rr.candidate_id=c.candidate_id AND rr.status='approved'
                   JOIN review_decisions rd
                     ON rd.decision_id=(
                         SELECT decision_id
                         FROM review_decisions
                         WHERE candidate_id=c.candidate_id
                           AND review_round_id=rr.review_round_id
                           AND decision='approve'
                           AND approval_id IS NOT NULL
                         ORDER BY created_at DESC,decision_id DESC
                         LIMIT 1
                     )
                   WHERE j.knowledge_base_id=?
                     AND c.status='approved'
                     AND c.base_snapshot_id=h.current_snapshot_id
                     AND c.base_release_sequence=h.release_sequence
                   ORDER BY c.created_at DESC,c.candidate_id DESC
                   LIMIT ?""",
                (self.knowledge_base_id, limit),
            ).fetchall()
        # Keep this response intentionally small: no Job internals, manifests,
        # Candidate artifacts, Diff, reports, Evidence, or Raw Source identifiers.
        fields = (
            "candidate_id",
            "operation",
            "status",
            "base_snapshot_id",
            "base_release_sequence",
            "approval_id",
            "approved_at",
            "created_at",
        )
        return [{key: row[key] for key in fields} for row in rows]

    def _validate_approval_gate(
        self,
        bundle: dict,
        request: ReviewDecisionRequest,
        source_ids: list[str],
    ) -> tuple[str, list[dict], list[dict], list[str]]:
        reports = bundle["reports"]
        dependency = bundle["dependency"]
        visibility = bundle["visibility"]
        lint = reports["lint"]
        source_report = reports["source_verification"]
        ai_review = reports["ai_review"]
        if lint.get("status") != "PASS":
            raise RunStateConflict("确定性 Lint 未通过，不能批准 Candidate。", "REVIEW_BLOCKED")
        if dependency.get("unknown_paths") or visibility.get("visibility_mode") == "quarantined":
            raise RunStateConflict("Candidate 含未分类文件，必须保持隔离。", "REVIEW_BLOCKED")

        findings = source_report.get("findings")
        if not isinstance(findings, list):
            raise RunStateConflict("Source Verification 缺少逐条 Evidence 结果。", "REVIEW_BLOCKED")
        if source_report.get("unknown_paths", []) != dependency.get("unknown_paths", []):
            raise RunStateConflict("Source Verification 与 Dependency Manifest 的 unknown_paths 不一致。", "REVIEW_BLOCKED")
        expected_evidence = set()
        for path_item in dependency.get("path_dependencies", []):
            raw_ids = set(path_item.get("raw_source_ids", []))
            references = path_item.get("evidence_refs", [])
            if raw_ids:
                if path_item.get("classification") != "raw_derived" or not isinstance(references, list):
                    raise RunStateConflict(
                        "Raw 派生页面缺少有效 Evidence 绑定，不能批准。",
                        "REVIEW_BLOCKED",
                    )
                referenced_sources = {
                    item.get("source_id") for item in references if isinstance(item, dict)
                }
                if not raw_ids.issubset(referenced_sources):
                    raise RunStateConflict(
                        "Raw 派生页面的每个 Source 都必须有独立 Evidence 引用。",
                        "REVIEW_BLOCKED",
                    )
            for reference in references if isinstance(references, list) else []:
                if not isinstance(reference, dict):
                    raise RunStateConflict("Evidence 引用格式无效。", "REVIEW_BLOCKED")
                ref_key = (
                    path_item.get("path"),
                    reference.get("source_id"),
                    reference.get("revision_id"),
                    reference.get("locator"),
                )
                if not all(isinstance(value, str) and value for value in ref_key):
                    raise RunStateConflict("Evidence 引用缺少路径、Source、Revision 或 Locator。", "REVIEW_BLOCKED")
                expected_evidence.add(ref_key)
        actual_evidence = set()
        for finding in findings:
            if not isinstance(finding, dict):
                raise RunStateConflict("Source Verification Finding 格式无效。", "REVIEW_BLOCKED")
            finding_key = (
                finding.get("path"),
                finding.get("source_id"),
                finding.get("revision"),
                finding.get("locator"),
            )
            if all(isinstance(value, str) and value for value in finding_key):
                actual_evidence.add(finding_key)
        if expected_evidence - actual_evidence:
            raise RunStateConflict(
                "Source Verification 报告未覆盖全部 Candidate Evidence 引用。",
                "REVIEW_BLOCKED",
            )
        verified_count = sum(item.get("status") == "verified" for item in findings)
        unverified_count = sum(item.get("status") == "unverified" for item in findings)
        contradicted_count = sum(item.get("status") == "contradicted" for item in findings)
        coverage = source_report.get("coverage")
        if (
            not isinstance(coverage, dict)
            or coverage.get("total") != len(findings)
            or coverage.get("verified") != verified_count
            or coverage.get("unverified") != unverified_count
            or coverage.get("contradicted") != contradicted_count
            or source_report.get("verified_count") != verified_count
            or source_report.get("unverified_count") != unverified_count
            or source_report.get("contradicted_count") != contradicted_count
        ):
            raise RunStateConflict(
                "Source Verification Coverage 与逐条 Findings 不一致。",
                "REVIEW_BLOCKED",
            )
        source_status = source_report.get("status")
        if (
            (source_status == "PASS" and (unverified_count or contradicted_count))
            or (source_status == "FAIL" and not contradicted_count)
            or (source_status == "BLOCKED" and not (unverified_count or source_report.get("unknown_paths")))
            or source_status not in {"PASS", "BLOCKED", "FAIL"}
        ):
            raise RunStateConflict(
                "Source Verification 汇总状态与逐条核验结果不一致。",
                "REVIEW_BLOCKED",
            )
        classifications = {item.finding_id: item.criticality for item in request.evidence_classifications}
        waivers_by_id = {item.finding_id: item for item in request.waivers}
        known_ids = {
            _finding_id(bundle["report_rows"]["source_verification"]["report_id"], index, finding)
            for index, finding in enumerate(findings) if isinstance(finding, dict)
        }
        if set(classifications) - known_ids or set(waivers_by_id) - known_ids:
            raise ValueError("Evidence 分类或 Waiver 引用了不属于当前 Source Verification 报告的 Finding")
        valid_waivers = []
        waived_ids = set()
        for index, finding in enumerate(findings):
            if not isinstance(finding, dict):
                raise RunStateConflict("Source Verification Finding 格式无效。", "REVIEW_BLOCKED")
            finding_id = _finding_id(
                bundle["report_rows"]["source_verification"]["report_id"], index, finding,
            )
            finding_status = finding.get("status")
            if finding_status == "verified":
                if finding_id in waivers_by_id:
                    raise ValueError("已核验 Evidence 不能提交 Waiver")
                continue
            if finding_status == "contradicted":
                raise RunStateConflict("发现与固定来源内容矛盾的 Evidence，不能批准。", "REVIEW_BLOCKED")
            if finding_status != "unverified":
                raise RunStateConflict("存在未知核验状态的 Evidence，不能批准。", "REVIEW_BLOCKED")
            failure_code = finding.get("failure_code")
            criticality = classifications.get(finding_id, "unclassified")
            waiver = waivers_by_id.get(finding_id)
            if (
                failure_code != "REVISION_UNAVAILABLE"
                or criticality != "non_critical"
                or waiver is None
                or finding.get("source_id") not in source_ids
            ):
                raise RunStateConflict(
                    "未核验 Evidence 必须为 non_critical 的 REVISION_UNAVAILABLE 并逐项 Waiver；"
                    "RAW_ACCESS_DENIED、RETRYABLE_ERROR、contradicted 和 unclassified 均阻断批准。",
                    "REVIEW_BLOCKED",
                )
            valid_waivers.append({
                "finding_id": finding_id,
                "report_id": bundle["report_rows"]["source_verification"]["report_id"],
                "source_id": finding["source_id"],
                "revision": finding.get("revision"),
                "failure_code": failure_code,
                "reason": waiver.reason,
                "principal_id": None,
                "raw_grant_checked": True,
                "created_at": _timestamp(),
            })
            waived_ids.add(finding_id)

        if set(waivers_by_id) != waived_ids:
            raise ValueError("Waiver 只能对应符合条件的未核验 Evidence")
        if source_report.get("status") == "FAIL":
            raise RunStateConflict("Source Verification 报告存在硬失败。", "REVIEW_BLOCKED")
        if source_report.get("unknown_paths"):
            raise RunStateConflict("Source Verification 发现未分类路径。", "REVIEW_BLOCKED")
        if source_report.get("status") == "BLOCKED" and not waived_ids:
            raise RunStateConflict("Source Verification 仍处于 BLOCKED 状态。", "REVIEW_BLOCKED")
        if source_report.get("status") not in {"PASS", "PARTIAL", "BLOCKED"}:
            raise RunStateConflict("Source Verification 报告状态不允许批准。", "REVIEW_BLOCKED")

        if ai_review.get("status") not in {"PASS", "PARTIAL"} or ai_review.get("outcome") != "PASS":
            raise RunStateConflict("AI Review 未完成或未通过，不能批准 Candidate。", "REVIEW_BLOCKED")
        ai_findings = ai_review.get("findings", [])
        if not isinstance(ai_findings, list):
            raise RunStateConflict("AI Review Finding 格式无效。", "REVIEW_BLOCKED")
        ai_ids = {
            _ai_finding_id(bundle["report_rows"]["ai_review"]["report_id"], index, finding)
            for index, finding in enumerate(ai_findings) if isinstance(finding, dict)
        }
        acknowledgements = set(request.ai_review_acknowledgements)
        if acknowledgements - ai_ids:
            raise ValueError("AI Review acknowledgement 引用了未知 Finding")
        for index, finding in enumerate(ai_findings):
            if not isinstance(finding, dict):
                raise RunStateConflict("AI Review Finding 格式无效。", "REVIEW_BLOCKED")
            severity = finding.get("severity")
            if severity in {"blocker", "major"}:
                raise RunStateConflict("AI Review 存在 blocker / major Finding，不能批准。", "REVIEW_BLOCKED")
            if severity not in {"minor", "info"}:
                raise RunStateConflict("AI Review Finding severity 无效。", "REVIEW_BLOCKED")
            finding_id = _ai_finding_id(
                bundle["report_rows"]["ai_review"]["report_id"], index, finding,
            )
            if finding_id not in acknowledgements:
                raise RunStateConflict(
                    "AI Review 的 minor / info Finding 必须逐条确认后才能批准。",
                    "REVIEW_BLOCKED",
                )

        mode = visibility.get("visibility_mode")
        expected_scope = "source_intersection" if mode == "source_intersection" else "kb_readers"
        if mode not in {"source_intersection", "kb_readers"}:
            raise RunStateConflict("隔离或未知可见性不能发布。", "REVIEW_BLOCKED")
        if request.target_visibility_scope is not None and request.target_visibility_scope != expected_scope:
            raise RunStateConflict("Approval 目标可见范围必须与冻结 Visibility Manifest 一致。", "VISIBILITY_MANIFEST_INVALID")
        if mode == "kb_readers" and waived_ids:
            raise RunStateConflict("kb_readers declassification 不允许依赖 Evidence Waiver。", "REVIEW_BLOCKED")
        persisted_classifications = [
            {"finding_id": finding_id, "criticality": criticality}
            for finding_id, criticality in sorted(classifications.items())
        ]
        return expected_scope, persisted_classifications, valid_waivers, sorted(acknowledgements)

    @staticmethod
    def _mark_candidate_stale(
        connection: sqlite3.Connection,
        candidate_id: str,
        actor: Principal,
        reason: str,
    ) -> None:
        connection.execute(
            """UPDATE candidates SET status='stale'
               WHERE candidate_id=? AND status IN ('pending_review','approved')""",
            (candidate_id,),
        )
        connection.execute(
            "UPDATE review_rounds SET status='stale' WHERE candidate_id=?",
            (candidate_id,),
        )
        AuthorizationStore._audit(
            connection, actor, "candidate.stale", "candidate", candidate_id,
            "changed", reason,
        )

    def submit_review_decision(
        self,
        candidate_id: str,
        actor: Principal,
        request: ReviewDecisionRequest,
    ) -> dict:
        self._preflight_candidate_access(candidate_id, actor, require_reviewer=True)
        bundle = self._load_candidate_bundle(candidate_id)
        candidate = bundle["candidate"]
        source_ids = self._validate_source_bindings(bundle["dependency"])
        request_payload = request.model_dump(mode="json")
        request_digest = _json_digest({
            "candidate_id": candidate_id,
            "principal_id": actor.principal_id,
            "request": request_payload,
        })
        stale = False
        result = None
        with self.run_store._transaction() as connection:
            user = self._active_user(connection, actor)
            self._require_permission(
                connection, actor, self.knowledge_base_id, "kb.review",
                is_system_admin=bool(user["is_admin"]),
            )
            existing = connection.execute(
                """SELECT * FROM review_decisions
                   WHERE candidate_id=? AND idempotency_key=?""",
                (candidate_id, request.idempotency_key),
            ).fetchone()
            if existing is not None:
                if existing["request_digest"] != request_digest or existing["principal_id"] != actor.principal_id:
                    raise IdempotencyConflict("Review 幂等键已用于不同 Principal 或不同决策。")
                return self._public_decision(existing)

            current = connection.execute(
                "SELECT * FROM knowledge_base_heads WHERE knowledge_base_id=?",
                (self.knowledge_base_id,),
            ).fetchone()
            row = connection.execute(
                "SELECT * FROM candidates WHERE candidate_id=?",
                (candidate_id,),
            ).fetchone()
            if row is None:
                raise RunNotFound("Candidate 不存在")
            if (
                current is None
                or row["base_snapshot_id"] != current["current_snapshot_id"]
                or int(row["base_release_sequence"]) != int(current["release_sequence"])
            ):
                self._mark_candidate_stale(
                    connection, candidate_id, actor,
                    "Candidate 基线已过期；必须基于当前 Head 重新生产和审核。",
                )
                stale = True
            else:
                if row["status"] not in {"pending_review", "approved"}:
                    raise RunStateConflict("Candidate 当前状态不允许继续审核。", "CANDIDATE_NOT_REVIEWABLE")
                if bundle["base_visibility"]["visibility_mode"] == "source_intersection":
                    self._require_source_grants(
                        connection, actor, bundle["base_dependency"].get("raw_source_ids", []),
                    )
                elif bundle["base_visibility"]["visibility_mode"] != "kb_readers":
                    raise RunStateConflict("Base Snapshot 处于隔离状态，不能审核。", "KB_QUARANTINED")
                if bundle["visibility"]["visibility_mode"] == "source_intersection":
                    self._require_source_grants(connection, actor, source_ids)
                elif bundle["visibility"]["visibility_mode"] != "kb_readers":
                    raise RunStateConflict("隔离 Candidate 不允许审核。", "KB_QUARANTINED")
                review_round = self._ensure_review_round(connection, bundle)
                if request.decision == "approve":
                    target_scope, classifications, waivers, ai_acknowledgements = self._validate_approval_gate(
                        bundle, request, source_ids,
                    )
                    if target_scope == "kb_readers":
                        self._require_permission(
                            connection, actor, self.knowledge_base_id, "kb.declassify",
                            is_system_admin=bool(user["is_admin"]),
                        )
                    for waiver in waivers:
                        waiver["principal_id"] = actor.principal_id
                else:
                    target_scope = (
                        "source_intersection"
                        if bundle["visibility"]["visibility_mode"] == "source_intersection"
                        else "kb_readers"
                    )
                    classifications = []
                    waivers = []
                    ai_acknowledgements = []

                approval_id = "approval_" + uuid.uuid4().hex if request.decision == "approve" else None
                decision_id = "decision_" + uuid.uuid4().hex
                now = _timestamp()
                report_set_json = json.dumps(bundle["report_set"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                report_summary_json = json.dumps(
                    _report_summary(bundle),ensure_ascii=False,sort_keys=True,separators=(",",":"),
                )
                connection.execute(
                    """INSERT INTO review_decisions (
                        decision_id,approval_id,review_round_id,candidate_id,decision,
                        principal_id,base_snapshot_id,base_release_sequence,
                        base_dependency_manifest_id,base_visibility_manifest_id,candidate_snapshot_id,
                        job_input_revision_set_id,candidate_evidence_revision_set_id,
                        dependency_manifest_id,visibility_manifest_id,report_set_json,report_summary_json,
                        target_visibility_scope,reason,evidence_classifications_json,
                        waivers_json,ai_review_acknowledgements_json,dependency_reduction_approvals_json,
                        idempotency_key,request_digest,created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        decision_id,approval_id,review_round["review_round_id"],candidate_id,
                        request.decision,actor.principal_id,row["base_snapshot_id"],
                        row["base_release_sequence"],bundle["base_dependency_manifest_id"],
                        bundle["base_visibility_manifest_id"],row["candidate_snapshot_id"],
                        row["job_input_revision_set_id"],row["candidate_evidence_revision_set_id"],
                        row["dependency_manifest_id"],row["visibility_manifest_id"],report_set_json,
                        report_summary_json,target_scope,request.reason,
                        json.dumps(classifications,ensure_ascii=False,sort_keys=True),
                        json.dumps(waivers,ensure_ascii=False,sort_keys=True),
                        json.dumps(ai_acknowledgements,ensure_ascii=False,sort_keys=True),
                        "[]",request.idempotency_key,request_digest,now,
                    ),
                )
                next_status = {
                    "approve": "approved",
                    "reject": "rejected",
                    "request_changes": "changes_requested",
                }[request.decision]
                connection.execute(
                    "UPDATE candidates SET status=? WHERE candidate_id=?",
                    (next_status,candidate_id),
                )
                connection.execute(
                    "UPDATE review_rounds SET status=? WHERE review_round_id=?",
                    (next_status,review_round["review_round_id"]),
                )
                AuthorizationStore._audit(
                    connection, actor, "candidate.review_decision", "candidate",
                    candidate_id, "changed", request.reason,
                    {
                        "decision_id": decision_id,
                        "approval_id": approval_id,
                        "decision": request.decision,
                        "base_release_sequence": row["base_release_sequence"],
                        "visibility_scope": target_scope,
                        "waiver_count": len(waivers),
                    },
                )
                result = {
                    "decision_id": decision_id,
                    "approval_id": approval_id,
                    "candidate_id": candidate_id,
                    "decision": request.decision,
                    "candidate_status": next_status,
                    "review_round_id": review_round["review_round_id"],
                    "created_at": now,
                }
        if stale:
            raise RunStateConflict(
                "Candidate 基线已变化，已标记 stale；必须重新生成并审核。",
                "BASE_RELEASE_SEQUENCE_MISMATCH",
            )
        return result

    @staticmethod
    def _public_decision(row: sqlite3.Row) -> dict:
        return {
            "decision_id": row["decision_id"],
            "approval_id": row["approval_id"],
            "candidate_id": row["candidate_id"],
            "decision": row["decision"],
            "principal_id": row["principal_id"],
            "target_visibility_scope": row["target_visibility_scope"],
            "reason": row["reason"],
            "report_summary": _json_value(row["report_summary_json"], {}),
            "evidence_classifications": _json_value(row["evidence_classifications_json"], []),
            "waivers": _json_value(row["waivers_json"], []),
            "ai_review_acknowledgements": _json_value(row["ai_review_acknowledgements_json"], []),
            "dependency_reduction_approvals": _json_value(row["dependency_reduction_approvals_json"], []),
            "created_at": row["created_at"],
        }

    @staticmethod
    def _public_release(row: sqlite3.Row) -> dict:
        return {key: row[key] for key in (
            "release_id","knowledge_base_id","sequence","action","from_snapshot_id",
            "to_snapshot_id","target_visibility_manifest_id","rollback_target_release_id",
            "base_release_sequence","candidate_id","approval_id","idempotency_key",
            "actor_principal_id","reason","created_at",
        )}

    def _prepare_snapshot_search_index(self, snapshot_id: str) -> dict:
        """Build the required immutable Search index before changing the Head."""
        from .graph import build_graph
        from .reader import load_snapshot_data
        from .search import prepare_search_index

        wiki_path = self.snapshot.wiki_relative_path(self.knowledge_base_id, snapshot_id)
        indexed_kb = self.knowledge_base.model_copy(update={"path": wiki_path})
        indexed_snapshot = load_snapshot_data(
            indexed_kb, self.snapshot.workspace_root, use_cache=False
        )
        if indexed_snapshot["snapshot_id"] != snapshot_id:
            raise SnapshotError(
                "待发布 Snapshot 与 Reader 内容摘要不一致。",
                "SNAPSHOT_INDEX_MISMATCH",
                503,
            )
        search_index = prepare_search_index(
            indexed_kb, self.snapshot.workspace_root, indexed_snapshot
        )
        graph_index = build_graph(indexed_kb, indexed_snapshot)
        if graph_index.get("snapshot_id") != snapshot_id:
            raise SnapshotError(
                "待发布 Snapshot Graph Index 与 Head 版本不一致。",
                "SNAPSHOT_INDEX_MISMATCH",
                503,
            )
        return {"search": search_index, "graph": {"snapshot_id": snapshot_id}}

    def publish(
        self,
        candidate_id: str,
        actor: Principal,
        request: PublishRequest,
    ) -> dict:
        # Reject non-Publishers before loading Candidate artifacts or manifests.
        with self.run_store._connection() as connection:
            user = self._active_user(connection, actor)
            self._require_permission(
                connection, actor, self.knowledge_base_id, "kb.publish",
                is_system_admin=bool(user["is_admin"]),
            )
        bundle = self._load_candidate_bundle(candidate_id)
        candidate = bundle["candidate"]
        mode = bundle["visibility"]["visibility_mode"]
        if mode not in {"source_intersection", "kb_readers"}:
            raise RunStateConflict("隔离 Candidate 不能发布。", "VISIBILITY_MANIFEST_INVALID")
        if mode == "source_intersection":
            self._validate_source_bindings(bundle["dependency"])
        elif bundle["dependency"].get("raw_source_ids"):
            raise SnapshotError("kb_readers Manifest 不能包含 Raw 依赖。", "VISIBILITY_MANIFEST_INVALID", 503)

        # The Publisher was checked before Candidate artifact loading. Validate
        # the Approval's reviewer before index creation; the final transaction
        # repeats the authorization and approval checks.
        with self.run_store._connection() as connection:
            approval = connection.execute(
                """SELECT * FROM review_decisions
                   WHERE approval_id=? AND candidate_id=? AND decision='approve'""",
                (request.approval_id, candidate_id),
            ).fetchone()
            if approval is None:
                raise RunStateConflict("Approval 不存在或不属于该 Candidate。", "APPROVAL_STALE")
            reviewer, reviewer_user = self._principal_for_id(
                connection, approval["principal_id"]
            )
            self._require_permission(
                connection, reviewer, self.knowledge_base_id, "kb.review",
                is_system_admin=bool(reviewer_user["is_admin"]),
            )
            if mode == "source_intersection":
                self._require_source_grants(
                    connection, reviewer, bundle["base_dependency"].get("raw_source_ids", [])
                )
                self._require_source_grants(
                    connection, reviewer, bundle["dependency"].get("raw_source_ids", [])
                )
            else:
                self._require_permission(
                    connection, reviewer, self.knowledge_base_id, "kb.declassify",
                    is_system_admin=bool(reviewer_user["is_admin"]),
                )
        self._prepare_snapshot_search_index(candidate["candidate_snapshot_id"])

        stale = False
        result = None
        with self.run_store._transaction() as connection:
            user = self._active_user(connection, actor)
            self._require_permission(
                connection, actor, self.knowledge_base_id, "kb.publish",
                is_system_admin=bool(user["is_admin"]),
            )
            existing = connection.execute(
                """SELECT * FROM release_events
                   WHERE knowledge_base_id=? AND idempotency_key=?""",
                (self.knowledge_base_id,request.idempotency_key),
            ).fetchone()
            if existing is not None:
                same = (
                    existing["action"] == "publish"
                    and existing["candidate_id"] == candidate_id
                    and existing["approval_id"] == request.approval_id
                    and existing["from_snapshot_id"] == request.expected_current_snapshot_id
                    and int(existing["base_release_sequence"] or 0) == request.expected_current_release_sequence
                    and existing["actor_principal_id"] == actor.principal_id
                    and existing["reason"] == request.reason
                )
                if not same:
                    raise IdempotencyConflict("Publish 幂等键已用于不同请求。")
                head = connection.execute(
                    "SELECT * FROM knowledge_base_heads WHERE knowledge_base_id=?",
                    (self.knowledge_base_id,),
                ).fetchone()
                result = {"release": self._public_release(existing), "head": dict(head), "created": False}
            else:
                current = connection.execute(
                    "SELECT * FROM knowledge_base_heads WHERE knowledge_base_id=?",
                    (self.knowledge_base_id,),
                ).fetchone()
                row = connection.execute(
                    "SELECT * FROM candidates WHERE candidate_id=?",
                    (candidate_id,),
                ).fetchone()
                approval = connection.execute(
                    """SELECT * FROM review_decisions
                       WHERE approval_id=? AND candidate_id=? AND decision='approve'""",
                    (request.approval_id,candidate_id),
                ).fetchone()
                if row is None:
                    raise RunNotFound("Candidate 不存在")
                if (
                    current is None
                    or current["current_snapshot_id"] != request.expected_current_snapshot_id
                    or int(current["release_sequence"]) != request.expected_current_release_sequence
                    or row["base_snapshot_id"] != current["current_snapshot_id"]
                    or int(row["base_release_sequence"]) != int(current["release_sequence"])
                ):
                    self._mark_candidate_stale(
                        connection, candidate_id, actor,
                        "Publish 前正式 Head 已变化；旧 Approval 不得复活。",
                    )
                    stale = True
                else:
                    if row["status"] != "approved":
                        raise RunStateConflict("Candidate 已不处于 approved 状态。", "CANDIDATE_NOT_APPROVED")
                    if approval is None:
                        raise RunStateConflict("Approval 不存在或不属于该 Candidate。", "APPROVAL_STALE")
                    reviewer, reviewer_user = self._principal_for_id(
                        connection, approval["principal_id"],
                    )
                    self._require_permission(
                        connection, reviewer, self.knowledge_base_id, "kb.review",
                        is_system_admin=bool(reviewer_user["is_admin"]),
                    )
                    if mode == "source_intersection":
                        self._require_source_grants(
                            connection, reviewer, bundle["base_dependency"].get("raw_source_ids", []),
                        )
                        self._require_source_grants(
                            connection, reviewer, bundle["dependency"].get("raw_source_ids", []),
                        )
                    else:
                        self._require_permission(
                            connection, reviewer, self.knowledge_base_id, "kb.declassify",
                            is_system_admin=bool(reviewer_user["is_admin"]),
                        )
                    round_row = connection.execute(
                        """SELECT * FROM review_rounds
                           WHERE candidate_id=? AND round_number=1""",
                        (candidate_id,),
                    ).fetchone()
                    expected_report_set = json.dumps(
                        bundle["report_set"],ensure_ascii=False,sort_keys=True,separators=(",",":"),
                    )
                    if (
                        approval["base_snapshot_id"] != row["base_snapshot_id"]
                        or int(approval["base_release_sequence"]) != int(row["base_release_sequence"])
                        or approval["base_dependency_manifest_id"] != bundle["base_dependency_manifest_id"]
                        or approval["base_visibility_manifest_id"] != bundle["base_visibility_manifest_id"]
                        or approval["candidate_snapshot_id"] != row["candidate_snapshot_id"]
                        or approval["job_input_revision_set_id"] != row["job_input_revision_set_id"]
                        or approval["candidate_evidence_revision_set_id"] != row["candidate_evidence_revision_set_id"]
                        or approval["dependency_manifest_id"] != row["dependency_manifest_id"]
                        or approval["visibility_manifest_id"] != row["visibility_manifest_id"]
                        or approval["report_set_json"] != expected_report_set
                        or approval["report_summary_json"] != json.dumps(
                            _report_summary(bundle),ensure_ascii=False,sort_keys=True,separators=(",",":"),
                        )
                        or approval["dependency_reduction_approvals_json"] != "[]"
                        or approval["target_visibility_scope"] != (
                            "source_intersection" if mode == "source_intersection" else "kb_readers"
                        )
                        or round_row is None
                        or round_row["review_round_id"] != approval["review_round_id"]
                        or round_row["status"] != "approved"
                        or round_row["base_snapshot_id"] != row["base_snapshot_id"]
                        or int(round_row["base_release_sequence"]) != int(row["base_release_sequence"])
                        or round_row["base_dependency_manifest_id"] != bundle["base_dependency_manifest_id"]
                        or round_row["base_visibility_manifest_id"] != bundle["base_visibility_manifest_id"]
                        or round_row["candidate_snapshot_id"] != row["candidate_snapshot_id"]
                        or round_row["job_input_revision_set_id"] != row["job_input_revision_set_id"]
                        or round_row["candidate_evidence_revision_set_id"] != row["candidate_evidence_revision_set_id"]
                        or round_row["dependency_manifest_id"] != row["dependency_manifest_id"]
                        or round_row["visibility_manifest_id"] != row["visibility_manifest_id"]
                        or round_row["report_set_json"] != expected_report_set
                        or round_row["policy_version"] != self.POLICY_VERSION
                    ):
                        raise RunStateConflict("Approval / Report / Candidate 绑定已失效。", "APPROVAL_STALE")
                    sequence = int(current["release_sequence"]) + 1
                    now = _timestamp()
                    release_id = "release_" + uuid.uuid4().hex
                    connection.execute(
                        """INSERT INTO release_events (
                            release_id,knowledge_base_id,sequence,action,from_snapshot_id,
                            to_snapshot_id,target_visibility_manifest_id,rollback_target_release_id,
                            base_release_sequence,candidate_id,approval_id,idempotency_key,
                            actor_principal_id,reason,created_at
                        ) VALUES (?,?,?,'publish',?,?,?,NULL,?,?,?,?,?,?,?)""",
                        (
                            release_id,self.knowledge_base_id,sequence,
                            current["current_snapshot_id"],row["candidate_snapshot_id"],
                            row["visibility_manifest_id"],current["release_sequence"],
                            candidate_id,request.approval_id,request.idempotency_key,
                            actor.principal_id,request.reason,now,
                        ),
                    )
                    cursor = connection.execute(
                        """UPDATE knowledge_base_heads SET
                             current_snapshot_id=?,current_visibility_manifest_id=?,
                             release_sequence=?,status='published',updated_at=?,updated_by=?
                           WHERE knowledge_base_id=? AND current_snapshot_id=? AND release_sequence=?""",
                        (
                            row["candidate_snapshot_id"],row["visibility_manifest_id"],
                            sequence,now,actor.principal_id,self.knowledge_base_id,
                            current["current_snapshot_id"],current["release_sequence"],
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise RunStateConflict("正式 Head 并发变化，发布事务已取消。", "BASE_RELEASE_SEQUENCE_MISMATCH")
                    connection.execute(
                        "UPDATE candidates SET status='published' WHERE candidate_id=?",
                        (candidate_id,),
                    )
                    connection.execute(
                        "UPDATE review_rounds SET status='published' WHERE candidate_id=?",
                        (candidate_id,),
                    )
                    self._mark_other_candidates_stale(connection, candidate_id, actor)
                    AuthorizationStore._audit(
                        connection, actor, "knowledge_base.publish", "knowledge_base",
                        self.knowledge_base_id, "changed", request.reason,
                        {
                            "release_id":release_id,"candidate_id":candidate_id,
                            "approval_id":request.approval_id,"sequence":sequence,
                            "snapshot_id":row["candidate_snapshot_id"],
                            "visibility_manifest_id":row["visibility_manifest_id"],
                        },
                    )
                    release = connection.execute(
                        "SELECT * FROM release_events WHERE release_id=?",
                        (release_id,),
                    ).fetchone()
                    head = connection.execute(
                        "SELECT * FROM knowledge_base_heads WHERE knowledge_base_id=?",
                        (self.knowledge_base_id,),
                    ).fetchone()
                    result = {"release":self._public_release(release),"head":dict(head),"created":True}
        if stale:
            raise RunStateConflict(
                "正式 Head 已变化，Candidate 已标记 stale；必须重新生成并审核。",
                "BASE_RELEASE_SEQUENCE_MISMATCH",
            )
        return result

    def _mark_other_candidates_stale(
        self,
        connection: sqlite3.Connection,
        published_candidate_id: str | None,
        actor: Principal,
    ) -> None:
        rows = connection.execute(
            """SELECT c.candidate_id FROM candidates c
               JOIN production_jobs j ON j.job_id=c.job_id
               WHERE j.knowledge_base_id=? AND c.candidate_id<>?
                 AND c.status IN ('pending_review','approved')""",
            (self.knowledge_base_id,published_candidate_id or ""),
        ).fetchall()
        candidate_ids = [row["candidate_id"] for row in rows]
        if candidate_ids:
            connection.executemany(
                "UPDATE candidates SET status='stale' WHERE candidate_id=?",
                [(item,) for item in candidate_ids],
            )
            connection.executemany(
                "UPDATE review_rounds SET status='stale' WHERE candidate_id=?",
                [(item,) for item in candidate_ids],
            )
            for candidate_id in candidate_ids:
                AuthorizationStore._audit(
                    connection,actor,"candidate.stale","candidate",candidate_id,
                    "changed","正式 Head 已推进，旧基线 Candidate 失效。",
                )

    def rollback(
        self,
        actor: Principal,
        request: RollbackRequest,
    ) -> dict:
        with self.run_store._connection() as connection:
            user = self._active_user(connection, actor)
            self._require_permission(
                connection, actor, self.knowledge_base_id, "kb.publish",
                is_system_admin=bool(user["is_admin"]),
            )
            target = connection.execute(
                """SELECT * FROM release_events
                   WHERE release_id=? AND knowledge_base_id=?""",
                (request.rollback_target_release_id,self.knowledge_base_id),
            ).fetchone()
            if target is None:
                raise RunNotFound("Rollback 目标 Release 不存在")
            target = dict(target)
        target_bundle = self._load_snapshot_bundle(
            target["to_snapshot_id"],
            target["target_visibility_manifest_id"],
        )
        if target_bundle["visibility_manifest"]["visibility_mode"] not in {"source_intersection", "kb_readers"}:
            raise RunStateConflict("不能回滚到 quarantined Release。", "VISIBILITY_MANIFEST_INVALID")
        self._prepare_snapshot_search_index(target["to_snapshot_id"])

        with self.run_store._transaction() as connection:
            user = self._active_user(connection, actor)
            self._require_permission(
                connection, actor, self.knowledge_base_id, "kb.publish",
                is_system_admin=bool(user["is_admin"]),
            )
            existing = connection.execute(
                """SELECT * FROM release_events
                   WHERE knowledge_base_id=? AND idempotency_key=?""",
                (self.knowledge_base_id,request.idempotency_key),
            ).fetchone()
            if existing is not None:
                same = (
                    existing["action"] == "rollback"
                    and existing["rollback_target_release_id"] == request.rollback_target_release_id
                    and existing["from_snapshot_id"] == request.expected_current_snapshot_id
                    and int(existing["base_release_sequence"] or 0) == request.expected_current_release_sequence
                    and existing["actor_principal_id"] == actor.principal_id
                    and existing["reason"] == request.reason
                )
                if not same:
                    raise IdempotencyConflict("Rollback 幂等键已用于不同请求。")
                head = connection.execute(
                    "SELECT * FROM knowledge_base_heads WHERE knowledge_base_id=?",
                    (self.knowledge_base_id,),
                ).fetchone()
                return {"release":self._public_release(existing),"head":dict(head),"created":False}

            current = connection.execute(
                "SELECT * FROM knowledge_base_heads WHERE knowledge_base_id=?",
                (self.knowledge_base_id,),
            ).fetchone()
            if (
                current is None
                or current["current_snapshot_id"] != request.expected_current_snapshot_id
                or int(current["release_sequence"]) != request.expected_current_release_sequence
            ):
                raise RunStateConflict(
                    "正式 Head 已变化，请刷新版本历史后重新发起回滚。",
                    "BASE_RELEASE_SEQUENCE_MISMATCH",
                )
            latest_target = connection.execute(
                """SELECT * FROM release_events
                   WHERE release_id=? AND knowledge_base_id=?""",
                (request.rollback_target_release_id,self.knowledge_base_id),
            ).fetchone()
            if latest_target is None or (
                latest_target["to_snapshot_id"] != target["to_snapshot_id"]
                or latest_target["target_visibility_manifest_id"] != target["target_visibility_manifest_id"]
            ):
                raise RunStateConflict("Rollback 目标 Release 绑定发生变化。", "VISIBILITY_MANIFEST_INVALID")
            if int(target["sequence"]) == int(current["release_sequence"]):
                raise RunStateConflict("当前 Release 已是回滚目标。", "ROLLBACK_NO_OP")

            sequence = int(current["release_sequence"]) + 1
            now = _timestamp()
            release_id = "release_" + uuid.uuid4().hex
            connection.execute(
                """INSERT INTO release_events (
                    release_id,knowledge_base_id,sequence,action,from_snapshot_id,
                    to_snapshot_id,target_visibility_manifest_id,rollback_target_release_id,
                    base_release_sequence,candidate_id,approval_id,idempotency_key,
                    actor_principal_id,reason,created_at
                ) VALUES (?,?,?,'rollback',?,?,?,?,?,NULL,NULL,?,?,?,?)""",
                (
                    release_id,self.knowledge_base_id,sequence,
                    current["current_snapshot_id"],target["to_snapshot_id"],
                    target["target_visibility_manifest_id"],request.rollback_target_release_id,
                    current["release_sequence"],request.idempotency_key,actor.principal_id,
                    request.reason,now,
                ),
            )
            cursor = connection.execute(
                """UPDATE knowledge_base_heads SET
                     current_snapshot_id=?,current_visibility_manifest_id=?,
                     release_sequence=?,status='published',updated_at=?,updated_by=?
                   WHERE knowledge_base_id=? AND current_snapshot_id=? AND release_sequence=?""",
                (
                    target["to_snapshot_id"],target["target_visibility_manifest_id"],
                    sequence,now,actor.principal_id,self.knowledge_base_id,
                    current["current_snapshot_id"],current["release_sequence"],
                ),
            )
            if cursor.rowcount != 1:
                raise RunStateConflict("正式 Head 并发变化，回滚事务已取消。", "BASE_RELEASE_SEQUENCE_MISMATCH")
            self._mark_other_candidates_stale(connection, None, actor)
            AuthorizationStore._audit(
                connection,actor,"knowledge_base.rollback","knowledge_base",
                self.knowledge_base_id,"changed",request.reason,
                {
                    "release_id":release_id,
                    "rollback_target_release_id":request.rollback_target_release_id,
                    "sequence":sequence,
                    "snapshot_id":target["to_snapshot_id"],
                    "visibility_manifest_id":target["target_visibility_manifest_id"],
                },
            )
            release = connection.execute(
                "SELECT * FROM release_events WHERE release_id=?",
                (release_id,),
            ).fetchone()
            head = connection.execute(
                "SELECT * FROM knowledge_base_heads WHERE knowledge_base_id=?",
                (self.knowledge_base_id,),
            ).fetchone()
            return {"release":self._public_release(release),"head":dict(head),"created":True}

    def list_releases(self, *, limit: int = 100) -> dict:
        if not 1 <= limit <= 500:
            raise ValueError("limit 必须在 1 到 500 之间")
        head = self.snapshot.get_head(self.knowledge_base_id)
        with self.run_store._connection() as connection:
            rows = connection.execute(
                """SELECT * FROM release_events WHERE knowledge_base_id=?
                   ORDER BY sequence DESC LIMIT ?""",
                (self.knowledge_base_id,limit),
            ).fetchall()
        return {
            "knowledge_base_id":self.knowledge_base_id,
            "head": {
                key: head[key] for key in (
                    "current_snapshot_id","current_visibility_manifest_id",
                    "release_sequence","status","updated_at","updated_by",
                )
            } if head else None,
            "releases":[self._public_release(row) for row in rows],
        }
