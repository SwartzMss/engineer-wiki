from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath, PureWindowsPath
from typing import Callable, Iterable

from .authorization import AuthorizationDenied, AuthorizationStore, Principal
from .production_models import ProductionJobCreateRequest
from .run_store import (
    IdempotencyConflict,
    RunNotFound,
    RunStateConflict,
    RunStore,
    _timestamp,
)


_HASH_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$")
_SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_WORKER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_REQUIRED_REPORTS = {"lint", "source_verification", "ai_review", "agent_runtime"}
_REPORT_STATUSES = {"PASS", "PARTIAL", "BLOCKED", "FAIL", "UNKNOWN", "NOT_RUN"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _valid_hash(value: str, field: str) -> str:
    if not isinstance(value, str) or not _HASH_RE.fullmatch(value):
        raise ValueError(f"{field} 必须是 64 位小写 SHA-256 或 sha256: 前缀形式")
    return value


def _safe_relative_path(value: str, field: str) -> str:
    path = PurePosixPath(value)
    windows_path = PureWindowsPath(value)
    if (
        not value
        or "\x00" in value
        or "\\" in value
        or path.is_absolute()
        or windows_path.is_absolute()
        or bool(windows_path.drive)
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise ValueError(f"{field} 必须是安全的相对路径")
    return value


class ProductionJobStore:
    """Durable Job / Attempt state machine sharing the Web RunStore SQLite database.

    The store owns control-plane metadata only. Workers never receive Artifact Store
    paths; Snapshot Service is responsible for producing and verifying frozen artifacts.
    """

    def __init__(
        self,
        run_store: RunStore,
        *,
        stop_verifier: Callable[[str, str], bool] | None = None,
    ) -> None:
        self.run_store = run_store
        self._stop_verifier = stop_verifier

    def _require_process_stopped(self, job_id: str, attempt_id: str) -> None:
        if self._stop_verifier is None or self._stop_verifier(job_id, attempt_id) is not True:
            raise RunStateConflict(
                "Supervisor 未独立确认旧 Worker / Agent 进程停止。",
                code="AGENT_STOP_NOT_CONFIRMED",
            )

    @staticmethod
    def _append_event(
        connection: sqlite3.Connection,
        *,
        job_id: str,
        event_type: str,
        status: str,
        message: str,
        level: str = "info",
        created_at: str | None = None,
    ) -> None:
        cursor = int(
            connection.execute(
                "SELECT COALESCE(MAX(cursor), 0) + 1 FROM job_events WHERE job_id = ?",
                (job_id,),
            ).fetchone()[0]
        )
        connection.execute(
            """INSERT INTO job_events
               (event_id,job_id,cursor,event_type,status,level,message,created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                f"job_evt_{uuid.uuid4().hex}",
                job_id,
                cursor,
                event_type,
                status,
                level,
                message[:500],
                created_at or _timestamp(),
            ),
        )

    @staticmethod
    def _get_job_row(
        connection: sqlite3.Connection,
        job_id: str,
        owner_id: str | None = None,
    ) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM production_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if row is None or (owner_id is not None and row["owner_id"] != owner_id):
            raise RunNotFound("Job 不存在")
        return row

    @staticmethod
    def _get_attempt_row(
        connection: sqlite3.Connection,
        attempt_id: str,
    ) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM job_attempts WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchone()
        if row is None:
            raise RunNotFound("Attempt 不存在")
        return row

    @staticmethod
    def _public_attempt(row: sqlite3.Row) -> dict:
        return {
            "attempt_id": row["attempt_id"],
            "attempt_no": row["attempt_no"],
            "attempt_generation": row["attempt_generation"],
            "lease_generation": row["lease_generation"],
            "worker_id": row["worker_id"],
            "lease_expires_at": row["lease_expires_at"],
            "workspace_relpath": row["workspace_relpath"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "started_at": row["started_at"],
            "completed_at": row["completed_at"],
            "error_message": row["error_message"],
        }

    @staticmethod
    def _public_job(row: sqlite3.Row) -> dict:
        return {
            "job_id": row["job_id"],
            "knowledge_base_id": row["knowledge_base_id"],
            "operation": row["operation"],
            "request": json.loads(row["request_json"]),
            "base_snapshot_id": row["base_snapshot_id"],
            "base_release_sequence": row["base_release_sequence"],
            "raw_source_ids": json.loads(row["raw_source_ids_json"]),
            "job_input_revision_set_id": row["job_input_revision_set_id"],
            "skill_fingerprint": row["skill_fingerprint"],
            "status": row["status"],
            "active_attempt_id": row["active_attempt_id"],
            "attempt_generation": row["attempt_generation"],
            "lease_generation": row["lease_generation"],
            "cancel_requested_at": row["cancel_requested_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "delivered_at": row["delivered_at"],
        }

    def _job_with_attempt(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
    ) -> dict:
        result = self._public_job(row)
        attempt = None
        if row["active_attempt_id"]:
            attempt_row = connection.execute(
                "SELECT * FROM job_attempts WHERE attempt_id = ?",
                (row["active_attempt_id"],),
            ).fetchone()
            if attempt_row is not None:
                attempt = self._public_attempt(attempt_row)
                process_rows = connection.execute(
                    """SELECT process_kind,state,COUNT(*) AS count FROM attempt_processes
                       WHERE attempt_id=? GROUP BY process_kind,state""",
                    (attempt_row["attempt_id"],),
                ).fetchall()
                counts = {
                    (row["process_kind"], row["state"]): int(row["count"])
                    for row in process_rows
                }
                total = sum(counts.values())
                active = sum(
                    count for (kind, state), count in counts.items() if state == "active"
                )
                worker_registered = any(
                    kind == "worker" and state in {"active", "stopped", "released"}
                    for kind, state in counts
                )
                if total == 0 or not worker_registered:
                    supervisor_state = "unregistered"
                elif active == 0:
                    supervisor_state = "stopped"
                elif active < total:
                    supervisor_state = "partially_stopped"
                else:
                    supervisor_state = "running"
                attempt["supervisor"] = {
                    "state": supervisor_state,
                    "registered_processes": total,
                    "active_processes": active,
                }
        result["active_attempt"] = attempt
        return result

    @staticmethod
    def _request_digest(
        request: ProductionJobCreateRequest,
        raw_source_ids: list[str],
        job_input_revision_set_id: str,
        skill_fingerprint: str,
    ) -> tuple[str, str, str]:
        request_payload = {
            "contract_version": request.contract_version,
            "knowledge_base_id": request.knowledge_base_id,
            "operation": request.operation,
            "request": request.request.model_dump(mode="json"),
        }
        request_json = json.dumps(
            request_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        pinned_payload = {
            "request": request_payload,
            "raw_source_ids": raw_source_ids,
            "job_input_revision_set_id": job_input_revision_set_id,
            "skill_fingerprint": skill_fingerprint,
        }
        digest = hashlib.sha256(
            json.dumps(
                pinned_payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        return request_json, digest, json.dumps(
            raw_source_ids,
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def create_job(
        self,
        request: ProductionJobCreateRequest,
        *,
        owner_id: str,
        raw_source_ids: Iterable[str],
        job_input_revision_set_id: str,
        skill_fingerprint: str,
        expected_base_snapshot_id: str | None = None,
        expected_base_release_sequence: int | None = None,
    ) -> tuple[dict, bool]:
        """Create a Job and its first Attempt, pinning the current published Head.

        Raw revisions and Skill fingerprints must be computed by trusted server-side
        services before calling this method; they are never accepted from a browser body.
        """
        revision_set_id = _valid_hash(job_input_revision_set_id, "job_input_revision_set_id")
        skill_id = _valid_hash(skill_fingerprint, "skill_fingerprint")
        if (expected_base_snapshot_id is None) != (expected_base_release_sequence is None):
            raise ValueError("expected_base_snapshot_id 和 expected_base_release_sequence 必须同时提供")
        expected_snapshot = (
            _valid_hash(expected_base_snapshot_id, "expected_base_snapshot_id")
            if expected_base_snapshot_id is not None else None
        )
        if expected_base_release_sequence is not None and (
            type(expected_base_release_sequence) is not int or expected_base_release_sequence < 1
        ):
            raise ValueError("expected_base_release_sequence 必须是正整数")
        source_ids = list(raw_source_ids)
        if len(source_ids) != len(set(source_ids)):
            raise ValueError("raw_source_ids 不能包含重复 ID")
        if not all(isinstance(item, str) and _SOURCE_ID_RE.fullmatch(item) for item in source_ids):
            raise ValueError("raw_source_ids 包含无效 Source ID")
        source_ids.sort()
        request_json, request_digest, source_ids_json = self._request_digest(
            request, source_ids, revision_set_id, skill_id
        )
        now = _timestamp()
        job_id = f"job_{uuid.uuid4().hex}"
        attempt_id = f"attempt_{uuid.uuid4().hex}"

        with self.run_store._transaction() as connection:
            existing = connection.execute(
                """SELECT * FROM production_jobs
                   WHERE owner_id=? AND knowledge_base_id=? AND operation=? AND idempotency_key=?""",
                (owner_id, request.knowledge_base_id, request.operation, request.idempotency_key),
            ).fetchone()
            if existing is not None:
                if existing["request_digest"] != request_digest:
                    raise IdempotencyConflict("相同 idempotency_key 已用于不同 Job 输入或固定版本")
                return self._job_with_attempt(connection, existing), False

            has_head_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_base_heads'"
            ).fetchone()
            if has_head_table is None:
                raise RunStateConflict(
                    "Knowledge Base 尚未建立正式 Head；必须先完成受控 Import。",
                    code="KB_NOT_IMPORTED",
                )
            head = connection.execute(
                """SELECT current_snapshot_id,release_sequence
                   FROM knowledge_base_heads WHERE knowledge_base_id=?""",
                (request.knowledge_base_id,),
            ).fetchone()
            if head is None:
                raise RunStateConflict(
                    "Knowledge Base 尚未建立正式 Head；必须先完成受控 Import。",
                    code="KB_NOT_IMPORTED",
                )
            if expected_snapshot is not None and (
                head["current_snapshot_id"] != expected_snapshot
                or int(head["release_sequence"]) != expected_base_release_sequence
            ):
                raise RunStateConflict(
                    "正式 Head 在 Raw Revision 固定期间已变化，请重新提交任务。",
                    code="HEAD_CHANGED",
                )
            base_snapshot_id = _valid_hash(head["current_snapshot_id"], "current_snapshot_id")
            base_release_sequence = int(head["release_sequence"])
            if base_release_sequence < 1:
                raise RunStateConflict("正式 Head 的 Release Sequence 无效", "HEAD_INVALID")

            connection.execute(
                """INSERT INTO production_jobs (
                    job_id,owner_id,knowledge_base_id,operation,idempotency_key,
                    request_digest,request_json,base_snapshot_id,base_release_sequence,
                    raw_source_ids_json,job_input_revision_set_id,skill_fingerprint,
                    status,active_attempt_id,attempt_generation,lease_generation,
                    created_at,updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job_id, owner_id, request.knowledge_base_id, request.operation,
                    request.idempotency_key, request_digest, request_json,
                    base_snapshot_id, base_release_sequence, source_ids_json,
                    revision_set_id, skill_id, "queued", attempt_id, 1, 0, now, now,
                ),
            )
            connection.execute(
                """INSERT INTO job_attempts (
                    attempt_id,job_id,attempt_no,attempt_generation,lease_generation,
                    workspace_relpath,status,created_at,updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    attempt_id, job_id, 1, 1, 0,
                    f"jobs/{job_id}/attempts/1/workspace", "queued", now, now,
                ),
            )
            self._append_event(
                connection,
                job_id=job_id,
                event_type="job.queued",
                status="queued",
                message="生产 Job 已创建，正式基线和输入版本已固定。",
                created_at=now,
            )
            row = self._get_job_row(connection, job_id, owner_id)
            return self._job_with_attempt(connection, row), True


    @staticmethod
    def _require_import_access(
        connection: sqlite3.Connection,
        actor: Principal,
        knowledge_base_id: str,
        raw_source_ids: list[str],
        *,
        requires_declassification: bool = False,
    ) -> None:
        user = connection.execute(
            "SELECT enabled FROM users WHERE user_id=?",
            (actor.user_id,),
        ).fetchone()
        if user is None or not user["enabled"]:
            raise AuthorizationDenied("authenticated")
        roles = connection.execute(
            """SELECT role FROM principal_kb_roles
               WHERE principal_id=? AND knowledge_base_id=?""",
            (actor.principal_id, knowledge_base_id),
        ).fetchall()
        if not any(
            "kb.import" in AuthorizationStore.ROLE_PERMISSIONS.get(row["role"], frozenset())
            for row in roles
        ):
            raise AuthorizationDenied("kb.import")
        if requires_declassification:
            grant = connection.execute(
                """SELECT 1 FROM principal_permissions
                   WHERE principal_id=? AND knowledge_base_id=?
                     AND permission='kb.declassify' AND revoked_at IS NULL""",
                (actor.principal_id, knowledge_base_id),
            ).fetchone()
            if grant is None:
                raise AuthorizationDenied("kb.declassify")
        for source_id in raw_source_ids:
            grant = connection.execute(
                """SELECT 1 FROM raw_source_grants
                   WHERE principal_id=? AND knowledge_base_id=? AND raw_source_id=?
                     AND permission='raw.read' AND revoked_at IS NULL""",
                (actor.principal_id, knowledge_base_id, source_id),
            ).fetchone()
            if grant is None:
                raise AuthorizationDenied("raw.read")

    def get_import_state(self, job_id: str, *, owner_id: str) -> dict:
        """Return the durable state of a platform-managed Import job."""
        with self.run_store._read_transaction() as connection:
            job = self._get_job_row(connection, job_id, owner_id)
            if job["operation"] != "import":
                raise RunStateConflict("Job 不是平台 Import Job。", "IMPORT_JOB_INVALID")
            candidate = connection.execute(
                "SELECT * FROM candidates WHERE job_id=?",
                (job_id,),
            ).fetchone()
            intent = connection.execute(
                """SELECT * FROM freeze_intents WHERE job_id=?
                   ORDER BY created_at DESC,intent_id DESC LIMIT 1""",
                (job_id,),
            ).fetchone()
            return {
                "job": self._job_with_attempt(connection, job),
                "candidate": dict(candidate) if candidate is not None else None,
                "intent": dict(intent) if intent is not None else None,
            }

    def begin_import_freeze(
        self,
        job_id: str,
        actor: Principal,
        *,
        raw_source_ids: Iterable[str],
        candidate_id: str,
        snapshot_id: str,
        requires_declassification: bool = False,
    ) -> dict:
        """Persist a PREPARING intent before copying a manually edited Wiki."""
        snapshot = _valid_hash(snapshot_id, "snapshot_id")
        if not re.fullmatch(r"candidate_[0-9a-f]{32}", candidate_id):
            raise ValueError("candidate_id 格式无效")
        source_ids = list(raw_source_ids)
        if len(source_ids) != len(set(source_ids)):
            raise ValueError("raw_source_ids 不能包含重复 ID")
        if not all(isinstance(item, str) and _SOURCE_ID_RE.fullmatch(item) for item in source_ids):
            raise ValueError("raw_source_ids 包含无效 Source ID")
        source_ids.sort()
        now_dt = _now()
        now = _timestamp(now_dt)
        lease_expires_at = _timestamp(now_dt + timedelta(seconds=120))
        worker_id = f"import-{uuid.uuid4().hex[:16]}"
        intent_id = f"freeze_{uuid.uuid4().hex}"
        with self.run_store._transaction() as connection:
            job = self._get_job_row(connection, job_id)
            if job["operation"] != "import" or job["owner_id"] != actor.principal_id:
                raise RunNotFound("Import Job 不存在")
            if json.loads(job["raw_source_ids_json"]) != source_ids:
                raise RunStateConflict("Import Job Raw Source 绑定不一致。", "IMPORT_BINDING_MISMATCH")
            self._require_import_access(
                connection, actor, job["knowledge_base_id"], source_ids,
                requires_declassification=requires_declassification,
            )
            candidate = connection.execute(
                "SELECT * FROM candidates WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if candidate is not None:
                return {"candidate": dict(candidate), "created": False}
            existing = connection.execute(
                """SELECT * FROM freeze_intents WHERE job_id=?
                   ORDER BY created_at DESC,intent_id DESC LIMIT 1""",
                (job_id,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["state"] in {"PREPARING", "FROZEN"}
                    and existing["candidate_id"] == candidate_id
                    and existing["snapshot_id"] == snapshot
                ):
                    existing_attempt = self._get_attempt_row(connection, existing["attempt_id"])
                    return {
                        "intent": dict(existing),
                        "worker_id": existing_attempt["worker_id"],
                        "created": False,
                    }
                raise RunStateConflict(
                    "该 Import Job 已有终态或不同绑定的 Freeze Intent；请使用新的幂等键重新导入。",
                    "IMPORT_INTENT_EXISTS",
                )
            if job["status"] != "queued" or job["cancel_requested_at"] is not None:
                raise RunStateConflict("Import Job 当前状态不允许冻结。", "IMPORT_JOB_NOT_QUEUED")
            head = connection.execute(
                """SELECT current_snapshot_id,release_sequence FROM knowledge_base_heads
                   WHERE knowledge_base_id=?""",
                (job["knowledge_base_id"],),
            ).fetchone()
            if (
                head is None
                or head["current_snapshot_id"] != job["base_snapshot_id"]
                or int(head["release_sequence"]) != int(job["base_release_sequence"])
            ):
                raise RunStateConflict(
                    "Published Head 已变化；请基于当前版本重新发起 Re-import。",
                    "HEAD_CHANGED",
                )
            attempt = self._get_attempt_row(connection, job["active_attempt_id"])
            if (
                attempt["status"] != "queued"
                or attempt["attempt_generation"] != job["attempt_generation"]
                or attempt["lease_generation"] != job["lease_generation"]
            ):
                raise RunStateConflict("Import Attempt 已失效。", "IMPORT_ATTEMPT_STALE")
            lease_generation = int(job["lease_generation"]) + 1
            connection.execute(
                """INSERT INTO freeze_intents (
                    intent_id,job_id,attempt_id,attempt_generation,lease_generation,
                    candidate_id,snapshot_id,state,created_at,updated_at
                ) VALUES (?,?,?,?,?,?,?,'PREPARING',?,?)""",
                (
                    intent_id, job_id, attempt["attempt_id"],
                    job["attempt_generation"], lease_generation,
                    candidate_id, snapshot, now, now,
                ),
            )
            connection.execute(
                "UPDATE production_jobs SET status='freezing',lease_generation=?,updated_at=? WHERE job_id=?",
                (lease_generation, now, job_id),
            )
            connection.execute(
                """UPDATE job_attempts SET status='freezing',worker_id=?,
                   lease_expires_at=?,lease_generation=?,updated_at=? WHERE attempt_id=?""",
                (worker_id, lease_expires_at, lease_generation, now, attempt["attempt_id"]),
            )
            self._append_event(
                connection,
                job_id=job_id,
                event_type="import.freeze_started",
                status="freezing",
                message="平台已固定人工 Wiki Re-import 基线，正在创建不可变 Candidate Snapshot。",
                created_at=now,
            )
            row = connection.execute(
                "SELECT * FROM freeze_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
            return {"intent": dict(row), "worker_id": worker_id, "created": True}

    def heartbeat_import_freeze(
        self,
        intent_id: str,
        actor: Principal,
        worker_id: str,
        *,
        raw_source_ids: Iterable[str],
        lease_seconds: int = 3600,
        requires_declassification: bool = False,
    ) -> bool:
        if not _WORKER_ID_RE.fullmatch(worker_id):
            raise ValueError("worker_id 格式无效")
        if not 5 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds 必须在 5 到 3600 秒之间")
        source_ids = list(raw_source_ids)
        if len(source_ids) != len(set(source_ids)):
            raise ValueError("raw_source_ids 不能包含重复 ID")
        source_ids.sort()
        with self.run_store._transaction() as connection:
            now_dt = _now()
            now = _timestamp(now_dt)
            expires = _timestamp(now_dt + timedelta(seconds=lease_seconds))
            intent = connection.execute(
                "SELECT * FROM freeze_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
            if intent is None or intent["state"] != "PREPARING":
                raise RunStateConflict("Import Freeze Intent 已不处于 PREPARING。", "FREEZE_INTENT_STALE")
            job = self._get_job_row(connection, intent["job_id"])
            if job["owner_id"] != actor.principal_id or job["operation"] != "import":
                raise RunNotFound("Import Job 不存在")
            self._require_import_access(
                connection, actor, job["knowledge_base_id"], source_ids,
                requires_declassification=requires_declassification,
            )
            attempt = self._get_attempt_row(connection, intent["attempt_id"])
            if (
                job["status"] != "freezing"
                or job["active_attempt_id"] != intent["attempt_id"]
                or job["attempt_generation"] != intent["attempt_generation"]
                or job["lease_generation"] != intent["lease_generation"]
                or attempt["status"] != "freezing"
                or attempt["worker_id"] != worker_id
                or attempt["lease_generation"] != intent["lease_generation"]
                or attempt["lease_expires_at"] is None
                or attempt["lease_expires_at"] <= now
            ):
                raise RunStateConflict("Import Freeze Lease 已过期或失效。", "IMPORT_LEASE_EXPIRED")
            connection.execute(
                "UPDATE job_attempts SET lease_expires_at=?,updated_at=? WHERE attempt_id=?",
                (expires, now, attempt["attempt_id"]),
            )
            connection.execute(
                "UPDATE production_jobs SET updated_at=? WHERE job_id=?",
                (now, job["job_id"]),
            )
            return True

    def mark_import_frozen(
        self,
        intent_id: str,
        actor: Principal,
        *,
        raw_source_ids: Iterable[str],
        worker_id: str,
        snapshot_id: str,
        candidate_evidence_revision_set_id: str,
        dependency_manifest_id: str,
        visibility_manifest_id: str,
        requires_declassification: bool = False,
    ) -> dict:
        snapshot = _valid_hash(snapshot_id, "snapshot_id")
        evidence_set = _valid_hash(
            candidate_evidence_revision_set_id, "candidate_evidence_revision_set_id"
        )
        dependency = _valid_hash(dependency_manifest_id, "dependency_manifest_id")
        visibility = _valid_hash(visibility_manifest_id, "visibility_manifest_id")
        source_ids = list(raw_source_ids)
        if len(source_ids) != len(set(source_ids)):
            raise ValueError("raw_source_ids 不能包含重复 ID")
        source_ids.sort()
        now = _timestamp()
        with self.run_store._transaction() as connection:
            intent = connection.execute(
                "SELECT * FROM freeze_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
            if intent is None:
                raise RunNotFound("Import Freeze Intent 不存在")
            job = self._get_job_row(connection, intent["job_id"])
            if job["operation"] != "import" or job["owner_id"] != actor.principal_id:
                raise RunNotFound("Import Job 不存在")
            if json.loads(job["raw_source_ids_json"]) != source_ids:
                raise RunStateConflict("Import Job Raw Source 绑定不一致。", "IMPORT_BINDING_MISMATCH")
            self._require_import_access(
                connection, actor, job["knowledge_base_id"], source_ids,
                requires_declassification=requires_declassification,
            )
            expected = {
                "snapshot_id": snapshot,
                "candidate_evidence_revision_set_id": evidence_set,
                "dependency_manifest_id": dependency,
                "visibility_manifest_id": visibility,
            }
            if intent["state"] == "FROZEN":
                if any(intent[key] != value for key, value in expected.items()):
                    raise RunStateConflict("FROZEN Import Intent 绑定不一致。", "IMPORT_BINDING_MISMATCH")
                return dict(intent)
            if intent["state"] != "PREPARING":
                raise RunStateConflict("Import Freeze Intent 不再处于 PREPARING。", "FREEZE_INTENT_STALE")
            attempt = self._get_attempt_row(connection, intent["attempt_id"])
            if (
                job["status"] != "freezing"
                or job["cancel_requested_at"] is not None
                or job["active_attempt_id"] != intent["attempt_id"]
                or job["attempt_generation"] != intent["attempt_generation"]
                or job["lease_generation"] != intent["lease_generation"]
                or attempt["status"] != "freezing"
                or attempt["worker_id"] != worker_id
                or attempt["lease_expires_at"] is None
                or attempt["lease_expires_at"] <= now
                or attempt["attempt_generation"] != intent["attempt_generation"]
                or attempt["lease_generation"] != intent["lease_generation"]
                or intent["snapshot_id"] != snapshot
            ):
                raise RunStateConflict("Import Job / Attempt 已变化，拒绝冻结旧 Candidate。", "FREEZE_INTENT_STALE")
            head = connection.execute(
                """SELECT current_snapshot_id,release_sequence FROM knowledge_base_heads
                   WHERE knowledge_base_id=?""",
                (job["knowledge_base_id"],),
            ).fetchone()
            if (
                head is None
                or head["current_snapshot_id"] != job["base_snapshot_id"]
                or int(head["release_sequence"]) != int(job["base_release_sequence"])
            ):
                raise RunStateConflict("Published Head 在 Re-import 冻结期间发生变化。", "HEAD_CHANGED")
            connection.execute(
                """UPDATE freeze_intents SET candidate_evidence_revision_set_id=?,
                   dependency_manifest_id=?,visibility_manifest_id=?,state='FROZEN',
                   updated_at=? WHERE intent_id=? AND state='PREPARING'""",
                (evidence_set, dependency, visibility, now, intent_id),
            )
            self._append_event(
                connection,
                job_id=job["job_id"],
                event_type="import.snapshot_frozen",
                status="freezing",
                message="人工 Wiki 已冻结为不可变 Candidate Snapshot，等待报告核验与审核。",
                created_at=now,
            )
            row = connection.execute(
                "SELECT * FROM freeze_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
            return dict(row)


    def abort_interrupted_import_preparing(self) -> int:
        """Fence and abort Import snapshots whose API-side freeze lease expired."""
        now = _timestamp()
        with self.run_store._transaction() as connection:
            rows = connection.execute(
                """SELECT i.intent_id,i.job_id,i.attempt_id
                   FROM freeze_intents i
                   JOIN production_jobs j ON j.job_id=i.job_id
                   JOIN job_attempts a ON a.attempt_id=i.attempt_id
                   WHERE i.state='PREPARING' AND j.operation='import'
                     AND j.status='interrupted' AND a.status='interrupted'"""
            ).fetchall()
            for row in rows:
                connection.execute(
                    "UPDATE freeze_intents SET state='ABORTED',updated_at=? WHERE intent_id=?",
                    (now, row["intent_id"]),
                )
                connection.execute(
                    "UPDATE production_jobs SET status='failed',updated_at=? WHERE job_id=?",
                    (now, row["job_id"]),
                )
                connection.execute(
                    """UPDATE job_attempts SET status='failed',completed_at=?,updated_at=?,
                       lease_expires_at=NULL,error_message=? WHERE attempt_id=?""",
                    (now, now, "Re-import API Freeze Lease expired before Snapshot became FROZEN.",
                     row["attempt_id"]),
                )
                self._append_event(
                    connection,
                    job_id=row["job_id"],
                    event_type="import.freeze_aborted",
                    status="failed",
                    level="error",
                    message="Re-import Freeze Lease 已过期；PREPARING Intent 已安全终止，原 Published Head 未改变。",
                    created_at=now,
                )
            return len(rows)

    def abort_import_freeze(self, intent_id: str, reason: str) -> bool:
        now = _timestamp()
        with self.run_store._transaction() as connection:
            intent = connection.execute(
                "SELECT * FROM freeze_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
            if intent is None or intent["state"] != "PREPARING":
                return False
            job = self._get_job_row(connection, intent["job_id"])
            attempt = self._get_attempt_row(connection, intent["attempt_id"])
            connection.execute(
                "UPDATE freeze_intents SET state='ABORTED',updated_at=? WHERE intent_id=?",
                (now, intent_id),
            )
            if job["status"] in {"freezing", "interrupted"} and job["active_attempt_id"] == intent["attempt_id"]:
                connection.execute(
                    "UPDATE production_jobs SET status='failed',updated_at=? WHERE job_id=?",
                    (now, job["job_id"]),
                )
            if attempt["status"] in {"freezing", "interrupted"}:
                connection.execute(
                    """UPDATE job_attempts SET status='failed',completed_at=?,updated_at=?,
                       lease_expires_at=NULL,error_message=? WHERE attempt_id=?""",
                    (now, now, reason[:500], attempt["attempt_id"]),
                )
            self._append_event(
                connection,
                job_id=job["job_id"],
                event_type="import.freeze_aborted",
                status="failed",
                level="error",
                message=reason or "Import Snapshot 冻结失败。",
                created_at=now,
            )
            return True

    def get_job(self, job_id: str, *, owner_id: str) -> dict:
        with self.run_store._read_transaction() as connection:
            row = self._get_job_row(connection, job_id, owner_id)
            return self._job_with_attempt(connection, row)

    def list_jobs(
        self,
        knowledge_base_id: str,
        *,
        owner_id: str,
        limit: int = 50,
    ) -> list[dict]:
        if not 1 <= limit <= 100:
            raise ValueError("limit 必须在 1 到 100 之间")
        with self.run_store._read_transaction() as connection:
            rows = connection.execute(
                """SELECT * FROM production_jobs
                   WHERE owner_id=? AND knowledge_base_id=?
                   ORDER BY created_at DESC,job_id DESC LIMIT ?""",
                (owner_id, knowledge_base_id, limit),
            ).fetchall()
            return [self._job_with_attempt(connection, row) for row in rows]

    def list_events(
        self,
        job_id: str,
        *,
        owner_id: str,
        cursor: int = 0,
        limit: int = 100,
    ) -> dict:
        if cursor < 0 or not 1 <= limit <= 500:
            raise ValueError("cursor 或 limit 超出允许范围")
        with self.run_store._read_transaction() as connection:
            self._get_job_row(connection, job_id, owner_id)
            rows = connection.execute(
                """SELECT cursor,event_type,status,level,message,created_at
                   FROM job_events WHERE job_id=? AND cursor>?
                   ORDER BY cursor LIMIT ?""",
                (job_id, cursor, limit + 1),
            ).fetchall()
            has_more = len(rows) > limit
            selected = rows[:limit]
            next_cursor = selected[-1]["cursor"] if selected else cursor
            return {
                "events": [dict(row) for row in selected],
                "next_cursor": next_cursor,
                "has_more": has_more,
            }

    def announce_worker(self, worker_id: str, *, ttl_seconds: int = 20) -> None:
        if not _WORKER_ID_RE.fullmatch(worker_id):
            raise ValueError("worker_id 格式无效")
        if not 5 <= ttl_seconds <= 300:
            raise ValueError("ttl_seconds 必须在 5 到 300 秒之间")
        with self.run_store._transaction() as connection:
            expires = _timestamp(_now() + timedelta(seconds=ttl_seconds))
            connection.execute(
                """INSERT INTO production_workers (worker_id,expires_at)
                   VALUES (?,?)
                   ON CONFLICT(worker_id) DO UPDATE SET expires_at=excluded.expires_at""",
                (worker_id, expires),
            )

    def withdraw_worker(self, worker_id: str) -> None:
        with self.run_store._transaction() as connection:
            connection.execute(
                "DELETE FROM production_workers WHERE worker_id=?",
                (worker_id,),
            )

    def worker_available(self, worker_id: str | None = None) -> bool:
        now = _timestamp()
        with self.run_store._connection() as connection:
            if worker_id is None:
                row = connection.execute(
                    "SELECT 1 FROM production_workers WHERE expires_at>? LIMIT 1",
                    (now,),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT 1 FROM production_workers WHERE worker_id=? AND expires_at>?",
                    (worker_id, now),
                ).fetchone()
        return row is not None

    def claim_next_job(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 120,
        process_identity: dict | None = None,
    ) -> dict | None:
        if not _WORKER_ID_RE.fullmatch(worker_id):
            raise ValueError("worker_id 格式无效")
        if not 5 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds 必须在 5 到 3600 秒之间")
        with self.run_store._transaction() as connection:
            now_dt = _now()
            now = _timestamp(now_dt)
            expires = _timestamp(now_dt + timedelta(seconds=lease_seconds))
            row = connection.execute(
                """SELECT j.* FROM production_jobs j
                   JOIN job_attempts a ON a.attempt_id=j.active_attempt_id
                   WHERE j.status='queued' AND j.operation IN ('ingest','update')
                     AND a.status='queued'
                   ORDER BY j.created_at,j.job_id LIMIT 1"""
            ).fetchone()
            if row is None:
                return None
            attempt = self._get_attempt_row(connection, row["active_attempt_id"])
            lease_generation = int(row["lease_generation"]) + 1
            connection.execute(
                """UPDATE job_attempts SET worker_id=?,lease_expires_at=?,
                   lease_generation=?,status='claimed',updated_at=?
                   WHERE attempt_id=? AND status='queued'""",
                (worker_id, expires, lease_generation, now, attempt["attempt_id"]),
            )
            connection.execute(
                """UPDATE production_jobs SET status='claimed',lease_generation=?,updated_at=?
                   WHERE job_id=? AND status='queued'""",
                (lease_generation, now, row["job_id"]),
            )
            if process_identity is not None:
                pid = process_identity.get("pid")
                process_group_id = process_identity.get("process_group_id")
                process_start_time = process_identity.get("process_start_time")
                if (
                    not isinstance(pid, int) or pid <= 0
                    or process_group_id is not None
                    and (not isinstance(process_group_id, int) or process_group_id <= 0)
                    or not isinstance(process_start_time, (int, float))
                    or process_start_time <= 0
                ):
                    raise ValueError("Worker process identity 无效")
                connection.execute(
                    """INSERT INTO attempt_processes (
                        process_id,attempt_id,process_kind,pid,process_group_id,
                        process_start_time,state,created_at
                    ) VALUES (?,?, 'worker',?,?,?,'active',?)""",
                    (
                        "process_" + uuid.uuid4().hex,
                        attempt["attempt_id"],
                        pid,
                        process_group_id,
                        float(process_start_time),
                        now,
                    ),
                )
            self._append_event(
                connection,
                job_id=row["job_id"],
                event_type="job.claimed",
                status="claimed",
                message=f"Production Worker {worker_id} 已领取 Attempt。",
                created_at=now,
            )
            claimed = self._job_with_attempt(
                connection, self._get_job_row(connection, row["job_id"])
            )
            claimed["owner_id"] = row["owner_id"]
            return claimed

    def _require_lease(
        self,
        connection: sqlite3.Connection,
        *,
        job_id: str,
        attempt_id: str,
        worker_id: str,
        attempt_generation: int,
        lease_generation: int,
        allowed_statuses: set[str],
    ) -> tuple[sqlite3.Row, sqlite3.Row]:
        job = self._get_job_row(connection, job_id)
        attempt = self._get_attempt_row(connection, attempt_id)
        now = _timestamp()
        if (
            job["active_attempt_id"] != attempt_id
            or job["attempt_generation"] != attempt_generation
            or job["lease_generation"] != lease_generation
            or attempt["job_id"] != job_id
            or attempt["attempt_generation"] != attempt_generation
            or attempt["lease_generation"] != lease_generation
            or attempt["worker_id"] != worker_id
            or attempt["lease_expires_at"] is None
            or attempt["lease_expires_at"] <= now
            or job["status"] not in allowed_statuses
            or attempt["status"] not in allowed_statuses
        ):
            raise RunStateConflict(
                "Job Attempt Lease 已失效，或 fencing token / 状态不匹配。",
                code="JOB_LEASE_LOST",
            )
        return job, attempt

    def heartbeat(
        self,
        job_id: str,
        attempt_id: str,
        worker_id: str,
        *,
        attempt_generation: int,
        lease_generation: int,
        lease_seconds: int = 120,
    ) -> dict:
        if not 5 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds 必须在 5 到 3600 秒之间")
        with self.run_store._transaction() as connection:
            now_dt = _now()
            now = _timestamp(now_dt)
            expires = _timestamp(now_dt + timedelta(seconds=lease_seconds))
            self._require_lease(
                connection,
                job_id=job_id,
                attempt_id=attempt_id,
                worker_id=worker_id,
                attempt_generation=attempt_generation,
                lease_generation=lease_generation,
                allowed_statuses={
                    "claimed", "running", "validating", "freezing", "cancel_requested"
                },
            )
            connection.execute(
                "UPDATE job_attempts SET lease_expires_at=?,updated_at=? WHERE attempt_id=?",
                (expires, now, attempt_id),
            )
            connection.execute(
                "UPDATE production_jobs SET updated_at=? WHERE job_id=?",
                (now, job_id),
            )
            return self._job_with_attempt(connection, self._get_job_row(connection, job_id))

    def mark_running(
        self,
        job_id: str,
        attempt_id: str,
        worker_id: str,
        *,
        attempt_generation: int,
        lease_generation: int,
    ) -> dict:
        now = _timestamp()
        with self.run_store._transaction() as connection:
            job, attempt = self._require_lease(
                connection,
                job_id=job_id,
                attempt_id=attempt_id,
                worker_id=worker_id,
                attempt_generation=attempt_generation,
                lease_generation=lease_generation,
                allowed_statuses={"claimed", "running"},
            )
            if job["status"] == "running":
                return self._job_with_attempt(connection, job)
            connection.execute(
                """UPDATE job_attempts SET status='running',started_at=?,updated_at=?
                   WHERE attempt_id=?""",
                (now, now, attempt_id),
            )
            connection.execute(
                "UPDATE production_jobs SET status='running',updated_at=? WHERE job_id=?",
                (now, job_id),
            )
            self._append_event(
                connection,
                job_id=job_id,
                event_type="job.started",
                status="running",
                message="Production Worker 已开始执行 Attempt。",
                created_at=now,
            )
            return self._job_with_attempt(connection, self._get_job_row(connection, job_id))

    def set_phase(
        self,
        job_id: str,
        attempt_id: str,
        worker_id: str,
        *,
        attempt_generation: int,
        lease_generation: int,
        phase: str,
        message: str,
    ) -> dict:
        transitions = {"validating": "running", "freezing": "validating"}
        if phase not in transitions:
            raise ValueError("phase 仅允许 validating 或 freezing")
        if not message.strip() or len(message) > 500:
            raise ValueError("message 必须为 1 到 500 个字符")
        now = _timestamp()
        with self.run_store._transaction() as connection:
            job, _ = self._require_lease(
                connection,
                job_id=job_id,
                attempt_id=attempt_id,
                worker_id=worker_id,
                attempt_generation=attempt_generation,
                lease_generation=lease_generation,
                allowed_statuses={"running", "validating", "freezing"},
            )
            expected = transitions[phase]
            if job["status"] not in {expected, phase}:
                raise RunStateConflict(
                    f"不能从 {job['status']} 转换到 {phase}",
                    code="JOB_STATE_CONFLICT",
                )
            if job["status"] != phase:
                connection.execute(
                    "UPDATE production_jobs SET status=?,updated_at=? WHERE job_id=?",
                    (phase, now, job_id),
                )
                connection.execute(
                    "UPDATE job_attempts SET status=?,updated_at=? WHERE attempt_id=?",
                    (phase, now, attempt_id),
                )
            self._append_event(
                connection,
                job_id=job_id,
                event_type=f"job.{phase}",
                status=phase,
                message=message,
                created_at=now,
            )
            return self._job_with_attempt(connection, self._get_job_row(connection, job_id))

    def append_progress(
        self,
        job_id: str,
        attempt_id: str,
        worker_id: str,
        *,
        attempt_generation: int,
        lease_generation: int,
        message: str,
        level: str = "info",
    ) -> dict:
        if not message.strip() or len(message) > 500:
            raise ValueError("message 必须为 1 到 500 个字符")
        if level not in {"info", "warning", "error"}:
            raise ValueError("level 无效")
        now = _timestamp()
        with self.run_store._transaction() as connection:
            job, _ = self._require_lease(
                connection,
                job_id=job_id,
                attempt_id=attempt_id,
                worker_id=worker_id,
                attempt_generation=attempt_generation,
                lease_generation=lease_generation,
                allowed_statuses={
                    "claimed", "running", "validating", "freezing", "cancel_requested"
                },
            )
            connection.execute(
                "UPDATE production_jobs SET updated_at=? WHERE job_id=?",
                (now, job_id),
            )
            connection.execute(
                "UPDATE job_attempts SET updated_at=? WHERE attempt_id=?",
                (now, attempt_id),
            )
            self._append_event(
                connection,
                job_id=job_id,
                event_type="job.progress",
                status=job["status"],
                message=message,
                level=level,
                created_at=now,
            )
            return self._job_with_attempt(connection, self._get_job_row(connection, job_id))

    def fail_job(
        self,
        job_id: str,
        attempt_id: str,
        worker_id: str,
        *,
        attempt_generation: int,
        lease_generation: int,
        message: str,
    ) -> dict:
        if not message.strip() or len(message) > 500:
            raise ValueError("message 必须为 1 到 500 个字符")
        now = _timestamp()
        with self.run_store._transaction() as connection:
            self._require_lease(
                connection,
                job_id=job_id,
                attempt_id=attempt_id,
                worker_id=worker_id,
                attempt_generation=attempt_generation,
                lease_generation=lease_generation,
                allowed_statuses={"claimed", "running", "validating", "freezing"},
            )
            active_intent = connection.execute(
                """SELECT 1 FROM freeze_intents
                   WHERE job_id=? AND state='FROZEN' LIMIT 1""",
                (job_id,),
            ).fetchone()
            if active_intent is not None:
                raise RunStateConflict(
                    "已冻结的 Candidate 必须由 Reconciler 仲裁，不能直接标记 Job 失败。",
                    code="FROZEN_INTENT_PENDING",
                )
            connection.execute(
                """UPDATE freeze_intents SET state='ABORTED',updated_at=?
                   WHERE job_id=? AND state='PREPARING'""",
                (now, job_id),
            )
            connection.execute(
                """UPDATE production_jobs SET status='failed',updated_at=?
                   WHERE job_id=?""",
                (now, job_id),
            )
            connection.execute(
                """UPDATE job_attempts SET status='failed',completed_at=?,updated_at=?,
                   lease_expires_at=NULL,error_message=? WHERE attempt_id=?""",
                (now, now, message, attempt_id),
            )
            self._append_event(
                connection,
                job_id=job_id,
                event_type="job.failed",
                status="failed",
                message=message,
                level="error",
                created_at=now,
            )
            return self._job_with_attempt(connection, self._get_job_row(connection, job_id))

    def request_cancel(self, job_id: str, *, owner_id: str) -> dict:
        now = _timestamp()
        with self.run_store._transaction() as connection:
            job = self._get_job_row(connection, job_id, owner_id)
            if job["status"] == "delivered":
                raise RunStateConflict(
                    "Candidate 已交付，不能取消已完成的 Job。",
                    code="ALREADY_DELIVERED",
                )
            if job["status"] == "cancelled":
                return self._job_with_attempt(connection, job)
            if job["cancel_requested_at"] is not None:
                return self._job_with_attempt(connection, job)
            if job["status"] == "queued":
                connection.execute(
                    "UPDATE production_jobs SET status='cancelled',cancel_requested_at=?,updated_at=? WHERE job_id=?",
                    (now, now, job_id),
                )
                connection.execute(
                    """UPDATE job_attempts SET status='cancelled',completed_at=?,updated_at=?
                       WHERE attempt_id=?""",
                    (now, now, job["active_attempt_id"]),
                )
                self._append_event(
                    connection,
                    job_id=job_id,
                    event_type="job.cancelled",
                    status="cancelled",
                    message="Job 尚未领取，已直接取消。",
                    created_at=now,
                )
            elif job["status"] in {"claimed", "running", "validating", "freezing"}:
                connection.execute(
                    """UPDATE production_jobs SET status='cancel_requested',
                       cancel_requested_at=?,updated_at=? WHERE job_id=?""",
                    (now, now, job_id),
                )
                connection.execute(
                    "UPDATE job_attempts SET status='cancel_requested',updated_at=? WHERE attempt_id=?",
                    (now, job["active_attempt_id"]),
                )
                self._append_event(
                    connection,
                    job_id=job_id,
                    event_type="job.cancel_requested",
                    status="cancel_requested",
                    message="已记录取消请求；必须等待 Worker / Agent 确认停止。",
                    level="warning",
                    created_at=now,
                )
            elif job["status"] == "interrupted":
                connection.execute(
                    """UPDATE production_jobs SET cancel_requested_at=?,updated_at=?
                       WHERE job_id=?""",
                    (now, now, job_id),
                )
                self._append_event(
                    connection,
                    job_id=job_id,
                    event_type="job.cancel_requested",
                    status="interrupted",
                    message="任务已中断；取消请求等待进程停止确认。",
                    level="warning",
                    created_at=now,
                )
            else:
                raise RunStateConflict(
                    "当前 Job 状态不允许取消。",
                    code="JOB_NOT_CANCELLABLE",
                )
            return self._job_with_attempt(connection, self._get_job_row(connection, job_id))

    def acknowledge_cancel(
        self,
        job_id: str,
        attempt_id: str,
        worker_id: str,
        *,
        attempt_generation: int,
        lease_generation: int,
    ) -> dict:
        now = _timestamp()
        with self.run_store._transaction() as connection:
            self._require_lease(
                connection,
                job_id=job_id,
                attempt_id=attempt_id,
                worker_id=worker_id,
                attempt_generation=attempt_generation,
                lease_generation=lease_generation,
                allowed_statuses={"cancel_requested"},
            )
            connection.execute(
                """UPDATE freeze_intents SET state='ABORTED',updated_at=?
                   WHERE job_id=? AND state IN ('PREPARING','FROZEN')""",
                (now, job_id),
            )
            connection.execute(
                """UPDATE production_jobs SET status='cancelled',updated_at=?
                   WHERE job_id=?""",
                (now, job_id),
            )
            connection.execute(
                """UPDATE job_attempts SET status='cancelled',completed_at=?,updated_at=?,
                   lease_expires_at=NULL WHERE attempt_id=?""",
                (now, now, attempt_id),
            )
            self._append_event(
                connection,
                job_id=job_id,
                event_type="job.cancelled",
                status="cancelled",
                message="Worker / Agent 已在安全检查点确认停止。",
                created_at=now,
            )
            return self._job_with_attempt(connection, self._get_job_row(connection, job_id))

    def finalize_cancel_after_stop(
        self,
        job_id: str,
        *,
        owner_id: str,
    ) -> dict:
        """Supervisor-only completion after independently confirming process exit."""
        with self.run_store._connection() as connection:
            observed = self._get_job_row(connection, job_id, owner_id)
            if observed["status"] != "interrupted" or observed["cancel_requested_at"] is None:
                raise RunStateConflict(
                    "只有已中断且存在取消请求的 Job 才能执行停止确认。",
                    code="JOB_STATE_CONFLICT",
                )
            observed_attempt_id = observed["active_attempt_id"]
        self._require_process_stopped(job_id, observed_attempt_id)

        now = _timestamp()
        with self.run_store._transaction() as connection:
            job = self._get_job_row(connection, job_id, owner_id)
            if (
                job["status"] != "interrupted"
                or job["cancel_requested_at"] is None
                or job["active_attempt_id"] != observed_attempt_id
            ):
                raise RunStateConflict(
                    "停止确认期间 Job 状态已变化，拒绝完成取消。",
                    code="JOB_STATE_CONFLICT",
                )
            connection.execute(
                """UPDATE freeze_intents SET state='ABORTED',updated_at=?
                   WHERE job_id=? AND state IN ('PREPARING','FROZEN')""",
                (now, job_id),
            )
            connection.execute(
                "UPDATE production_jobs SET status='cancelled',updated_at=? WHERE job_id=?",
                (now, job_id),
            )
            connection.execute(
                """UPDATE job_attempts SET status='cancelled',completed_at=?,updated_at=?,
                   lease_expires_at=NULL WHERE attempt_id=?""",
                (now, now, observed_attempt_id),
            )
            self._append_event(
                connection,
                job_id=job_id,
                event_type="job.cancelled",
                status="cancelled",
                message="Supervisor 已确认旧 Worker / Agent 进程停止。",
                created_at=now,
            )
            return self._job_with_attempt(connection, self._get_job_row(connection, job_id))

    def interrupt_expired_leases(self, *, now: datetime | None = None) -> int:
        current = _timestamp(now)
        with self.run_store._connection() as connection:
            expired = connection.execute(
                """SELECT j.job_id FROM production_jobs j
                   JOIN job_attempts a ON a.attempt_id=j.active_attempt_id
                   WHERE j.status IN (
                       'claimed','running','validating','freezing','cancel_requested'
                   ) AND a.lease_expires_at IS NOT NULL AND a.lease_expires_at<=?""",
                (current,),
            ).fetchall()
        if not expired:
            return 0
        with self.run_store._transaction() as connection:
            rows = connection.execute(
                """SELECT j.job_id,j.status FROM production_jobs j
                   JOIN job_attempts a ON a.attempt_id=j.active_attempt_id
                   WHERE j.status IN (
                       'claimed','running','validating','freezing','cancel_requested'
                   ) AND a.lease_expires_at IS NOT NULL AND a.lease_expires_at<=?""",
                (current,),
            ).fetchall()
            for row in rows:
                job_id = row["job_id"]
                connection.execute(
                    """UPDATE production_jobs SET status='interrupted',updated_at=?
                       WHERE job_id=?""",
                    (current, job_id),
                )
                connection.execute(
                    """UPDATE job_attempts SET status='interrupted',updated_at=?,
                       lease_expires_at=NULL,
                       error_message=COALESCE(
                           error_message,
                           'Worker Lease 已过期；必须由 Supervisor 确认旧 Worker / Agent 进程树停止。'
                       )
                       WHERE attempt_id=(
                           SELECT active_attempt_id FROM production_jobs WHERE job_id=?
                       )""",
                    (current, job_id),
                )
                self._append_event(
                    connection,
                    job_id=job_id,
                    event_type="job.interrupted",
                    status="interrupted",
                    message="Worker Lease 已过期；必须先确认旧 Agent 停止，再决定恢复或重试。",
                    level="warning",
                    created_at=current,
                )
            return len(rows)

    def register_reconciliation_process(
        self,
        intent_id: str,
        *,
        process_kind: str,
        pid: int,
        process_group_id: int | None,
        process_start_time: float,
    ) -> str:
        """Register a Reconciler or its ACP Agent without borrowing an expired lease."""
        if process_kind not in {"reconciler", "agent"}:
            raise ValueError("reconciliation process_kind 仅允许 reconciler 或 agent")
        if not isinstance(pid, int) or pid <= 0:
            raise ValueError("pid 必须为正整数")
        if process_group_id is not None and (
            not isinstance(process_group_id, int) or process_group_id <= 0
        ):
            raise ValueError("process_group_id 必须为正整数或 None")
        if not isinstance(process_start_time, (int, float)) or process_start_time <= 0:
            raise ValueError("process_start_time 必须为正数")
        process_id = "process_" + uuid.uuid4().hex
        now = _timestamp()
        with self.run_store._transaction() as connection:
            intent = connection.execute(
                """SELECT i.attempt_id,i.state,j.operation,j.status,j.active_attempt_id,
                          j.cancel_requested_at
                   FROM freeze_intents i
                   JOIN production_jobs j ON j.job_id=i.job_id
                   WHERE i.intent_id=?""",
                (intent_id,),
            ).fetchone()
            allowed_statuses = (
                {"freezing", "interrupted"}
                if intent is not None and intent["operation"] == "import"
                else {"interrupted"}
            )
            if (
                intent is None
                or intent["state"] != "FROZEN"
                or intent["status"] not in allowed_statuses
                or intent["active_attempt_id"] != intent["attempt_id"]
                or intent["cancel_requested_at"] is not None
            ):
                raise RunStateConflict(
                    "Freeze Intent 已取消、失效或不再属于当前 Attempt。",
                    code="FREEZE_INTENT_STALE",
                )
            active_reconciler = connection.execute(
                """SELECT 1 FROM attempt_processes
                   WHERE attempt_id=? AND process_kind='reconciler' AND state='active'
                   LIMIT 1""",
                (intent["attempt_id"],),
            ).fetchone()
            if process_kind == "reconciler" and active_reconciler is not None:
                raise RunStateConflict(
                    "该 Attempt 已有活动 Reconciler，拒绝并发接管。",
                    code="RECONCILER_ALREADY_ACTIVE",
                )
            try:
                connection.execute(
                    """INSERT INTO attempt_processes (
                        process_id,attempt_id,process_kind,pid,process_group_id,
                        process_start_time,state,created_at
                    ) VALUES (?,?,?,?,?,?,'active',?)""",
                    (
                        process_id, intent["attempt_id"], process_kind, pid,
                        process_group_id, float(process_start_time), now,
                    ),
                )
            except sqlite3.IntegrityError as error:
                if process_kind == "reconciler":
                    raise RunStateConflict(
                        "该 Attempt 已有活动 Reconciler，拒绝并发接管。",
                        code="RECONCILER_ALREADY_ACTIVE",
                    ) from error
                raise
        return process_id

    def release_reconciliation_process(
        self,
        attempt_id: str,
        *,
        pid: int,
        process_start_time: float,
    ) -> None:
        """Mark a Reconciler as having relinquished this Intent, not as OS-exited."""
        now = _timestamp()
        with self.run_store._transaction() as connection:
            connection.execute(
                """UPDATE attempt_processes SET state='released',stopped_at=?
                   WHERE attempt_id=? AND process_kind='reconciler' AND pid=?
                     AND process_start_time=? AND state='active'""",
                (now, attempt_id, pid, float(process_start_time)),
            )

    def register_attempt_process(
        self,
        job_id: str,
        attempt_id: str,
        worker_id: str,
        *,
        attempt_generation: int,
        lease_generation: int,
        process_kind: str,
        pid: int,
        process_group_id: int | None,
        process_start_time: float,
    ) -> str:
        if process_kind not in {"worker", "reconciler", "agent"}:
            raise ValueError("process_kind 仅允许 worker、reconciler 或 agent")
        if not isinstance(pid, int) or pid <= 0:
            raise ValueError("pid 必须为正整数")
        if process_group_id is not None and (
            not isinstance(process_group_id, int) or process_group_id <= 0
        ):
            raise ValueError("process_group_id 必须为正整数或 None")
        if not isinstance(process_start_time, (int, float)) or process_start_time <= 0:
            raise ValueError("process_start_time 必须为正数")
        process_id = "process_" + uuid.uuid4().hex
        now = _timestamp()
        with self.run_store._transaction() as connection:
            self._require_lease(
                connection,
                job_id=job_id,
                attempt_id=attempt_id,
                worker_id=worker_id,
                attempt_generation=attempt_generation,
                lease_generation=lease_generation,
                allowed_statuses={
                    "claimed", "running", "validating", "freezing", "cancel_requested"
                },
            )
            connection.execute(
                """INSERT INTO attempt_processes (
                    process_id,attempt_id,process_kind,pid,process_group_id,
                    process_start_time,state,created_at
                ) VALUES (?,?,?,?,?,?,'active',?)""",
                (
                    process_id, attempt_id, process_kind, pid, process_group_id,
                    float(process_start_time), now,
                ),
            )
        return process_id

    def mark_attempt_process_stopped(
        self,
        attempt_id: str,
        *,
        pid: int,
        process_start_time: float,
    ) -> bool:
        now = _timestamp()
        with self.run_store._transaction() as connection:
            cursor = connection.execute(
                """UPDATE attempt_processes SET state='stopped',stopped_at=?
                   WHERE attempt_id=? AND pid=? AND process_start_time=? AND state='active'""",
                (now, attempt_id, pid, float(process_start_time)),
            )
            return cursor.rowcount > 0

    def release_attempt_processes(self, attempt_id: str) -> None:
        """Detach a still-running long-lived Worker from a completed Attempt."""
        now = _timestamp()
        with self.run_store._transaction() as connection:
            connection.execute(
                """UPDATE attempt_processes SET state='released',stopped_at=?
                   WHERE attempt_id=? AND state='active' AND process_kind='worker'""",
                (now, attempt_id),
            )

    def list_attempt_processes(
        self,
        job_id: str,
        attempt_id: str,
        *,
        active_only: bool = True,
    ) -> list[dict]:
        with self.run_store._connection() as connection:
            self._get_job_row(connection, job_id)
            attempt = self._get_attempt_row(connection, attempt_id)
            if attempt["job_id"] != job_id:
                raise RunNotFound("Attempt 不属于该 Job")
            query = (
                "SELECT process_id,attempt_id,process_kind,pid,process_group_id,"
                "process_start_time,state,created_at,stopped_at "
                "FROM attempt_processes WHERE attempt_id=?"
            )
            if active_only:
                query += " AND state='active'"
            query += " ORDER BY CASE process_kind WHEN 'worker' THEN 0 ELSE 1 END,created_at"
            return [dict(row) for row in connection.execute(query, (attempt_id,)).fetchall()]

    def retry_job(
        self,
        job_id: str,
        *,
        owner_id: str,
        idempotency_key: str | None = None,
        actor: Principal | None = None,
    ) -> dict:
        """Retry only after the Supervisor has stopped every process for the old Attempt."""
        request_digest = hashlib.sha256(
            json.dumps(
                {"job_id": job_id, "operation": "production.retry"},
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        if idempotency_key is not None and (
            not isinstance(idempotency_key, str)
            or not 8 <= len(idempotency_key) <= 128
            or not _WORKER_ID_RE.fullmatch(idempotency_key)
        ):
            raise ValueError("Retry idempotency_key 格式无效")
        if actor is not None and actor.principal_id != owner_id:
            raise AuthorizationDenied("production.retry")

        with self.run_store._connection() as connection:
            if idempotency_key is not None:
                existing = connection.execute(
                    """SELECT request_digest FROM production_retry_requests
                       WHERE job_id=? AND owner_id=? AND idempotency_key=?""",
                    (job_id, owner_id, idempotency_key),
                ).fetchone()
                if existing is not None:
                    if existing["request_digest"] != request_digest:
                        raise IdempotencyConflict("Retry idempotency_key 已用于不同请求")
                    return self._job_with_attempt(
                        connection, self._get_job_row(connection, job_id, owner_id)
                    )
            observed = self._get_job_row(connection, job_id, owner_id)
            if observed["status"] != "interrupted":
                raise RunStateConflict("只有 interrupted Job 可以 Retry", "JOB_NOT_RETRYABLE")
            if observed["cancel_requested_at"] is not None:
                raise RunStateConflict("Job 已请求取消，不能 Retry", "JOB_CANCEL_PENDING")
            observed_attempt_id = observed["active_attempt_id"]
            frozen = connection.execute(
                """SELECT 1 FROM freeze_intents
                   WHERE job_id=? AND state='FROZEN' LIMIT 1""",
                (job_id,),
            ).fetchone()
            if frozen is not None:
                raise RunStateConflict(
                    "存在完整 FROZEN Intent，必须先由 Reconciler 仲裁交付。",
                    code="FROZEN_INTENT_PENDING",
                )
        if not observed_attempt_id:
            raise RunStateConflict(
                "Interrupted Job 缺少 active Attempt，无法证明进程停止。",
                code="AGENT_STOP_NOT_CONFIRMED",
            )
        self._require_process_stopped(job_id, observed_attempt_id)

        now = _timestamp()
        with self.run_store._transaction() as connection:
            # Concurrent duplicate requests may both have completed process verification.
            if idempotency_key is not None:
                existing = connection.execute(
                    """SELECT request_digest FROM production_retry_requests
                       WHERE job_id=? AND owner_id=? AND idempotency_key=?""",
                    (job_id, owner_id, idempotency_key),
                ).fetchone()
                if existing is not None:
                    if existing["request_digest"] != request_digest:
                        raise IdempotencyConflict("Retry idempotency_key 已用于不同请求")
                    return self._job_with_attempt(
                        connection, self._get_job_row(connection, job_id, owner_id)
                    )
            job = self._get_job_row(connection, job_id, owner_id)
            if (
                job["status"] != "interrupted"
                or job["cancel_requested_at"] is not None
                or job["active_attempt_id"] != observed_attempt_id
            ):
                raise RunStateConflict(
                    "进程停止确认期间 Job 状态已变化，拒绝 Retry。",
                    code="JOB_STATE_CONFLICT",
                )
            frozen = connection.execute(
                """SELECT 1 FROM freeze_intents
                   WHERE job_id=? AND state='FROZEN' LIMIT 1""",
                (job_id,),
            ).fetchone()
            if frozen is not None:
                raise RunStateConflict(
                    "停止确认期间出现 FROZEN Intent，必须先由 Reconciler 仲裁。",
                    code="FROZEN_INTENT_PENDING",
                )
            old_attempt = self._get_attempt_row(connection, observed_attempt_id)
            connection.execute(
                """UPDATE attempt_processes SET state='stopped',stopped_at=?
                   WHERE attempt_id=? AND state='active'""",
                (now, observed_attempt_id),
            )
            connection.execute(
                """UPDATE job_attempts SET status='superseded',completed_at=?,updated_at=?
                   WHERE attempt_id=?""",
                (now, now, old_attempt["attempt_id"]),
            )
            connection.execute(
                """UPDATE freeze_intents SET state='SUPERSEDED',updated_at=?
                   WHERE job_id=? AND state='PREPARING'""",
                (now, job_id),
            )
            attempt_no = int(
                connection.execute(
                    "SELECT COALESCE(MAX(attempt_no),0)+1 FROM job_attempts WHERE job_id=?",
                    (job_id,),
                ).fetchone()[0]
            )
            attempt_generation = int(job["attempt_generation"]) + 1
            lease_generation = int(job["lease_generation"]) + 1
            attempt_id = f"attempt_{uuid.uuid4().hex}"
            connection.execute(
                """INSERT INTO job_attempts (
                    attempt_id,job_id,attempt_no,attempt_generation,lease_generation,
                    workspace_relpath,status,created_at,updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    attempt_id, job_id, attempt_no, attempt_generation, lease_generation,
                    f"jobs/{job_id}/attempts/{attempt_no}/workspace", "queued", now, now,
                ),
            )
            connection.execute(
                """UPDATE production_jobs SET status='queued',active_attempt_id=?,
                   attempt_generation=?,lease_generation=?,updated_at=? WHERE job_id=?""",
                (attempt_id, attempt_generation, lease_generation, now, job_id),
            )
            if idempotency_key is not None:
                connection.execute(
                    """INSERT INTO production_retry_requests (
                        job_id,owner_id,idempotency_key,request_digest,result_attempt_id,created_at
                    ) VALUES (?,?,?,?,?,?)""",
                    (job_id, owner_id, idempotency_key, request_digest, attempt_id, now),
                )
            self._append_event(
                connection,
                job_id=job_id,
                event_type="job.retried",
                status="queued",
                message=(
                    f"Supervisor 已确认旧 Attempt 的 Worker / ACP 进程树停止，"
                    f"已创建 Attempt {attempt_no}；固定输入和正式基线保持不变。"
                ),
                level="warning",
                created_at=now,
            )
            if actor is not None:
                AuthorizationStore._audit(
                    connection,
                    actor,
                    "production.retry",
                    "production_job",
                    job_id,
                    "changed",
                    metadata={
                        "old_attempt_id": observed_attempt_id,
                        "new_attempt_id": attempt_id,
                        "attempt_no": attempt_no,
                    },
                )
            return self._job_with_attempt(connection, self._get_job_row(connection, job_id))

    def begin_freeze(
        self,
        job_id: str,
        attempt_id: str,
        worker_id: str,
        *,
        attempt_generation: int,
        lease_generation: int,
    ) -> dict:
        now = _timestamp()
        intent_id = f"freeze_{uuid.uuid4().hex}"
        candidate_id = f"candidate_{uuid.uuid4().hex}"
        with self.run_store._transaction() as connection:
            job, _ = self._require_lease(
                connection,
                job_id=job_id,
                attempt_id=attempt_id,
                worker_id=worker_id,
                attempt_generation=attempt_generation,
                lease_generation=lease_generation,
                allowed_statuses={"validating"},
            )
            if job["base_snapshot_id"] is None or job["base_release_sequence"] is None:
                raise RunStateConflict("生产 Job 缺少固定正式基线", "JOB_BASELINE_MISSING")
            if connection.execute(
                "SELECT 1 FROM candidates WHERE job_id=?",
                (job_id,),
            ).fetchone() is not None:
                raise RunStateConflict("Job 已交付 Candidate", "CANDIDATE_ALREADY_DELIVERED")
            connection.execute(
                """INSERT INTO freeze_intents (
                    intent_id,job_id,attempt_id,attempt_generation,lease_generation,
                    candidate_id,state,created_at,updated_at
                ) VALUES (?,?,?,?,?,?, 'PREPARING',?,?)""",
                (
                    intent_id, job_id, attempt_id, attempt_generation,
                    lease_generation, candidate_id, now, now,
                ),
            )
            connection.execute(
                "UPDATE production_jobs SET status='freezing',updated_at=? WHERE job_id=?",
                (now, job_id),
            )
            connection.execute(
                "UPDATE job_attempts SET status='freezing',updated_at=? WHERE attempt_id=?",
                (now, attempt_id),
            )
            self._append_event(
                connection,
                job_id=job_id,
                event_type="candidate.freeze_preparing",
                status="freezing",
                message="Control Plane 已持久化 Freeze Intent，开始冻结候选。",
                created_at=now,
            )
            return {
                "intent_id": intent_id,
                "job_id": job_id,
                "attempt_id": attempt_id,
                "attempt_generation": attempt_generation,
                "lease_generation": lease_generation,
                "candidate_id": candidate_id,
                "state": "PREPARING",
            }

    def mark_frozen(
        self,
        intent_id: str,
        job_id: str,
        attempt_id: str,
        worker_id: str,
        *,
        attempt_generation: int,
        lease_generation: int,
        snapshot_id: str,
        candidate_evidence_revision_set_id: str,
        dependency_manifest_id: str,
        visibility_manifest_id: str,
    ) -> dict:
        snapshot = _valid_hash(snapshot_id, "snapshot_id")
        evidence_set = _valid_hash(
            candidate_evidence_revision_set_id, "candidate_evidence_revision_set_id"
        )
        dependency = _valid_hash(dependency_manifest_id, "dependency_manifest_id")
        visibility = _valid_hash(visibility_manifest_id, "visibility_manifest_id")
        now = _timestamp()
        with self.run_store._transaction() as connection:
            self._require_lease(
                connection,
                job_id=job_id,
                attempt_id=attempt_id,
                worker_id=worker_id,
                attempt_generation=attempt_generation,
                lease_generation=lease_generation,
                allowed_statuses={"freezing"},
            )
            intent = connection.execute(
                "SELECT * FROM freeze_intents WHERE intent_id=? AND job_id=?",
                (intent_id, job_id),
            ).fetchone()
            if (
                intent is None
                or intent["state"] != "PREPARING"
                or intent["attempt_id"] != attempt_id
                or intent["attempt_generation"] != attempt_generation
                or intent["lease_generation"] != lease_generation
            ):
                raise RunStateConflict(
                    "Freeze Intent 已失效或不属于当前 Attempt。",
                    code="FREEZE_INTENT_STALE",
                )
            connection.execute(
                """UPDATE freeze_intents SET state='FROZEN',snapshot_id=?,
                   candidate_evidence_revision_set_id=?,dependency_manifest_id=?,
                   visibility_manifest_id=?,updated_at=? WHERE intent_id=?""",
                (snapshot, evidence_set, dependency, visibility, now, intent_id),
            )
            self._append_event(
                connection,
                job_id=job_id,
                event_type="candidate.frozen",
                status="freezing",
                message="候选 Snapshot、Evidence Revision Set、Dependency 与 Visibility Manifest 已冻结。",
                created_at=now,
            )
            result = dict(intent)
            result.update({
                "state": "FROZEN",
                "snapshot_id": snapshot,
                "candidate_evidence_revision_set_id": evidence_set,
                "dependency_manifest_id": dependency,
                "visibility_manifest_id": visibility,
            })
            return result

    def commit_frozen_intent(self, intent_id: str, reports: list[dict]) -> dict:
        """Reconciler-only DB commit for a fully verified FROZEN Intent.

        Report statuses do not gate delivery: BLOCKED source verification is retained
        on the Candidate so the later Approval Service can block publication precisely.
        """
        now = _timestamp()
        with self.run_store._transaction() as connection:
            intent = connection.execute(
                "SELECT * FROM freeze_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
            if intent is None:
                raise RunNotFound("Freeze Intent 不存在")
            if intent["state"] == "COMMITTED":
                candidate = connection.execute(
                    "SELECT * FROM candidates WHERE candidate_id=?",
                    (intent["candidate_id"],),
                ).fetchone()
                if candidate is None:
                    raise RunStateConflict("COMMITTED Intent 缺少 Candidate", "CANDIDATE_RECORD_MISSING")
                return dict(candidate)
            if intent["state"] != "FROZEN":
                raise RunStateConflict(
                    "只有完整 FROZEN Intent 可以交付。",
                    code="FREEZE_INTENT_NOT_FROZEN",
                )

            job = self._get_job_row(connection, intent["job_id"])
            attempt = self._get_attempt_row(connection, intent["attempt_id"])
            if (
                job["status"] not in {"freezing", "interrupted"}
                or job["cancel_requested_at"] is not None
                or job["active_attempt_id"] != intent["attempt_id"]
                or job["attempt_generation"] != intent["attempt_generation"]
                or job["lease_generation"] != intent["lease_generation"]
                or attempt["attempt_generation"] != intent["attempt_generation"]
                or attempt["lease_generation"] != intent["lease_generation"]
                or attempt["status"] not in {"freezing", "interrupted"}
            ):
                raise RunStateConflict(
                    "Job / Attempt 已取消、重试或发生 fencing 变化，拒绝交付旧 Intent。",
                    code="FREEZE_INTENT_STALE",
                )
            if job["base_snapshot_id"] is None or job["base_release_sequence"] is None:
                raise RunStateConflict("Job 缺少固定正式基线", "JOB_BASELINE_MISSING")
            if not all((
                intent["snapshot_id"],
                intent["candidate_evidence_revision_set_id"],
                intent["dependency_manifest_id"],
                intent["visibility_manifest_id"],
            )):
                raise RunStateConflict("FROZEN Intent 缺少必要制品绑定", "FREEZE_INTENT_INCOMPLETE")

            by_type: dict[str, dict] = {}
            for report in reports:
                if not isinstance(report, dict):
                    raise ValueError("报告必须是对象")
                report_type = report.get("report_type")
                if report_type not in _REQUIRED_REPORTS or report_type in by_type:
                    raise ValueError("报告类型缺失、重复或不受支持")
                if report.get("status") not in _REPORT_STATUSES:
                    raise ValueError(f"{report_type} 报告状态无效")
                expected = {
                    "base_snapshot_id": job["base_snapshot_id"],
                    "candidate_snapshot_id": intent["snapshot_id"],
                    "job_input_revision_set_id": job["job_input_revision_set_id"],
                    "candidate_evidence_revision_set_id": intent["candidate_evidence_revision_set_id"],
                    "dependency_manifest_id": intent["dependency_manifest_id"],
                    "visibility_manifest_id": intent["visibility_manifest_id"],
                }
                for key, value in expected.items():
                    if report.get(key) != value:
                        raise RunStateConflict(
                            f"{report_type} 报告绑定不一致：{key}",
                            code="REPORT_BINDING_MISMATCH",
                        )
                report_path = _safe_relative_path(report.get("report_path", ""), "report_path")
                agent_load_state = report.get("agent_load_state")
                if report_type == "agent_runtime" and agent_load_state not in {
                    "loaded", "not_loaded", "unknown"
                }:
                    raise ValueError("agent_runtime 报告必须明确记录 Agent 加载状态")
                if report_type != "agent_runtime" and agent_load_state is not None:
                    raise ValueError("只有 agent_runtime 报告可以记录 agent_load_state")
                report_id = report.get("report_id")
                if report_id is None:
                    report_id = f"report_{uuid.uuid4().hex}"
                if not isinstance(report_id, str) or not report_id.startswith("report_"):
                    raise ValueError("Report ID 格式无效")
                if any(item.get("report_id") == report_id for item in by_type.values()):
                    raise ValueError("Report ID 不得重复")
                by_type[report_type] = {
                    "report_id": report_id,
                    "status": report["status"],
                    "report_path": report_path,
                    "agent_load_state": agent_load_state,
                }
            if set(by_type) != _REQUIRED_REPORTS:
                missing = sorted(_REQUIRED_REPORTS - set(by_type))
                raise RunStateConflict(
                    "Candidate 缺少必需报告：" + ", ".join(missing),
                    code="REPORT_MISSING",
                )

            candidate_id = intent["candidate_id"]
            connection.execute(
                """INSERT INTO candidates (
                    candidate_id,job_id,base_snapshot_id,base_release_sequence,
                    candidate_snapshot_id,job_input_revision_set_id,
                    candidate_evidence_revision_set_id,dependency_manifest_id,
                    visibility_manifest_id,status,created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,'pending_review',?)""",
                (
                    candidate_id, job["job_id"], job["base_snapshot_id"],
                    job["base_release_sequence"], intent["snapshot_id"],
                    job["job_input_revision_set_id"],
                    intent["candidate_evidence_revision_set_id"],
                    intent["dependency_manifest_id"], intent["visibility_manifest_id"], now,
                ),
            )
            for report_type in sorted(by_type):
                report = by_type[report_type]
                connection.execute(
                    """INSERT INTO validation_reports (
                        report_id,candidate_id,report_type,base_snapshot_id,
                        candidate_snapshot_id,job_input_revision_set_id,
                        candidate_evidence_revision_set_id,dependency_manifest_id,
                        visibility_manifest_id,status,agent_load_state,report_path,created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        report["report_id"], candidate_id, report_type,
                        job["base_snapshot_id"], intent["snapshot_id"],
                        job["job_input_revision_set_id"],
                        intent["candidate_evidence_revision_set_id"],
                        intent["dependency_manifest_id"], intent["visibility_manifest_id"],
                        report["status"], report["agent_load_state"], report["report_path"], now,
                    ),
                )
            connection.execute(
                "UPDATE freeze_intents SET state='COMMITTED',updated_at=? WHERE intent_id=?",
                (now, intent_id),
            )
            connection.execute(
                """UPDATE production_jobs SET status='delivered',delivered_at=?,updated_at=?
                   WHERE job_id=?""",
                (now, now, job["job_id"]),
            )
            connection.execute(
                """UPDATE job_attempts SET status='succeeded',completed_at=?,updated_at=?,
                   lease_expires_at=NULL WHERE attempt_id=?""",
                (now, now, attempt["attempt_id"]),
            )
            self._append_event(
                connection,
                job_id=job["job_id"],
                event_type="candidate.delivered",
                status="delivered",
                message="唯一 Candidate 与绑定报告已在同一 SQLite 事务交付。",
                created_at=now,
            )
            candidate = connection.execute(
                "SELECT * FROM candidates WHERE candidate_id=?",
                (candidate_id,),
            ).fetchone()
            return dict(candidate)

    def get_frozen_intent(self, intent_id: str) -> dict | None:
        with self.run_store._connection() as connection:
            row = connection.execute(
                """SELECT i.*,j.owner_id,j.knowledge_base_id,j.operation,j.request_json,
                          j.base_snapshot_id,j.base_release_sequence,
                          j.raw_source_ids_json,j.job_input_revision_set_id,
                          j.skill_fingerprint,j.status AS job_status,
                          j.cancel_requested_at
                   FROM freeze_intents i
                   JOIN production_jobs j ON j.job_id=i.job_id
                   WHERE i.intent_id=? AND i.state='FROZEN'""",
                (intent_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_frozen_intents(self, *, limit: int = 100) -> list[dict]:
        if not 1 <= limit <= 500:
            raise ValueError("limit 必须在 1 到 500 之间")
        with self.run_store._connection() as connection:
            rows = connection.execute(
                """SELECT i.*,j.owner_id,j.knowledge_base_id,j.operation,j.request_json,
                          j.base_snapshot_id,j.base_release_sequence,
                          j.raw_source_ids_json,j.job_input_revision_set_id,
                          j.skill_fingerprint,j.status AS job_status,
                          j.cancel_requested_at
                   FROM freeze_intents i
                   JOIN production_jobs j ON j.job_id=i.job_id
                   WHERE i.state='FROZEN'
                   ORDER BY i.created_at,i.intent_id LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_candidate(self, candidate_id: str, *, owner_id: str) -> dict:
        with self.run_store._read_transaction() as connection:
            row = connection.execute(
                """SELECT c.* FROM candidates c
                   JOIN production_jobs j ON j.job_id=c.job_id
                   WHERE c.candidate_id=? AND j.owner_id=?""",
                (candidate_id, owner_id),
            ).fetchone()
            if row is None:
                raise RunNotFound("Candidate 不存在")
            reports = connection.execute(
                """SELECT report_id,report_type,status,agent_load_state,report_path,created_at
                   FROM validation_reports WHERE candidate_id=? ORDER BY report_type""",
                (candidate_id,),
            ).fetchall()
            return {**dict(row), "reports": [dict(item) for item in reports]}
