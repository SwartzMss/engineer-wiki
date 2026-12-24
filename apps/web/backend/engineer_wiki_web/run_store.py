from __future__ import annotations

import hashlib
import json
import os
import random
import re
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Literal

from .run_models import RunCreateRequest
from .paths import is_mount_point

_LEGACY_OWNER = "legacy"
_BROWSER_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_BROWSER_TTL = timedelta(days=180)
_BUSY_TIMEOUT_MS = 5000
_WRITE_LOCK_TIMEOUT_SECONDS = 20
_WRITE_LOCK_ATTEMPT_MS = 1000

_RUN_OUTCOMES = {"PASS", "PARTIAL", "BLOCKED", "FAIL"}
_WORKER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_STAGE_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")


class RunStoreError(RuntimeError):
    pass


class RunNotFound(RunStoreError):
    pass


class IdempotencyConflict(RunStoreError):
    pass


class RunStateConflict(RunStoreError):
    def __init__(self, message: str, code: str = "RUN_STATE_CONFLICT") -> None:
        super().__init__(message)
        self.code = code


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: datetime | None = None) -> str:
    current = value or _now()
    return current.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def wal_runtime_supported(version: tuple[int, ...] | None = None) -> bool:
    """Upstream fixes for the SQLite WAL-reset corruption race."""
    version = sqlite3.sqlite_version_info if version is None else version
    return version >= (3, 51, 3) or (
        version[:2] == (3, 44) and version >= (3, 44, 6)
    ) or (
        version[:2] == (3, 50) and version >= (3, 50, 7)
    )


def require_safe_wal_runtime(database_path: Path) -> None:
    """Fail before opening an existing WAL database on an unverified runtime.

    Journal changes are an offline administrative operation; all API and Worker
    processes must use a supported SQLite runtime before a switch.
    """
    if wal_runtime_supported() or not database_path.exists():
        return
    with database_path.open("rb") as file:
        header = file.read(20)
    # SQLite file header read/write format versions are 2 in WAL mode.
    if header[:16] == b"SQLite format 3\x00" and 2 in header[18:20]:
        raise RunStoreError(
            "当前 SQLite 运行库未确认修复 WAL-reset 问题；"
            "请使用 SQLite 3.51.3+ 或官方修复回移版本打开 WAL 数据库"
        )


def _workspace_store_path(workspace_root: Path) -> Path:
    try:
        root = workspace_root.resolve(strict=True)
        if not root.is_dir():
            raise RunStoreError("授权工作区根目录不是目录")

        current = root
        for part in ("runtime", "state"):
            candidate = current / part
            if candidate.exists() or candidate.is_symlink():
                resolved = candidate.resolve(strict=True)
            else:
                candidate.mkdir(exist_ok=True)
                resolved = candidate.resolve(strict=True)
            if not resolved.is_dir():
                raise RunStoreError(f"Run Store 目录不是普通目录：{part}")
            if not resolved.is_relative_to(root):
                raise RunStoreError("Run Store 路径超出授权工作区")
            ancestor = resolved
            while ancestor != root:
                if is_mount_point(ancestor):
                    raise RunStoreError("Run Store 路径经过工作区内部挂载点")
                ancestor = ancestor.parent
            current = resolved

        database = current / "runs.sqlite3"
        if database.is_symlink():
            raise RunStoreError("Run Store 数据库不能是符号链接")
        if database.exists() and not database.is_file():
            raise RunStoreError("Run Store 数据库路径不是普通文件")
        return database
    except RunStoreError:
        raise
    except OSError as error:
        raise RunStoreError("无法准备授权工作区内的 Run Store 目录") from error


class RunStore:
    """Persistent SQLite control plane for queued and executing Runs."""

    def __init__(self, database_path: Path) -> None:
        self.database_path = Path(database_path)
        try:
            self.database_path.parent.mkdir(parents=True, exist_ok=True)
            if self.database_path.is_symlink():
                raise RunStoreError("Run Store 数据库不能是符号链接")
            if self.database_path.exists() and not self.database_path.is_file():
                raise RunStoreError("Run Store 数据库路径不是普通文件")
            require_safe_wal_runtime(self.database_path)
            self._initialize()
            os.chmod(self.database_path, 0o600)
        except RunStoreError:
            raise
        except (OSError, sqlite3.Error) as error:
            raise RunStoreError("无法初始化 Run Store；请检查数据库文件和目录权限") from error

    @classmethod
    def for_workspace(cls, workspace_root: Path) -> "RunStore":
        return cls(_workspace_store_path(workspace_root))

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database_path,
            timeout=_BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
            connection.execute("PRAGMA foreign_keys = ON")
            # Keep durable commits in both rollback-journal and optional WAL mode.
            connection.execute("PRAGMA synchronous = FULL")
            return connection
        except BaseException:
            connection.close()
            raise

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    @staticmethod
    def _begin_write(connection: sqlite3.Connection) -> None:
        """Retry only write admission, before any application mutation."""
        deadline = time.monotonic() + _WRITE_LOCK_TIMEOUT_SECONDS
        while True:
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            attempt_ms = min(_BUSY_TIMEOUT_MS, _WRITE_LOCK_ATTEMPT_MS, remaining_ms)
            connection.execute(f"PRAGMA busy_timeout = {attempt_ms}")
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                if (getattr(error, "sqlite_errorcode", 0) & 0xff) != sqlite3.SQLITE_BUSY:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                # Short, jittered retries reduce lockstep competition among workers.
                time.sleep(min(remaining, random.uniform(0.025, 0.1)))
                if time.monotonic() >= deadline:
                    raise
            else:
                connection.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
                return

    @contextmanager
    def _read_transaction(self) -> Iterator[sqlite3.Connection]:
        """A short, consistent multi-statement read snapshot, never a writer."""
        with self._connection() as connection:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            try:
                yield connection
            finally:
                connection.rollback()

    def _initialize(self) -> None:
        required = {
            "runs", "run_events", "query_workers", "deepquery_workers",
            "chat_sessions", "chat_turns", "browser_identities",
            "production_jobs", "job_attempts", "job_events", "production_workers",
            "attempt_processes", "production_retry_requests",
            "freeze_intents", "candidates", "validation_reports",
            "users", "auth_sessions", "auth_login_attempts", "auth_login_rate_limits",
            "principal_kb_roles", "raw_source_grants",
            "principal_permissions", "audit_events",
            "snapshots", "snapshot_dependency_manifests",
            "snapshot_visibility_manifests", "knowledge_base_heads",
            "release_events", "initial_import_requests",
            "review_rounds", "review_decisions",
        }
        # Fast path: an already-initialized v15 store needs no BEGIN IMMEDIATE write
        # lock, which keeps read-only callers (MCP, status checks) contention-free.
        if self.database_path.exists() and self.database_path.stat().st_size > 0:
            with self._connection() as connection:
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                if version == 15:
                    tables = {
                        row["name"]
                        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
                    }
                    if required.issubset(tables):
                        return
        # Stop API and Workers before upgrading. Schema migrations are transactional.
        with self._connection() as connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            self._begin_write(connection)
            try:
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                if version not in {0, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15}:
                    raise RunStoreError(f"Run Store schema {version} 不支持直接升级；请先备份并使用 v3 版本升级")
                if version not in {4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15}:
                    table = "runs_v4" if version == 3 else "runs"
                    connection.execute(f"""CREATE TABLE {table} (
                        run_id TEXT PRIMARY KEY, knowledge_base_id TEXT NOT NULL,
                        operation TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                        request_digest TEXT NOT NULL, request_json TEXT NOT NULL,
                        config_snapshot_json TEXT NOT NULL,
                        execution_status TEXT NOT NULL CHECK (execution_status IN (
                            'queued','starting','running','cancel_requested','completed','failed','cancelled','interrupted')),
                        stage TEXT NOT NULL,
                        outcome TEXT CHECK (outcome IS NULL OR outcome IN ('PASS','PARTIAL','BLOCKED','FAIL')),
                        cancel_requested_at TEXT, lease_owner TEXT, lease_expires_at TEXT,
                        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                        started_at TEXT, completed_at TEXT, query_result_json TEXT,
                        UNIQUE(knowledge_base_id,idempotency_key)
                    )""")
                    if version == 3:
                        columns = ("run_id,knowledge_base_id,operation,idempotency_key,request_digest,"
                                   "request_json,config_snapshot_json,execution_status,stage,outcome,"
                                   "cancel_requested_at,lease_owner,lease_expires_at,created_at,updated_at,"
                                   "started_at,completed_at,query_result_json")
                        connection.execute(f"INSERT INTO runs_v4 ({columns}) SELECT {columns} FROM runs")
                        connection.execute("DROP TABLE runs")
                        connection.execute("ALTER TABLE runs_v4 RENAME TO runs")
                    connection.execute("""CREATE TABLE IF NOT EXISTS run_events (
                        event_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                        cursor INTEGER NOT NULL, event_type TEXT NOT NULL, stage TEXT NOT NULL,
                        level TEXT NOT NULL CHECK (level IN ('info','warning','error')),
                        message TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(run_id,cursor)
                    )""")
                    connection.execute("""CREATE TABLE IF NOT EXISTS query_workers (
                        worker_id TEXT PRIMARY KEY, expires_at TEXT NOT NULL
                    )""")
                    connection.execute("""CREATE TABLE IF NOT EXISTS chat_sessions (
                        chat_id TEXT PRIMARY KEY, knowledge_base_id TEXT NOT NULL,
                        snapshot_id TEXT NOT NULL, created_at TEXT NOT NULL
                    )""")
                    connection.execute("""CREATE TABLE IF NOT EXISTS chat_turns (
                        run_id TEXT PRIMARY KEY REFERENCES runs(run_id),
                        chat_id TEXT NOT NULL REFERENCES chat_sessions(chat_id),
                        turn INTEGER NOT NULL, acp_session_id TEXT, cwd TEXT,
                        preview TEXT NOT NULL DEFAULT '', UNIQUE(chat_id,turn)
                    )""")
                    connection.execute("CREATE INDEX IF NOT EXISTS idx_runs_status_created ON runs(execution_status,created_at)")
                    connection.execute("CREATE INDEX IF NOT EXISTS idx_run_events_run_cursor ON run_events(run_id,cursor)")
                    connection.execute("CREATE INDEX IF NOT EXISTS idx_chat_kb ON chat_sessions(knowledge_base_id,created_at)")
                    if version == 3:
                        # Preserve old records, but never execute an old standalone run
                        # or resume an in-flight request after an offline upgrade.
                        now = _timestamp()
                        rows = connection.execute("""SELECT run_id FROM runs WHERE
                            execution_status IN ('starting','running','cancel_requested')
                            OR (execution_status='queued' AND NOT EXISTS (
                                SELECT 1 FROM chat_turns t WHERE t.run_id=runs.run_id))
                        """).fetchall()
                        for row in rows:
                            connection.execute("""UPDATE runs SET execution_status='interrupted',stage='interrupted',
                                outcome='BLOCKED',updated_at=?,completed_at=?,lease_owner=NULL,lease_expires_at=NULL
                                WHERE run_id=?""", (now, now, row["run_id"]))
                            self._append_event(connection, run_id=row["run_id"], event_type="run.interrupted",
                                               stage="interrupted", message="升级后不恢复旧执行，请新建会话。", level="warning")
                        connection.execute("DELETE FROM query_workers")
                    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                        raise RunStoreError("Chat 数据迁移外键校验失败")
                    connection.execute("PRAGMA user_version=4")
                connection.execute("""CREATE TABLE IF NOT EXISTS deepquery_workers (
                    worker_id TEXT PRIMARY KEY, expires_at TEXT NOT NULL
                )""")
                if version < 6:
                    self._upgrade_browser_owners(connection)
                    connection.execute("PRAGMA user_version=6")
                if version < 7:
                    self._upgrade_production_jobs(connection)
                    connection.execute("PRAGMA user_version=7")
                if version < 8:
                    self._upgrade_local_authentication(connection)
                    connection.execute("PRAGMA user_version=8")
                if version < 9:
                    self._upgrade_authorization(connection)
                    connection.execute("PRAGMA user_version=9")
                if version < 10:
                    self._upgrade_snapshot_publication(connection)
                    connection.execute("PRAGMA user_version=10")
                if version < 11:
                    self._upgrade_production_workers(connection)
                    connection.execute("PRAGMA user_version=11")
                if version < 12:
                    self._upgrade_review_publication(connection)
                    connection.execute("PRAGMA user_version=12")
                if version < 13:
                    self._upgrade_historical_visibility_bindings(connection)
                    connection.execute("PRAGMA user_version=13")
                if version < 14:
                    self._upgrade_production_supervisor(connection)
                    connection.execute("PRAGMA user_version=14")
                if version < 15:
                    self._upgrade_login_rate_limits(connection)
                    connection.execute("PRAGMA user_version=15")
                tables = {row["name"] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not required.issubset(tables):
                    raise RunStoreError("Chat 数据库结构不完整")
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
            finally:
                connection.execute("PRAGMA foreign_keys=ON")

    @staticmethod
    def _upgrade_login_rate_limits(connection: sqlite3.Connection) -> None:
        """Persist aggregate login admission budgets across API processes."""
        connection.execute("""CREATE TABLE IF NOT EXISTS auth_login_rate_limits (
            scope TEXT NOT NULL CHECK (scope IN ('client','global')),
            bucket_key TEXT NOT NULL,
            attempt_count INTEGER NOT NULL CHECK (attempt_count >= 0),
            window_expires_at TEXT NOT NULL,
            PRIMARY KEY(scope,bucket_key)
        )""")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_auth_login_rate_limits_expires "
            "ON auth_login_rate_limits(window_expires_at)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_auth_login_attempts_updated_at "
            "ON auth_login_attempts(updated_at)"
        )

    @staticmethod
    def _upgrade_production_supervisor(connection: sqlite3.Connection) -> None:
        """Persist OS process identities and idempotent Retry requests for each Attempt."""
        connection.execute("""CREATE TABLE IF NOT EXISTS attempt_processes (
            process_id TEXT PRIMARY KEY,
            attempt_id TEXT NOT NULL REFERENCES job_attempts(attempt_id) ON DELETE CASCADE,
            process_kind TEXT NOT NULL CHECK (process_kind IN ('worker','reconciler','agent')),
            pid INTEGER NOT NULL CHECK (pid > 0),
            process_group_id INTEGER,
            process_start_time REAL NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('active','stopped','released')),
            created_at TEXT NOT NULL,
            stopped_at TEXT
        )""")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_attempt_processes_attempt_state "
            "ON attempt_processes(attempt_id,state,process_kind)"
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_attempt_processes_one_active_worker "
            "ON attempt_processes(attempt_id) "
            "WHERE process_kind='worker' AND state='active'"
        )
        connection.execute("""CREATE TABLE IF NOT EXISTS production_retry_requests (
            job_id TEXT NOT NULL REFERENCES production_jobs(job_id) ON DELETE CASCADE,
            owner_id TEXT NOT NULL REFERENCES browser_identities(owner_id),
            idempotency_key TEXT NOT NULL,
            request_digest TEXT NOT NULL,
            result_attempt_id TEXT NOT NULL REFERENCES job_attempts(attempt_id),
            created_at TEXT NOT NULL,
            PRIMARY KEY(job_id,owner_id,idempotency_key)
        )""")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_production_retry_requests_attempt "
            "ON production_retry_requests(result_attempt_id)"
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_attempt_processes_one_active_reconciler "
            "ON attempt_processes(attempt_id) "
            "WHERE process_kind='reconciler' AND state='active'"
        )


    @staticmethod
    def _upgrade_historical_visibility_bindings(connection: sqlite3.Connection) -> None:
        """Pin Chat and Run records to the immutable Wiki visibility version.

        Existing rows deliberately remain NULL: a migration cannot infer which
        historical Visibility Manifest was actually used.
        """
        chat_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(chat_sessions)")
        }
        run_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(runs)")
        }
        if "visibility_manifest_id" not in chat_columns:
            connection.execute("ALTER TABLE chat_sessions ADD COLUMN visibility_manifest_id TEXT")
        if "wiki_snapshot_id" not in run_columns:
            connection.execute("ALTER TABLE runs ADD COLUMN wiki_snapshot_id TEXT")
        if "visibility_manifest_id" not in run_columns:
            connection.execute("ALTER TABLE runs ADD COLUMN visibility_manifest_id TEXT")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_runs_wiki_binding "
            "ON runs(knowledge_base_id,wiki_snapshot_id,visibility_manifest_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_chats_wiki_binding "
            "ON chat_sessions(knowledge_base_id,snapshot_id,visibility_manifest_id)"
        )
        connection.execute("""CREATE TRIGGER IF NOT EXISTS chat_visibility_binding_immutable
            BEFORE UPDATE ON chat_sessions
            WHEN OLD.knowledge_base_id IS NOT NEW.knowledge_base_id
              OR OLD.snapshot_id IS NOT NEW.snapshot_id
              OR OLD.visibility_manifest_id IS NOT NEW.visibility_manifest_id
            BEGIN
                SELECT RAISE(ABORT, 'chat visibility bindings are immutable');
            END""")
        connection.execute("""CREATE TRIGGER IF NOT EXISTS run_visibility_binding_immutable
            BEFORE UPDATE ON runs
            WHEN OLD.knowledge_base_id IS NOT NEW.knowledge_base_id
              OR OLD.wiki_snapshot_id IS NOT NEW.wiki_snapshot_id
              OR OLD.visibility_manifest_id IS NOT NEW.visibility_manifest_id
            BEGIN
                SELECT RAISE(ABORT, 'run visibility bindings are immutable');
            END""")
        # Never resume pre-v13 active Query / DeepQuery work: its historical
        # Visibility Manifest cannot be reconstructed safely from the current Head.
        now = _timestamp()
        legacy_runs = connection.execute(
            """SELECT run_id FROM runs
               WHERE operation IN ('query','deepquery')
                 AND wiki_snapshot_id IS NULL
                 AND execution_status IN ('queued','starting','running','cancel_requested')"""
        ).fetchall()
        for item in legacy_runs:
            connection.execute(
                """UPDATE runs SET execution_status='interrupted',stage='interrupted',
                   outcome='BLOCKED',updated_at=?,completed_at=?,lease_owner=NULL,lease_expires_at=NULL
                   WHERE run_id=?""",
                (now, now, item["run_id"]),
            )
            RunStore._append_event(
                connection, run_id=item["run_id"], event_type="run.interrupted",
                stage="interrupted", message="升级后无法证明历史 Visibility Manifest，旧执行已停止，请新建会话。",
                level="warning", created_at=now,
            )

    def _upgrade_browser_owners(self, connection: sqlite3.Connection) -> None:
        connection.execute("""CREATE TABLE browser_identities (
            owner_id TEXT PRIMARY KEY, token_hash TEXT UNIQUE,
            created_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
            expires_at TEXT NOT NULL, revoked_at TEXT
        )""")
        now = _timestamp()
        # Legacy data has no provable browser owner. Keep it offline; never
        # assign it to the first browser or generate a credential for it.
        connection.execute("""INSERT INTO browser_identities
            (owner_id,token_hash,created_at,last_seen_at,expires_at,revoked_at)
            VALUES (?,NULL,?,?,?,?)""", (_LEGACY_OWNER, now, now, now, now))
        connection.execute("""ALTER TABLE chat_sessions ADD COLUMN
            owner_id TEXT NOT NULL DEFAULT 'legacy' REFERENCES browser_identities(owner_id)""")
        connection.execute("""CREATE TABLE runs_v6 (
            run_id TEXT PRIMARY KEY, knowledge_base_id TEXT NOT NULL,
            operation TEXT NOT NULL, idempotency_key TEXT NOT NULL,
            request_digest TEXT NOT NULL, request_json TEXT NOT NULL,
            config_snapshot_json TEXT NOT NULL,
            execution_status TEXT NOT NULL CHECK (execution_status IN (
                'queued','starting','running','cancel_requested','completed','failed','cancelled','interrupted')),
            stage TEXT NOT NULL,
            outcome TEXT CHECK (outcome IS NULL OR outcome IN ('PASS','PARTIAL','BLOCKED','FAIL')),
            cancel_requested_at TEXT, lease_owner TEXT, lease_expires_at TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            started_at TEXT, completed_at TEXT, query_result_json TEXT,
            owner_id TEXT NOT NULL REFERENCES browser_identities(owner_id),
            UNIQUE(owner_id,knowledge_base_id,idempotency_key)
        )""")
        columns = ("run_id,knowledge_base_id,operation,idempotency_key,request_digest,"
                   "request_json,config_snapshot_json,execution_status,stage,outcome,"
                   "cancel_requested_at,lease_owner,lease_expires_at,created_at,updated_at,"
                   "started_at,completed_at,query_result_json")
        connection.execute(f"INSERT INTO runs_v6 ({columns},owner_id) SELECT {columns},? FROM runs",
                           (_LEGACY_OWNER,))
        connection.execute("DROP TABLE runs")
        connection.execute("ALTER TABLE runs_v6 RENAME TO runs")
        connection.execute("CREATE INDEX idx_runs_status_created ON runs(execution_status,created_at)")
        connection.execute("CREATE INDEX idx_runs_owner_kb ON runs(owner_id,knowledge_base_id,operation,created_at)")
        connection.execute("CREATE INDEX idx_chat_owner_kb ON chat_sessions(owner_id,knowledge_base_id,created_at)")
        # Do not resume unowned in-flight work after an offline migration.
        rows = connection.execute("""SELECT run_id FROM runs WHERE execution_status IN
            ('queued','starting','running','cancel_requested')""").fetchall()
        for row in rows:
            connection.execute("""UPDATE runs SET execution_status='interrupted',stage='interrupted',
                outcome='BLOCKED',updated_at=?,completed_at=?,lease_owner=NULL,lease_expires_at=NULL
                WHERE run_id=?""", (now, now, row["run_id"]))
            self._append_event(connection, run_id=row["run_id"], event_type="run.interrupted",
                               stage="interrupted", message="匿名身份升级后不恢复未归属的旧执行。",
                               level="warning", created_at=now)
        connection.execute("DELETE FROM query_workers")
        connection.execute("DELETE FROM deepquery_workers")
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise RunStoreError("匿名身份迁移外键校验失败")

    @staticmethod
    def _upgrade_local_authentication(connection: sqlite3.Connection) -> None:
        """Add local account credentials and revocable browser sessions."""
        connection.execute("""CREATE TABLE users (
            user_id TEXT PRIMARY KEY,
            username TEXT NOT NULL,
            username_key TEXT NOT NULL UNIQUE,
            display_name TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            is_admin INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0,1)),
            enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_login_at TEXT
        )""")
        connection.execute("""CREATE TABLE auth_sessions (
            session_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
            token_hash TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            idle_expires_at TEXT NOT NULL,
            absolute_expires_at TEXT NOT NULL,
            revoked_at TEXT
        )""")
        connection.execute("""CREATE INDEX idx_auth_sessions_user
            ON auth_sessions(user_id,revoked_at,absolute_expires_at)""")
        connection.execute("""CREATE TABLE auth_login_attempts (
            username_key TEXT NOT NULL,
            client_key TEXT NOT NULL,
            failure_count INTEGER NOT NULL CHECK (failure_count >= 0),
            window_started_at TEXT NOT NULL,
            blocked_until TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(username_key,client_key)
        )""")

    @staticmethod
    def _upgrade_authorization(connection: sqlite3.Connection) -> None:
        """Add principal-scoped KB roles, Raw grants, special permissions and audit."""
        connection.execute("""CREATE TABLE principal_kb_roles (
            principal_id TEXT NOT NULL,
            user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
            knowledge_base_id TEXT NOT NULL,
            role TEXT NOT NULL CHECK (role IN ('reader','producer','reviewer','publisher','admin')),
            granted_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(principal_id,knowledge_base_id,role)
        )""")
        connection.execute("""CREATE INDEX idx_principal_kb_roles_user
            ON principal_kb_roles(user_id,knowledge_base_id)""")
        connection.execute("""CREATE TABLE raw_source_grants (
            grant_id TEXT PRIMARY KEY,
            principal_id TEXT NOT NULL,
            user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
            knowledge_base_id TEXT NOT NULL,
            raw_source_id TEXT NOT NULL,
            permission TEXT NOT NULL CHECK (permission='raw.read'),
            granted_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            revoked_at TEXT,
            UNIQUE(principal_id,knowledge_base_id,raw_source_id,permission)
        )""")
        connection.execute("""CREATE INDEX idx_raw_grants_lookup
            ON raw_source_grants(principal_id,knowledge_base_id,raw_source_id,permission,revoked_at)""")
        connection.execute("""CREATE TABLE principal_permissions (
            principal_id TEXT NOT NULL,
            user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
            knowledge_base_id TEXT NOT NULL,
            permission TEXT NOT NULL CHECK (permission IN ('kb.dependency.reduce','kb.declassify')),
            granted_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            revoked_at TEXT,
            PRIMARY KEY(principal_id,knowledge_base_id,permission)
        )""")
        connection.execute("""CREATE TABLE audit_events (
            event_id TEXT PRIMARY KEY,
            actor_principal_id TEXT NOT NULL,
            action TEXT NOT NULL,
            target_type TEXT NOT NULL,
            target_id TEXT NOT NULL,
            outcome TEXT NOT NULL CHECK (outcome IN ('allowed','denied','changed')),
            reason TEXT,
            metadata_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""")
        connection.execute("CREATE INDEX idx_audit_events_created ON audit_events(created_at,event_id)")
        connection.execute("CREATE INDEX idx_audit_events_actor ON audit_events(actor_principal_id,created_at)")


    @staticmethod
    def _upgrade_production_workers(connection: sqlite3.Connection) -> None:
        """Track live Production Worker processes independently from Job leases."""
        connection.execute("""CREATE TABLE IF NOT EXISTS production_workers (
            worker_id TEXT PRIMARY KEY,
            expires_at TEXT NOT NULL
        )""")


    @staticmethod
    def _upgrade_review_publication(connection: sqlite3.Connection) -> None:
        """Persist immutable Review Rounds / Decisions and protect Release history."""
        connection.execute("""CREATE TABLE IF NOT EXISTS review_rounds (
            review_round_id TEXT PRIMARY KEY,
            candidate_id TEXT NOT NULL REFERENCES candidates(candidate_id),
            knowledge_base_id TEXT NOT NULL,
            round_number INTEGER NOT NULL CHECK (round_number >= 1),
            base_snapshot_id TEXT NOT NULL,
            base_release_sequence INTEGER NOT NULL CHECK (base_release_sequence >= 1),
            base_dependency_manifest_id TEXT NOT NULL,
            base_visibility_manifest_id TEXT NOT NULL,
            candidate_snapshot_id TEXT NOT NULL,
            job_input_revision_set_id TEXT NOT NULL,
            candidate_evidence_revision_set_id TEXT NOT NULL,
            dependency_manifest_id TEXT NOT NULL,
            visibility_manifest_id TEXT NOT NULL,
            report_set_json TEXT NOT NULL,
            policy_version TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN (
                'open','approved','rejected','changes_requested','published','stale'
            )),
            created_at TEXT NOT NULL,
            UNIQUE(candidate_id,round_number)
        )""")
        connection.execute("""CREATE TABLE IF NOT EXISTS review_decisions (
            decision_id TEXT PRIMARY KEY,
            approval_id TEXT UNIQUE,
            review_round_id TEXT NOT NULL REFERENCES review_rounds(review_round_id),
            candidate_id TEXT NOT NULL REFERENCES candidates(candidate_id),
            decision TEXT NOT NULL CHECK (decision IN ('approve','reject','request_changes')),
            principal_id TEXT NOT NULL,
            base_snapshot_id TEXT NOT NULL,
            base_release_sequence INTEGER NOT NULL CHECK (base_release_sequence >= 1),
            base_dependency_manifest_id TEXT NOT NULL,
            base_visibility_manifest_id TEXT NOT NULL,
            candidate_snapshot_id TEXT NOT NULL,
            job_input_revision_set_id TEXT NOT NULL,
            candidate_evidence_revision_set_id TEXT NOT NULL,
            dependency_manifest_id TEXT NOT NULL,
            visibility_manifest_id TEXT NOT NULL,
            report_set_json TEXT NOT NULL,
            report_summary_json TEXT NOT NULL,
            target_visibility_scope TEXT NOT NULL CHECK (
                target_visibility_scope IN ('source_intersection','kb_readers')
            ),
            reason TEXT NOT NULL,
            evidence_classifications_json TEXT NOT NULL,
            waivers_json TEXT NOT NULL,
            ai_review_acknowledgements_json TEXT NOT NULL,
            dependency_reduction_approvals_json TEXT NOT NULL DEFAULT '[]',
            idempotency_key TEXT NOT NULL,
            request_digest TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(candidate_id,idempotency_key),
            CHECK ((decision='approve') = (approval_id IS NOT NULL))
        )""")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_review_rounds_kb_status ON review_rounds(knowledge_base_id,status,created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_review_decisions_candidate_created ON review_decisions(candidate_id,created_at,decision_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_review_decisions_approval ON review_decisions(approval_id)")
        connection.execute("""CREATE TRIGGER IF NOT EXISTS review_decisions_immutable_update
            BEFORE UPDATE ON review_decisions
            BEGIN
                SELECT RAISE(ABORT, 'review decisions are immutable');
            END""")
        connection.execute("""CREATE TRIGGER IF NOT EXISTS review_decisions_immutable_delete
            BEFORE DELETE ON review_decisions
            BEGIN
                SELECT RAISE(ABORT, 'review decisions are immutable');
            END""")
        connection.execute("""CREATE TRIGGER IF NOT EXISTS review_rounds_bindings_immutable
            BEFORE UPDATE ON review_rounds
            WHEN OLD.review_round_id IS NOT NEW.review_round_id
              OR OLD.candidate_id IS NOT NEW.candidate_id
              OR OLD.knowledge_base_id IS NOT NEW.knowledge_base_id
              OR OLD.round_number IS NOT NEW.round_number
              OR OLD.base_snapshot_id IS NOT NEW.base_snapshot_id
              OR OLD.base_release_sequence IS NOT NEW.base_release_sequence
              OR OLD.base_dependency_manifest_id IS NOT NEW.base_dependency_manifest_id
              OR OLD.base_visibility_manifest_id IS NOT NEW.base_visibility_manifest_id
              OR OLD.candidate_snapshot_id IS NOT NEW.candidate_snapshot_id
              OR OLD.job_input_revision_set_id IS NOT NEW.job_input_revision_set_id
              OR OLD.candidate_evidence_revision_set_id IS NOT NEW.candidate_evidence_revision_set_id
              OR OLD.dependency_manifest_id IS NOT NEW.dependency_manifest_id
              OR OLD.visibility_manifest_id IS NOT NEW.visibility_manifest_id
              OR OLD.report_set_json IS NOT NEW.report_set_json
              OR OLD.policy_version IS NOT NEW.policy_version
              OR OLD.created_at IS NOT NEW.created_at
            BEGIN
                SELECT RAISE(ABORT, 'review round bindings are immutable');
            END""")
        connection.execute("""CREATE TRIGGER IF NOT EXISTS review_rounds_immutable_delete
            BEFORE DELETE ON review_rounds
            BEGIN
                SELECT RAISE(ABORT, 'review rounds are immutable');
            END""")
        connection.execute("""CREATE TRIGGER IF NOT EXISTS release_events_immutable_update
            BEFORE UPDATE ON release_events
            BEGIN
                SELECT RAISE(ABORT, 'release events are immutable');
            END""")
        connection.execute("""CREATE TRIGGER IF NOT EXISTS release_events_immutable_delete
            BEFORE DELETE ON release_events
            BEGIN
                SELECT RAISE(ABORT, 'release events are immutable');
            END""")

    @staticmethod
    def _upgrade_snapshot_publication(connection: sqlite3.Connection) -> None:
        """Add immutable Snapshot metadata, initial Import idempotency and the published Head."""
        connection.execute("""CREATE TABLE IF NOT EXISTS snapshots (
            knowledge_base_id TEXT NOT NULL,
            snapshot_id TEXT NOT NULL,
            snapshot_scheme TEXT NOT NULL CHECK (snapshot_scheme='wiki-inventory-v1'),
            manifest_path TEXT NOT NULL,
            file_count INTEGER NOT NULL CHECK (file_count >= 0),
            total_bytes INTEGER NOT NULL CHECK (total_bytes >= 0),
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            source_path TEXT NOT NULL,
            PRIMARY KEY(knowledge_base_id,snapshot_id)
        )""")
        connection.execute("""CREATE TABLE IF NOT EXISTS snapshot_dependency_manifests (
            dependency_manifest_id TEXT PRIMARY KEY,
            knowledge_base_id TEXT NOT NULL,
            snapshot_id TEXT NOT NULL,
            manifest_path TEXT NOT NULL,
            classification_status TEXT NOT NULL CHECK (classification_status IN ('complete','unclassified')),
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(knowledge_base_id,dependency_manifest_id),
            FOREIGN KEY(knowledge_base_id,snapshot_id)
                REFERENCES snapshots(knowledge_base_id,snapshot_id)
        )""")
        connection.execute("""CREATE TABLE IF NOT EXISTS snapshot_visibility_manifests (
            visibility_manifest_id TEXT PRIMARY KEY,
            knowledge_base_id TEXT NOT NULL,
            snapshot_id TEXT NOT NULL,
            dependency_manifest_id TEXT NOT NULL,
            manifest_path TEXT NOT NULL,
            visibility_mode TEXT NOT NULL CHECK (
                visibility_mode IN ('kb_readers','source_intersection','quarantined')
            ),
            classification_status TEXT NOT NULL CHECK (classification_status IN ('complete','unclassified')),
            target_scope TEXT NOT NULL CHECK (
                target_scope IN ('all_kb_readers','kb_readers_with_all_raw_grants','quarantined')
            ),
            policy_version TEXT NOT NULL,
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(knowledge_base_id,visibility_manifest_id),
            FOREIGN KEY(knowledge_base_id,snapshot_id)
                REFERENCES snapshots(knowledge_base_id,snapshot_id),
            FOREIGN KEY(knowledge_base_id,dependency_manifest_id)
                REFERENCES snapshot_dependency_manifests(knowledge_base_id,dependency_manifest_id)
        )""")
        connection.execute("""CREATE TABLE IF NOT EXISTS knowledge_base_heads (
            knowledge_base_id TEXT PRIMARY KEY,
            current_snapshot_id TEXT NOT NULL,
            current_visibility_manifest_id TEXT NOT NULL,
            release_sequence INTEGER NOT NULL CHECK (release_sequence >= 1),
            status TEXT NOT NULL CHECK (status IN ('published','quarantined')),
            updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL,
            FOREIGN KEY(knowledge_base_id,current_snapshot_id)
                REFERENCES snapshots(knowledge_base_id,snapshot_id),
            FOREIGN KEY(knowledge_base_id,current_visibility_manifest_id)
                REFERENCES snapshot_visibility_manifests(knowledge_base_id,visibility_manifest_id)
        )""")
        connection.execute("""CREATE TABLE IF NOT EXISTS release_events (
            release_id TEXT PRIMARY KEY,
            knowledge_base_id TEXT NOT NULL,
            sequence INTEGER NOT NULL CHECK (sequence >= 1),
            action TEXT NOT NULL CHECK (action IN ('initial_import','publish','rollback')),
            from_snapshot_id TEXT,
            to_snapshot_id TEXT NOT NULL,
            target_visibility_manifest_id TEXT NOT NULL,
            rollback_target_release_id TEXT,
            base_release_sequence INTEGER,
            candidate_id TEXT,
            approval_id TEXT,
            idempotency_key TEXT NOT NULL,
            actor_principal_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(knowledge_base_id,sequence),
            UNIQUE(knowledge_base_id,idempotency_key),
            FOREIGN KEY(knowledge_base_id,to_snapshot_id)
                REFERENCES snapshots(knowledge_base_id,snapshot_id),
            FOREIGN KEY(knowledge_base_id,target_visibility_manifest_id)
                REFERENCES snapshot_visibility_manifests(knowledge_base_id,visibility_manifest_id)
        )""")
        connection.execute("""CREATE TABLE IF NOT EXISTS initial_import_requests (
            knowledge_base_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            request_digest TEXT NOT NULL,
            snapshot_id TEXT NOT NULL,
            dependency_manifest_id TEXT NOT NULL,
            visibility_manifest_id TEXT NOT NULL,
            result_json TEXT NOT NULL,
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(knowledge_base_id,idempotency_key)
        )""")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_created ON snapshots(knowledge_base_id,created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_release_events_sequence ON release_events(knowledge_base_id,sequence)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_visibility_snapshot ON snapshot_visibility_manifests(knowledge_base_id,snapshot_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_import_requests_created ON initial_import_requests(knowledge_base_id,created_at)")

    @staticmethod
    def _upgrade_production_jobs(connection: sqlite3.Connection) -> None:
        """Add the durable production Job / Attempt / Candidate control-plane schema."""
        connection.execute("""CREATE TABLE IF NOT EXISTS production_jobs (
            job_id TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL REFERENCES browser_identities(owner_id),
            knowledge_base_id TEXT NOT NULL,
            operation TEXT NOT NULL CHECK (operation IN ('ingest','update','import')),
            idempotency_key TEXT NOT NULL,
            request_digest TEXT NOT NULL,
            request_json TEXT NOT NULL,
            base_snapshot_id TEXT,
            base_release_sequence INTEGER,
            raw_source_ids_json TEXT NOT NULL,
            job_input_revision_set_id TEXT NOT NULL,
            skill_fingerprint TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN (
                'queued','claimed','running','validating','freezing','delivered',
                'failed','interrupted','cancel_requested','cancelled'
            )),
            active_attempt_id TEXT,
            attempt_generation INTEGER NOT NULL CHECK (attempt_generation >= 1),
            lease_generation INTEGER NOT NULL DEFAULT 0 CHECK (lease_generation >= 0),
            cancel_requested_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            delivered_at TEXT,
            UNIQUE(owner_id,knowledge_base_id,operation,idempotency_key),
            CHECK ((base_snapshot_id IS NULL) = (base_release_sequence IS NULL)),
            CHECK (operation = 'import' OR (
                base_snapshot_id IS NOT NULL AND base_release_sequence IS NOT NULL
                AND base_release_sequence >= 1
            ))
        )""")
        connection.execute("""CREATE TABLE IF NOT EXISTS job_attempts (
            attempt_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES production_jobs(job_id) ON DELETE CASCADE,
            attempt_no INTEGER NOT NULL CHECK (attempt_no >= 1),
            attempt_generation INTEGER NOT NULL CHECK (attempt_generation >= 1),
            lease_generation INTEGER NOT NULL CHECK (lease_generation >= 0),
            worker_id TEXT,
            lease_expires_at TEXT,
            workspace_relpath TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN (
                'queued','claimed','running','validating','freezing','succeeded',
                'failed','interrupted','cancel_requested','cancelled','superseded'
            )),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            started_at TEXT,
            completed_at TEXT,
            error_message TEXT,
            UNIQUE(job_id,attempt_no),
            UNIQUE(job_id,attempt_generation)
        )""")
        connection.execute("""CREATE TABLE IF NOT EXISTS job_events (
            event_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES production_jobs(job_id) ON DELETE CASCADE,
            cursor INTEGER NOT NULL CHECK (cursor >= 1),
            event_type TEXT NOT NULL,
            status TEXT NOT NULL,
            level TEXT NOT NULL CHECK (level IN ('info','warning','error')),
            message TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(job_id,cursor)
        )""")
        connection.execute("""CREATE TABLE IF NOT EXISTS freeze_intents (
            intent_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES production_jobs(job_id) ON DELETE CASCADE,
            attempt_id TEXT NOT NULL REFERENCES job_attempts(attempt_id),
            attempt_generation INTEGER NOT NULL,
            lease_generation INTEGER NOT NULL,
            candidate_id TEXT NOT NULL UNIQUE,
            snapshot_id TEXT,
            candidate_evidence_revision_set_id TEXT,
            dependency_manifest_id TEXT,
            visibility_manifest_id TEXT,
            state TEXT NOT NULL CHECK (state IN (
                'PREPARING','FROZEN','COMMITTED','ABORTED','SUPERSEDED'
            )),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")
        connection.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_freeze_intents_one_active_job
            ON freeze_intents(job_id) WHERE state IN ('PREPARING','FROZEN')""")
        connection.execute("""CREATE TABLE IF NOT EXISTS candidates (
            candidate_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL UNIQUE REFERENCES production_jobs(job_id),
            base_snapshot_id TEXT NOT NULL,
            base_release_sequence INTEGER NOT NULL CHECK (base_release_sequence >= 1),
            candidate_snapshot_id TEXT NOT NULL,
            job_input_revision_set_id TEXT NOT NULL,
            candidate_evidence_revision_set_id TEXT NOT NULL,
            dependency_manifest_id TEXT NOT NULL,
            visibility_manifest_id TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN (
                'pending_review','approved','rejected','changes_requested','published','stale'
            )),
            created_at TEXT NOT NULL
        )""")
        connection.execute("""CREATE TABLE IF NOT EXISTS validation_reports (
            report_id TEXT PRIMARY KEY,
            candidate_id TEXT NOT NULL REFERENCES candidates(candidate_id) ON DELETE CASCADE,
            report_type TEXT NOT NULL CHECK (report_type IN (
                'lint','source_verification','ai_review','agent_runtime'
            )),
            base_snapshot_id TEXT NOT NULL,
            candidate_snapshot_id TEXT NOT NULL,
            job_input_revision_set_id TEXT NOT NULL,
            candidate_evidence_revision_set_id TEXT NOT NULL,
            dependency_manifest_id TEXT NOT NULL,
            visibility_manifest_id TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN (
                'PASS','PARTIAL','BLOCKED','FAIL','UNKNOWN','NOT_RUN'
            )),
            agent_load_state TEXT CHECK (
                agent_load_state IS NULL OR agent_load_state IN ('loaded','not_loaded','unknown')
            ),
            report_path TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(candidate_id,report_type)
        )""")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_production_jobs_status_created ON production_jobs(status,created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_production_jobs_owner_kb ON production_jobs(owner_id,knowledge_base_id,created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_job_attempts_job_no ON job_attempts(job_id,attempt_no)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_job_events_job_cursor ON job_events(job_id,cursor)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_candidates_status_created ON candidates(status,created_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_validation_reports_candidate ON validation_reports(candidate_id,report_type)")
        connection.execute("""CREATE TRIGGER IF NOT EXISTS validation_reports_immutable_update
            BEFORE UPDATE ON validation_reports
            BEGIN
                SELECT RAISE(ABORT, 'validation reports are immutable');
            END""")
        connection.execute("""CREATE TRIGGER IF NOT EXISTS validation_reports_immutable_delete
            BEFORE DELETE ON validation_reports
            BEGIN
                SELECT RAISE(ABORT, 'validation reports are immutable');
            END""")

    @staticmethod
    def _browser_digest(token: str | None) -> str | None:
        if not token or not _BROWSER_TOKEN_RE.fullmatch(token):
            return None
        return hashlib.sha256(token.encode("ascii")).hexdigest()

    def browser_owner(self, token: str | None) -> str | None:
        digest = self._browser_digest(token)
        if digest is None:
            return None
        with self._connection() as connection:
            row = connection.execute("""SELECT owner_id FROM browser_identities
                WHERE token_hash=? AND revoked_at IS NULL AND expires_at>?""",
                (digest, _timestamp())).fetchone()
            return row["owner_id"] if row is not None else None

    def open_browser_identity(self, token: str | None) -> str:
        now = _now()
        timestamp = _timestamp(now)
        expiry = _timestamp(now + _BROWSER_TTL)
        digest = self._browser_digest(token)
        with self._transaction() as connection:
            if digest is not None:
                updated = connection.execute("""UPDATE browser_identities
                    SET last_seen_at=?,expires_at=?
                    WHERE token_hash=? AND revoked_at IS NULL AND expires_at>?""",
                    (timestamp, expiry, digest, timestamp))
                if updated.rowcount == 1:
                    return token
            fresh = secrets.token_urlsafe(32)
            connection.execute("""INSERT INTO browser_identities
                (owner_id,token_hash,created_at,last_seen_at,expires_at)
                VALUES (?,?,?,?,?)""",
                ("browser_" + uuid.uuid4().hex, self._browser_digest(fresh), timestamp, timestamp, expiry))
            return fresh

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            self._begin_write(connection)
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _append_event(
        connection: sqlite3.Connection,
        *,
        run_id: str,
        event_type: str,
        stage: str,
        message: str,
        level: Literal["info", "warning", "error"] = "info",
        created_at: str | None = None,
    ) -> None:
        cursor = int(
            connection.execute(
                "SELECT COALESCE(MAX(cursor), 0) + 1 FROM run_events WHERE run_id = ?",
                (run_id,),
            ).fetchone()[0]
        )
        connection.execute(
            """
            INSERT INTO run_events (
                event_id, run_id, cursor, event_type, stage, level, message, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"evt_{uuid.uuid4().hex}",
                run_id,
                cursor,
                event_type,
                stage,
                level,
                message[:500],
                created_at or _timestamp(),
            ),
        )

    @staticmethod
    def _get_row(connection: sqlite3.Connection, run_id: str, owner_id: str | None = None) -> sqlite3.Row:
        row = connection.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None or (owner_id is not None and row["owner_id"] != owner_id):
            raise RunNotFound("Run 不存在")
        return row

    @staticmethod
    def _public_run(row: sqlite3.Row) -> dict:
        return {
            "run_id": row["run_id"],
            "knowledge_base_id": row["knowledge_base_id"],
            "operation": row["operation"],
            "request": json.loads(row["request_json"]),
            "wiki_snapshot_id": row["wiki_snapshot_id"],
            "visibility_manifest_id": row["visibility_manifest_id"],
            "execution_status": row["execution_status"],
            "stage": row["stage"],
            "outcome": row["outcome"],
            "query_result": json.loads(row["query_result_json"]) if row["query_result_json"] else None,
            "cancel_requested_at": row["cancel_requested_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "started_at": row["started_at"],
            "completed_at": row["completed_at"],
        }

    def find_idempotent_run(self, request: RunCreateRequest, *, owner_id: str = _LEGACY_OWNER) -> dict | None:
        request_payload = {
            "contract_version": request.contract_version,
            "knowledge_base_id": request.knowledge_base_id,
            "operation": request.operation,
            "input": request.input.model_dump(mode="json", exclude_none=True),
        }
        request_json = json.dumps(
            request_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        request_digest = hashlib.sha256(request_json.encode("utf-8")).hexdigest()
        with self._connection() as connection:
            existing = connection.execute(
                """
                SELECT * FROM runs
                WHERE owner_id = ? AND knowledge_base_id = ? AND idempotency_key = ?
                """,
                (owner_id, request.knowledge_base_id, request.idempotency_key),
            ).fetchone()
        if existing is None:
            return None
        if existing["request_digest"] != request_digest:
            raise IdempotencyConflict("相同 idempotency_key 已用于不同请求内容")
        return self._public_run(existing)

    def create_run(
        self,
        request: RunCreateRequest,
        config_snapshot: dict,
        *, owner_id: str = _LEGACY_OWNER,
    ) -> tuple[dict, bool]:
        request_payload = {
            "contract_version": request.contract_version,
            "knowledge_base_id": request.knowledge_base_id,
            "operation": request.operation,
            "input": request.input.model_dump(mode="json", exclude_none=True),
        }
        request_json = json.dumps(
            request_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        request_digest = hashlib.sha256(request_json.encode("utf-8")).hexdigest()
        config_json = json.dumps(
            config_snapshot,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        now = _timestamp()

        with self._transaction() as connection:
            self._ensure_principal_owner(connection, owner_id)
            existing = connection.execute(
                """
                SELECT * FROM runs
                WHERE owner_id = ? AND knowledge_base_id = ? AND idempotency_key = ?
                """,
                (owner_id, request.knowledge_base_id, request.idempotency_key),
            ).fetchone()
            if existing is not None:
                if existing["request_digest"] != request_digest:
                    raise IdempotencyConflict(
                        "相同 idempotency_key 已用于不同请求内容"
                    )
                return self._public_run(existing), False

            chat_id = request.input.chat_id
            chat = self._chat_row(connection, chat_id, owner_id)
            if chat["knowledge_base_id"] != request.knowledge_base_id:
                raise RunStateConflict("会话不属于当前知识库", "CHAT_KB_MISMATCH")
            if chat["snapshot_id"] != request.input.snapshot_id:
                raise RunStateConflict("会话绑定其他 Wiki 快照，请新建会话", "CHAT_SNAPSHOT_CHANGED")
            last = self._last_chat_turn(connection, chat_id)
            if last is not None and last["execution_status"] not in {"completed", "failed", "cancelled", "interrupted"}:
                raise RunStateConflict("会话已有执行中的问题", "CHAT_BUSY")
            if last is not None and (last["execution_status"] != "completed" or not last["acp_session_id"]):
                raise RunStateConflict("上一轮未可靠结束，请新建会话", "CHAT_NOT_RESUMABLE")
            turn = last["turn"] + 1 if last else 1
            if turn > 100:
                raise RunStateConflict("会话达到 100 轮上限，请新建会话", "CHAT_LIMIT")
            run_id = f"run_{uuid.uuid4().hex}"
            connection.execute(
                """
                INSERT INTO runs (
                    run_id, owner_id, knowledge_base_id, operation, idempotency_key,
                    request_digest, request_json, config_snapshot_json,
                    wiki_snapshot_id, visibility_manifest_id,
                    execution_status, stage,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 'awaiting_runner', ?, ?)
                """,
                (
                    run_id,
                    owner_id,
                    request.knowledge_base_id,
                    request.operation,
                    request.idempotency_key,
                    request_digest,
                    request_json,
                    config_json,
                    request.input.snapshot_id,
                    chat["visibility_manifest_id"],
                    now,
                    now,
                ),
            )
            self._append_event(
                connection,
                run_id=run_id,
                event_type="run.queued",
                stage="awaiting_runner",
                message="问题已保存，等待 Query Worker 接管。",
                created_at=now,
            )
            connection.execute("INSERT INTO chat_turns(run_id,chat_id,turn) VALUES (?,?,?)", (run_id,chat_id,turn))
            row = self._get_row(connection, run_id)
            return self._public_run(row), True

    def _validate_deepquery_parent(
        self, connection: sqlite3.Connection, parent_run_id: str,
        knowledge_base_id: str, snapshot_id: str, owner_id: str | None = None,
    ) -> dict:
        row = self._get_row(connection, parent_run_id, owner_id)
        if row["operation"] != "deepquery" or row["knowledge_base_id"] != knowledge_base_id:
            raise RunStateConflict("追问必须引用同一知识库的 DeepQuery 调查", "DEEPQUERY_PARENT_INVALID")

        raw_source_ids: set[str] = set()

        def collect_raw_sources(parent_row: sqlite3.Row) -> dict:
            if parent_row["execution_status"] != "completed" or not parent_row["query_result_json"]:
                raise RunStateConflict(
                    "只能基于已完成的 DeepQuery 结果继续追问",
                    "DEEPQUERY_PARENT_NOT_READY",
                )
            parent_result = json.loads(parent_row["query_result_json"])
            if (
                parent_result.get("wiki_snapshot_id") != snapshot_id
                or (
                    parent_row["visibility_manifest_id"] is not None
                    and parent_result.get("visibility_manifest_id") != parent_row["visibility_manifest_id"]
                )
            ):
                raise RunStateConflict(
                    "追问必须沿用整条调查链的 Wiki Snapshot；快照变化后请新建调查",
                    "DEEPQUERY_PARENT_SNAPSHOT_CHANGED",
                )

            config = json.loads(parent_row["config_snapshot_json"])
            configured_sources = config.get("raw_sources")
            authorization = config.get("_authorization")
            if not isinstance(configured_sources, list) or not configured_sources:
                raise RunStateConflict(
                    "上轮 DeepQuery 缺少固定的 Raw Source 配置",
                    "DEEPQUERY_PARENT_AUTHORIZATION_MISSING",
                )
            configured_ids = []
            for source in configured_sources:
                source_id = source.get("id") if isinstance(source, dict) else None
                if not isinstance(source_id, str) or not source_id:
                    raise RunStateConflict(
                        "上轮 DeepQuery Raw Source 配置无效",
                        "DEEPQUERY_PARENT_AUTHORIZATION_INVALID",
                    )
                configured_ids.append(source_id)
            if (
                len(set(configured_ids)) != len(configured_ids)
                or not isinstance(authorization, dict)
                or authorization.get("principal_id") != parent_row["owner_id"]
            ):
                raise RunStateConflict(
                    "上轮 DeepQuery 缺少有效的 Principal 授权快照",
                    "DEEPQUERY_PARENT_AUTHORIZATION_MISSING",
                )

            pinned_ids = authorization.get("raw_source_ids")
            if (
                not isinstance(pinned_ids, list)
                or not pinned_ids
                or not all(isinstance(item, str) and item for item in pinned_ids)
                or len(set(pinned_ids)) != len(pinned_ids)
                or set(pinned_ids) != set(configured_ids)
            ):
                raise RunStateConflict(
                    "上轮 DeepQuery Raw 授权快照无效",
                    "DEEPQUERY_PARENT_AUTHORIZATION_INVALID",
                )

            result_sources = parent_result.get("raw_sources")
            if not isinstance(result_sources, list) or not result_sources:
                raise RunStateConflict(
                    "上轮 DeepQuery 缺少 Raw 授权来源记录，不能继续追问",
                    "DEEPQUERY_PARENT_AUTHORIZATION_MISSING",
                )
            result_ids = []
            for source in result_sources:
                source_id = source.get("source_id") if isinstance(source, dict) else None
                if not isinstance(source_id, str) or not source_id:
                    raise RunStateConflict(
                        "上轮 DeepQuery Raw 授权来源记录无效",
                        "DEEPQUERY_PARENT_AUTHORIZATION_INVALID",
                    )
                result_ids.append(source_id)
            if len(set(result_ids)) != len(result_ids) or set(result_ids) != set(pinned_ids):
                raise RunStateConflict(
                    "上轮 DeepQuery 结果与固定 Raw Source 授权不一致",
                    "DEEPQUERY_PARENT_AUTHORIZATION_INVALID",
                )

            citations = parent_result.get("citations", [])
            if not isinstance(citations, list):
                raise RunStateConflict(
                    "上轮 DeepQuery 引用列表无效",
                    "DEEPQUERY_PARENT_AUTHORIZATION_INVALID",
                )
            for citation in citations:
                source_id = citation.get("source_id") if isinstance(citation, dict) else None
                if not isinstance(source_id, str) or source_id not in pinned_ids:
                    raise RunStateConflict(
                        "上轮 DeepQuery 引用了授权快照之外的 Raw Source",
                        "DEEPQUERY_PARENT_AUTHORIZATION_INVALID",
                    )
            raw_source_ids.update(result_ids)
            return parent_result

        result = collect_raw_sources(row)
        depth = 1
        current = json.loads(row["request_json"]).get("input", {}).get("parent_run_id")
        while current:
            depth += 1
            if depth >= 8:
                raise RunStateConflict("单条 DeepQuery 调查链最多 8 轮，请新建调查", "DEEPQUERY_TURN_LIMIT")
            ancestor = self._get_row(connection, current, row["owner_id"])
            if ancestor["operation"] != "deepquery" or ancestor["knowledge_base_id"] != knowledge_base_id:
                raise RunStateConflict("DeepQuery 调查链包含无效的上轮记录", "DEEPQUERY_PARENT_INVALID")
            collect_raw_sources(ancestor)
            current = json.loads(ancestor["request_json"]).get("input", {}).get("parent_run_id")
        return {
            "run_id": row["run_id"],
            "question": json.loads(row["request_json"])["input"]["question"],
            "outcome": row["outcome"],
            "result": result,
            "raw_source_ids": sorted(raw_source_ids),
        }

    def get_deepquery_parent_context(
        self, parent_run_id: str, knowledge_base_id: str, snapshot_id: str,
        *, owner_id: str,
    ) -> dict:
        with self._read_transaction() as connection:
            return self._validate_deepquery_parent(
                connection, parent_run_id, knowledge_base_id, snapshot_id, owner_id,
            )

    def create_deepquery_run(
        self, request, config_snapshot: dict, *,
        visibility_manifest_id: str | None = None,
        owner_id: str = _LEGACY_OWNER,
    ) -> tuple[dict, bool]:
        payload = {
            "contract_version": request.contract_version,
            "knowledge_base_id": request.knowledge_base_id,
            "operation": request.operation,
            "input": request.input.model_dump(mode="json", exclude_none=True),
        }
        request_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        request_digest = hashlib.sha256(request_json.encode("utf-8")).hexdigest()
        config_json = json.dumps(config_snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        now = _timestamp()
        with self._transaction() as connection:
            self._ensure_principal_owner(connection, owner_id)
            if request.input.parent_run_id:
                parent = self._get_row(connection, request.input.parent_run_id, owner_id)
                self._validate_deepquery_parent(
                    connection, request.input.parent_run_id,
                    request.knowledge_base_id, request.input.snapshot_id, owner_id,
                )
                if (
                    parent["wiki_snapshot_id"] != request.input.snapshot_id
                    or parent["visibility_manifest_id"] != visibility_manifest_id
                ):
                    raise RunStateConflict(
                        "追问必须沿用父 Run 固定的 Wiki Snapshot 与 Visibility Manifest",
                        "DEEPQUERY_PARENT_VISIBILITY_CHANGED",
                    )
            existing = connection.execute(
                "SELECT * FROM runs WHERE owner_id=? AND knowledge_base_id=? AND idempotency_key=?",
                (owner_id, request.knowledge_base_id, request.idempotency_key),
            ).fetchone()
            if existing is not None:
                if existing["request_digest"] != request_digest:
                    raise IdempotencyConflict("相同 idempotency_key 已用于不同请求内容")
                return self._public_run(existing), False
            run_id = f"run_{uuid.uuid4().hex}"
            connection.execute(
                """INSERT INTO runs (
                    run_id,owner_id,knowledge_base_id,operation,idempotency_key,request_digest,
                    request_json,config_snapshot_json,wiki_snapshot_id,visibility_manifest_id,
                    execution_status,stage,created_at,updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,'queued','awaiting_runner',?,?)""",
                (run_id, owner_id, request.knowledge_base_id, request.operation, request.idempotency_key,
                 request_digest, request_json, config_json, request.input.snapshot_id,
                 visibility_manifest_id, now, now),
            )
            self._append_event(
                connection, run_id=run_id, event_type="run.queued",
                stage="awaiting_runner", message="DeepQuery 已保存，等待 DeepQuery Worker 接管。",
                created_at=now,
            )
            return self._public_run(self._get_row(connection, run_id)), True

    def complete_deepquery(self, run_id: str, worker_id: str, result: dict) -> dict:
        if not isinstance(result, dict) or result.get("outcome") not in _RUN_OUTCOMES:
            raise RunStateConflict("DeepQuery 结果结构无效")
        encoded = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > 1024 * 1024:
            raise RunStateConflict("DeepQuery 结果超过安全上限")
        now = _timestamp()
        with self._transaction() as connection:
            row = self._require_worker_lease(connection, run_id, worker_id, {"running"})
            if row["operation"] != "deepquery":
                raise RunStateConflict("不能使用 DeepQuery 结果完成其他操作")
            if (
                not row["wiki_snapshot_id"]
                or result.get("wiki_snapshot_id") not in {None, row["wiki_snapshot_id"]}
            ):
                raise RunStateConflict("DeepQuery 结果未绑定准确的 Wiki Snapshot")
            result["wiki_snapshot_id"] = row["wiki_snapshot_id"]
            if row["visibility_manifest_id"]:
                if result.get("visibility_manifest_id") not in {None, row["visibility_manifest_id"]}:
                    raise RunStateConflict("DeepQuery 结果的 Visibility Manifest 与 Run 不一致")
                result["visibility_manifest_id"] = row["visibility_manifest_id"]
                citations = result.get("citations", [])
                if not isinstance(citations, list) or any(not isinstance(item, dict) for item in citations):
                    raise RunStateConflict("DeepQuery Citation 列表无效")
                for citation in citations:
                    citation["wiki_snapshot_id"] = row["wiki_snapshot_id"]
                    citation["visibility_manifest_id"] = row["visibility_manifest_id"]
            encoded = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if len(encoded.encode("utf-8")) > 1024 * 1024:
                raise RunStateConflict("DeepQuery 结果超过安全上限")
            connection.execute(
                """UPDATE runs SET execution_status='completed',stage='finished',
                   outcome=?,query_result_json=?,completed_at=?,updated_at=?,
                   lease_owner=NULL,lease_expires_at=NULL WHERE run_id=?""",
                (result["outcome"], encoded, now, now, run_id),
            )
            self._append_event(
                connection, run_id=run_id, event_type="run.completed",
                stage="finished", message="DeepQuery 已结束。",
            )
            return self._public_run(self._get_row(connection, run_id))

    def get_run(self, run_id: str, *, owner_id: str | None = None) -> dict:
        with self._connection() as connection:
            row = self._get_row(connection, run_id, owner_id)
            return self._public_run(row)

    def get_run_config_snapshot(self, run_id: str, *, owner_id: str | None = None) -> dict:
        """Read the server-persisted configuration bound to a Run."""
        with self._connection() as connection:
            row = self._get_row(connection, run_id, owner_id)
            return json.loads(row["config_snapshot_json"])

    @staticmethod
    def _deepquery_session_rows(connection, knowledge_base_id: str, owner_id: str):
        rows = connection.execute(
            """SELECT run_id, request_json, execution_status, outcome, created_at, updated_at
               FROM runs WHERE owner_id=? AND knowledge_base_id=? AND operation='deepquery'
               ORDER BY created_at ASC, run_id ASC""",
            (owner_id, knowledge_base_id),
        ).fetchall()
        indexed = {row["run_id"]: row for row in rows}
        roots = []
        children: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            request = json.loads(row["request_json"])
            parent_id = request.get("input", {}).get("parent_run_id")
            if parent_id and parent_id in indexed:
                children.setdefault(parent_id, []).append(row)
            elif not parent_id:
                roots.append(row)
        return indexed, children, roots

    @staticmethod
    def _deepquery_session_chain(
        indexed: dict[str, sqlite3.Row],
        children: dict[str, list[sqlite3.Row]],
        root_id: str,
    ) -> list[str]:
        chain = [root_id]
        while len(chain) < 8:
            options = children.get(chain[-1], [])
            if not options:
                break
            latest = max(options, key=lambda row: (row["created_at"], row["run_id"]))
            if latest["run_id"] not in indexed or latest["run_id"] in chain:
                break
            chain.append(latest["run_id"])
        return chain

    def list_deepquery_sessions(self, knowledge_base_id: str, *, owner_id: str = _LEGACY_OWNER) -> list[dict]:
        with self._connection() as connection:
            indexed, children, roots = self._deepquery_session_rows(connection, knowledge_base_id, owner_id)
            activity = []
            for root in roots:
                chain = self._deepquery_session_chain(indexed, children, root["run_id"])
                activity.append((root, indexed[chain[-1]], len(chain)))
            activity.sort(key=lambda item: (item[1]["created_at"], item[0]["run_id"]), reverse=True)
            sessions = []
            for root, latest, turn_count in activity[:100]:
                root_input = json.loads(root["request_json"])["input"]
                sessions.append({
                    "session_id": root["run_id"],
                    "knowledge_base_id": knowledge_base_id,
                    "snapshot_id": root_input["snapshot_id"],
                    "title": root_input["question"],
                    "created_at": root["created_at"],
                    "updated_at": latest["updated_at"],
                    "last_activity_at": latest["created_at"],
                    "latest_run_id": latest["run_id"],
                    "execution_status": latest["execution_status"],
                    "outcome": latest["outcome"],
                    "turn_count": turn_count,
                })
            return sessions

    def get_deepquery_session(self, knowledge_base_id: str, session_id: str, *, owner_id: str = _LEGACY_OWNER) -> dict:
        with self._read_transaction() as connection:
            indexed, children, _ = self._deepquery_session_rows(connection, knowledge_base_id, owner_id)
            root = indexed.get(session_id)
            if root is None or json.loads(root["request_json"]).get("input", {}).get("parent_run_id"):
                raise RunNotFound("DeepQuery 会话不存在")
            chain = self._deepquery_session_chain(indexed, children, session_id)
            placeholders = ",".join("?" for _ in chain)
            rows = connection.execute(
                f"SELECT * FROM runs WHERE run_id IN ({placeholders})",
                tuple(chain),
            ).fetchall()
            full_runs = {row["run_id"]: self._public_run(row) for row in rows}
            root_input = json.loads(root["request_json"])["input"]
            latest = indexed[chain[-1]]
            return {
                "session_id": session_id,
                "knowledge_base_id": knowledge_base_id,
                "snapshot_id": root_input["snapshot_id"],
                "title": root_input["question"],
                "created_at": root["created_at"],
                "updated_at": latest["updated_at"],
                "latest_run_id": latest["run_id"],
                "execution_status": latest["execution_status"],
                "outcome": latest["outcome"],
                "turn_count": len(chain),
                "runs": [full_runs[run_id] for run_id in chain],
            }

    def list_events(self, run_id: str, *, cursor: int = 0, limit: int = 100, owner_id: str | None = None) -> dict:
        with self._read_transaction() as connection:
            self._get_row(connection, run_id, owner_id)
            rows = connection.execute(
                """
                SELECT event_id, run_id, cursor, event_type, stage, level, message, created_at
                FROM run_events
                WHERE run_id = ? AND cursor > ?
                ORDER BY cursor ASC
                LIMIT ?
                """,
                (run_id, cursor, limit + 1),
            ).fetchall()
        has_more = len(rows) > limit
        selected = rows[:limit]
        events = [dict(row) for row in selected]
        next_cursor = events[-1]["cursor"] if events else cursor
        return {
            "run_id": run_id,
            "events": events,
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    def request_cancel(self, run_id: str, *, owner_id: str | None = None) -> dict:
        now = _timestamp()
        with self._transaction() as connection:
            row = self._get_row(connection, run_id, owner_id)
            status = row["execution_status"]
            if status in {"cancelled", "cancel_requested"}:
                return self._public_run(row)
            if status == "queued":
                connection.execute(
                    """
                    UPDATE runs
                    SET execution_status = 'cancelled', stage = 'cancelled',
                        updated_at = ?, completed_at = ?
                    WHERE run_id = ?
                    """,
                    (now, now, run_id),
                )
                self._append_event(
                    connection,
                    run_id=run_id,
                    event_type="run.cancelled",
                    stage="cancelled",
                    message="任务尚未开始执行，已取消。",
                    created_at=now,
                )
            elif status in {"starting", "running"}:
                connection.execute(
                    """
                    UPDATE runs
                    SET execution_status = 'cancel_requested', stage = 'cancellation_requested',
                        cancel_requested_at = ?, updated_at = ?
                    WHERE run_id = ?
                    """,
                    (now, now, run_id),
                )
                self._append_event(
                    connection,
                    run_id=run_id,
                    event_type="run.cancel_requested",
                    stage="cancellation_requested",
                    message="已记录取消请求；Runner 需要在安全检查点确认停止。",
                    created_at=now,
                )
            else:
                raise RunStateConflict(
                    "Run 已进入终态，不能再请求取消。",
                    code="RUN_NOT_CANCELLABLE",
                )
            return self._public_run(self._get_row(connection, run_id))

    def claim_next_run(self, worker_id: str, *, lease_seconds: int = 30,
                       operation: Literal["query", "deepquery"] = "query") -> dict | None:
        """Atomically claim the oldest queued run for one isolated operation."""
        if operation not in {"query", "deepquery"}:
            raise ValueError("Worker operation 不支持")
        if not _WORKER_ID_RE.fullmatch(worker_id):
            raise ValueError("worker_id 格式无效")
        if not 5 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds 必须在 5 到 3600 秒之间")
        with self._transaction() as connection:
            now_dt = _now()
            now = _timestamp(now_dt)
            expires = _timestamp(now_dt + timedelta(seconds=lease_seconds))
            row = connection.execute(
                """SELECT * FROM runs WHERE execution_status = 'queued' AND operation = ?
                   AND (? = 'deepquery' OR EXISTS (
                       SELECT 1 FROM chat_turns t WHERE t.run_id=runs.run_id
                   ))
                   ORDER BY created_at ASC, run_id ASC LIMIT 1""",
                (operation, operation),
            ).fetchone()
            if row is None:
                return None
            run_id = row["run_id"]
            connection.execute(
                """
                UPDATE runs
                SET execution_status = 'starting', stage = 'starting',
                    lease_owner = ?, lease_expires_at = ?, started_at = ?, updated_at = ?
                WHERE run_id = ? AND execution_status = 'queued'
                """,
                (worker_id, expires, now, now, run_id),
            )
            self._append_event(
                connection,
                run_id=run_id,
                event_type="run.claimed",
                stage="starting",
                message=("DeepQuery Worker" if operation == "deepquery" else "Query Worker") + " 已接管任务。",
                created_at=now,
            )
            return self._public_run(self._get_row(connection, run_id))

    @staticmethod
    def _require_worker_lease(
        connection: sqlite3.Connection,
        run_id: str,
        worker_id: str,
        allowed_statuses: set[str],
    ) -> sqlite3.Row:
        row = RunStore._get_row(connection, run_id)
        lease_expires_at = row["lease_expires_at"]
        if (
            row["lease_owner"] != worker_id
            or row["execution_status"] not in allowed_statuses
            or lease_expires_at is None
            or lease_expires_at <= _timestamp()
        ):
            raise RunStateConflict(
                "Runner 执行租约已失效或 Run 状态不允许此操作。",
                code="RUN_LEASE_LOST",
            )
        return row

    def heartbeat(self, run_id: str, worker_id: str, *, lease_seconds: int = 30) -> dict:
        if not 5 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds 必须在 5 到 3600 秒之间")
        with self._transaction() as connection:
            now_dt = _now()
            now = _timestamp(now_dt)
            expires = _timestamp(now_dt + timedelta(seconds=lease_seconds))
            self._require_worker_lease(
                connection,
                run_id,
                worker_id,
                {"starting", "running", "cancel_requested"},
            )
            connection.execute(
                "UPDATE runs SET lease_expires_at = ?, updated_at = ? WHERE run_id = ?",
                (expires, now, run_id),
            )
            return self._public_run(self._get_row(connection, run_id))

    def mark_running(self, run_id: str, worker_id: str) -> dict:
        now = _timestamp()
        with self._transaction() as connection:
            row = self._require_worker_lease(
                connection, run_id, worker_id, {"starting"}
            )
            connection.execute(
                "UPDATE runs SET execution_status = 'running', stage = 'running', updated_at = ? WHERE run_id = ?",
                (now, run_id),
            )
            self._append_event(
                connection,
                run_id=run_id,
                event_type="run.started",
                stage="running",
                message="Runner 已开始执行任务。",
                created_at=now,
            )
            return self._public_run(self._get_row(connection, run_id))

    def append_progress(
        self,
        run_id: str,
        worker_id: str,
        *,
        stage: str,
        message: str,
        level: Literal["info", "warning", "error"] = "info",
    ) -> dict:
        if not _STAGE_RE.fullmatch(stage):
            raise ValueError("stage 格式无效")
        if not message.strip() or len(message) > 500:
            raise ValueError("message 必须为 1 到 500 个字符")
        now = _timestamp()
        with self._transaction() as connection:
            row = self._require_worker_lease(
                connection,
                run_id,
                worker_id,
                {"starting", "running", "cancel_requested"},
            )
            connection.execute(
                "UPDATE runs SET stage = ?, updated_at = ? WHERE run_id = ?",
                (stage, now, run_id),
            )
            self._append_event(
                connection,
                run_id=run_id,
                event_type="run.progress",
                stage=stage,
                message=message,
                level=level,
                created_at=now,
            )
            return self._public_run(self._get_row(connection, run_id))

    def fail_run(self, run_id: str, worker_id: str, *, message: str) -> dict:
        if not message.strip() or len(message) > 500:
            raise ValueError("message 必须为 1 到 500 个字符")
        now = _timestamp()
        with self._transaction() as connection:
            self._require_worker_lease(
                connection,
                run_id,
                worker_id,
                {"starting", "running", "cancel_requested"},
            )
            connection.execute(
                """
                UPDATE runs
                SET execution_status = 'failed', stage = 'failed', outcome = 'FAIL',
                    updated_at = ?, completed_at = ?,
                    lease_owner = NULL, lease_expires_at = NULL
                WHERE run_id = ?
                """,
                (now, now, run_id),
            )
            self._append_event(
                connection,
                run_id=run_id,
                event_type="run.failed",
                stage="failed",
                message=message,
                level="error",
                created_at=now,
            )
            return self._public_run(self._get_row(connection, run_id))

    def acknowledge_cancel(self, run_id: str, worker_id: str) -> dict:
        now = _timestamp()
        with self._transaction() as connection:
            self._require_worker_lease(
                connection, run_id, worker_id, {"cancel_requested"}
            )
            connection.execute(
                """
                UPDATE runs
                SET execution_status = 'cancelled', stage = 'cancelled',
                    updated_at = ?, completed_at = ?,
                    lease_owner = NULL, lease_expires_at = NULL
                WHERE run_id = ?
                """,
                (now, now, run_id),
            )
            self._append_event(
                connection,
                run_id=run_id,
                event_type="run.cancelled",
                stage="cancelled",
                message="Runner 已在安全检查点确认取消。",
                created_at=now,
            )
            return self._public_run(self._get_row(connection, run_id))

    def interrupt_expired_leases(self, *, now: datetime | None = None) -> int:
        current = _timestamp(now)
        # Polling a healthy run should not acquire a write transaction.
        with self._connection() as connection:
            expired = connection.execute("SELECT 1 FROM runs WHERE execution_status IN ('starting','running','cancel_requested') AND lease_expires_at <= ? LIMIT 1", (current,)).fetchone()
        if expired is None:
            return 0
        with self._transaction() as connection:
            rows = connection.execute(
                """
                SELECT run_id FROM runs
                WHERE execution_status IN ('starting', 'running', 'cancel_requested')
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= ?
                """,
                (current,),
            ).fetchall()
            for row in rows:
                run_id = row["run_id"]
                connection.execute(
                    """
                    UPDATE runs
                    SET execution_status = 'interrupted', stage = 'interrupted',
                        outcome = 'BLOCKED', updated_at = ?, completed_at = ?,
                        lease_owner = NULL, lease_expires_at = NULL
                    WHERE run_id = ?
                    """,
                    (current, current, run_id),
                )
                self._append_event(
                    connection,
                    run_id=run_id,
                    event_type="run.interrupted",
                    stage="interrupted",
                    message="Runner 租约过期，任务被标记为中断；请确认 Agent 已停止后新建会话。",
                    level="warning",
                    created_at=current,
                )
            return len(rows)

    def turn_inputs(self, run_id: str, worker_id: str) -> tuple[dict, dict]:
        with self._transaction() as connection:
            row = self._require_worker_lease(connection, run_id, worker_id, {"starting"})
            return json.loads(row["request_json"]), json.loads(row["config_snapshot_json"])

    def run_principal_id(self, run_id: str, worker_id: str) -> str | None:
        """Return the authenticated Principal bound to a claimed Run, if any."""
        with self._transaction() as connection:
            row = self._require_worker_lease(connection, run_id, worker_id, {"starting"})
            owner_id = row["owner_id"]
        if (
            isinstance(owner_id, str)
            and len(owner_id) == 42
            and owner_id.startswith("principal_")
            and all(char in "0123456789abcdef" for char in owner_id[10:])
        ):
            return owner_id
        return None

    def announce_query_worker(self, worker_id: str) -> None:
        if not _WORKER_ID_RE.fullmatch(worker_id):
            raise ValueError("worker_id 格式无效")
        with self._transaction() as connection:
            connection.execute("DELETE FROM query_workers WHERE expires_at <= ?", (_timestamp(),))
            connection.execute(
                "INSERT INTO query_workers(worker_id, expires_at) VALUES (?, ?) "
                "ON CONFLICT(worker_id) DO UPDATE SET expires_at=excluded.expires_at",
                (worker_id, _timestamp(_now() + timedelta(seconds=30))),
            )

    def announce_deepquery_worker(self, worker_id: str) -> None:
        if not _WORKER_ID_RE.fullmatch(worker_id):
            raise ValueError("worker_id 格式无效")
        with self._transaction() as connection:
            connection.execute("DELETE FROM deepquery_workers WHERE expires_at <= ?", (_timestamp(),))
            connection.execute(
                "INSERT INTO deepquery_workers(worker_id, expires_at) VALUES (?, ?) "
                "ON CONFLICT(worker_id) DO UPDATE SET expires_at=excluded.expires_at",
                (worker_id, _timestamp(_now() + timedelta(seconds=30))),
            )

    def withdraw_deepquery_worker(self, worker_id: str) -> None:
        with self._transaction() as connection:
            connection.execute("DELETE FROM deepquery_workers WHERE worker_id = ?", (worker_id,))

    def deepquery_worker_available(self, worker_id: str | None = None) -> bool:
        with self._connection() as connection:
            return connection.execute(
                "SELECT 1 FROM deepquery_workers WHERE expires_at > ? "
                "AND (? IS NULL OR worker_id = ?) LIMIT 1",
                (_timestamp(), worker_id, worker_id),
            ).fetchone() is not None

    def withdraw_query_worker(self, worker_id: str) -> None:
        with self._transaction() as connection:
            connection.execute("DELETE FROM query_workers WHERE worker_id = ?", (worker_id,))

    def query_worker_available(self, worker_id: str | None = None) -> bool:
        with self._connection() as connection:
            return connection.execute(
                "SELECT 1 FROM query_workers WHERE expires_at > ? AND (? IS NULL OR worker_id = ?) LIMIT 1",
                (_timestamp(), worker_id, worker_id),
            ).fetchone() is not None

    def complete_query(self, run_id: str, worker_id: str, result: dict, *, acp_session_id: str | None = None, cwd: str | None = None) -> dict:
        from .query_contract import QueryResult
        validated = QueryResult.model_validate(result)
        now = _timestamp()
        with self._transaction() as connection:
            row = self._require_worker_lease(connection, run_id, worker_id, {"running"})
            chat = connection.execute("""SELECT c.snapshot_id,c.visibility_manifest_id FROM chat_turns t
                JOIN chat_sessions c ON c.chat_id=t.chat_id WHERE t.run_id=?""", (run_id,)).fetchone()
            if (
                chat is None
                or validated.snapshot_id != chat["snapshot_id"]
                or row["wiki_snapshot_id"] != chat["snapshot_id"]
                or row["visibility_manifest_id"] != chat["visibility_manifest_id"]
            ):
                raise RunStateConflict("Query 结果未绑定准确的 Snapshot / Visibility Manifest")
            result_payload = validated.model_dump(mode="json")
            if row["visibility_manifest_id"]:
                result_payload["visibility_manifest_id"] = row["visibility_manifest_id"]
                result_payload["citations"] = [
                    {
                        **citation,
                        "snapshot_id": row["wiki_snapshot_id"],
                        "visibility_manifest_id": row["visibility_manifest_id"],
                    }
                    for citation in result_payload["citations"]
                ]
            encoded_result = json.dumps(result_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            connection.execute(
                """UPDATE runs SET execution_status='completed', stage='finished',
                   outcome=?, query_result_json=?, completed_at=?, updated_at=?,
                   lease_owner=NULL, lease_expires_at=NULL WHERE run_id=?""",
                (validated.outcome, encoded_result, now, now, run_id),
            )
            connection.execute("UPDATE chat_turns SET acp_session_id=?, cwd=?, preview='' WHERE run_id=?",
                               (acp_session_id, cwd, run_id))
            self._append_event(connection, run_id=run_id, event_type="run.completed",
                               stage="finished", message="Query 已结束，结果与快照绑定。")
            return self._public_run(self._get_row(connection, run_id))


    @staticmethod
    def _chat_row(connection, chat_id, owner_id: str | None = None):
        row = connection.execute("SELECT * FROM chat_sessions WHERE chat_id=?", (chat_id,)).fetchone()
        if row is None or (owner_id is not None and row["owner_id"] != owner_id):
            raise RunNotFound("Chat 会话不存在")
        return row

    @staticmethod
    def _last_chat_turn(connection, chat_id):
        return connection.execute("""SELECT r.*, t.turn, t.acp_session_id, t.cwd
            FROM chat_turns t JOIN runs r ON r.run_id=t.run_id
            WHERE t.chat_id=? ORDER BY t.turn DESC LIMIT 1""", (chat_id,)).fetchone()

    @staticmethod
    def _ensure_principal_owner(connection: sqlite3.Connection, owner_id: str) -> None:
        """Register a Principal-backed owner in the legacy owner FK namespace.

        The row has no browser token hash, so it cannot be resolved from a browser
        identity cookie. It exists only to preserve owner-scoped Run / Chat FKs.
        """
        if not (
            isinstance(owner_id, str)
            and len(owner_id) == 42
            and owner_id.startswith("principal_")
            and all(char in "0123456789abcdef" for char in owner_id[10:])
        ):
            return
        user_id = "user_" + owner_id[10:]
        user = connection.execute(
            "SELECT 1 FROM users WHERE user_id=? AND enabled=1", (user_id,)
        ).fetchone()
        if user is None:
            raise RunStoreError("Run Owner 对应的本地账号不存在或已禁用")
        now = _timestamp()
        connection.execute(
            """INSERT INTO browser_identities
               (owner_id,token_hash,created_at,last_seen_at,expires_at,revoked_at)
               VALUES (?,NULL,?,?,?,NULL)
               ON CONFLICT(owner_id) DO NOTHING""",
            (owner_id, now, now, "9999-12-31T23:59:59.999Z"),
        )

    def create_chat(
        self, knowledge_base_id: str, snapshot_id: str, *,
        visibility_manifest_id: str | None = None,
        owner_id: str = _LEGACY_OWNER,
    ) -> dict:
        chat_id = "chat_" + uuid.uuid4().hex
        with self._transaction() as connection:
            self._ensure_principal_owner(connection, owner_id)
            connection.execute(
                """INSERT INTO chat_sessions
                   (chat_id,knowledge_base_id,snapshot_id,visibility_manifest_id,created_at,owner_id)
                   VALUES (?,?,?,?,?,?)""",
                (chat_id, knowledge_base_id, snapshot_id, visibility_manifest_id, _timestamp(), owner_id),
            )
        return self.get_chat(chat_id, owner_id=owner_id)

    def list_chats(self, knowledge_base_id: str, *, owner_id: str = _LEGACY_OWNER) -> list[dict]:
        with self._connection() as connection:
            rows = connection.execute("""SELECT c.*,
                (SELECT json_extract(r.request_json, '$.input.question')
                 FROM chat_turns t JOIN runs r ON r.run_id=t.run_id
                 WHERE t.chat_id=c.chat_id ORDER BY t.turn LIMIT 1) AS title,
                COALESCE((SELECT r.created_at
                 FROM chat_turns t JOIN runs r ON r.run_id=t.run_id
                 WHERE t.chat_id=c.chat_id ORDER BY t.turn DESC LIMIT 1), c.created_at) AS last_activity_at
                FROM chat_sessions c WHERE owner_id=? AND knowledge_base_id=?
                ORDER BY last_activity_at DESC, chat_id DESC LIMIT 100""", (owner_id, knowledge_base_id)).fetchall()
            return [{k: row[k] for k in row.keys() if k != 'owner_id'} for row in rows]

    def get_chat(self, chat_id: str, *, after_turn: int = 0, owner_id: str | None = None) -> dict:
        with self._read_transaction() as connection:
            chat = dict(self._chat_row(connection, chat_id, owner_id))
            chat.pop("owner_id")
            last = connection.execute("""SELECT t.turn, t.acp_session_id, r.execution_status
                FROM chat_turns t JOIN runs r ON r.run_id=t.run_id
                WHERE t.chat_id=? ORDER BY t.turn DESC LIMIT 1""", (chat_id,)).fetchone()
            count = last["turn"] if last else 0
            terminal = {"completed", "failed", "cancelled", "interrupted"}
            # Clients may omit only immutable, terminal turns. Reset an invalid
            # cursor to a full snapshot rather than silently omit active work.
            if (after_turn < 0 or after_turn > count or
                    (last is not None and after_turn == count and last["execution_status"] not in terminal)):
                after_turn = 0
            rows = connection.execute("""SELECT r.*, t.turn, t.preview, t.acp_session_id,
                (SELECT e.message FROM run_events e WHERE e.run_id=r.run_id
                 AND e.event_type IN ('run.failed','run.interrupted') ORDER BY e.cursor DESC LIMIT 1) AS failure_message
                FROM chat_turns t JOIN runs r ON r.run_id=t.run_id
                WHERE t.chat_id=? AND t.turn>? ORDER BY t.turn""", (chat_id, after_turn)).fetchall()
            turns = []
            for row in rows:
                public = self._public_run(row)
                public["turn"] = row["turn"]
                public["failure_message"] = row["failure_message"] if row["execution_status"] in {"failed", "interrupted"} else None
                public["preview"] = row["preview"] if row["execution_status"] not in terminal else ""
                turns.append(public)
            chat["after_turn"] = after_turn
            chat["turn_count"] = count
            chat["active"] = last is not None and last["execution_status"] not in terminal
            chat["can_continue"] = count < 100 and (last is None or (
                last["execution_status"] == "completed" and bool(last["acp_session_id"])))
            chat["turns"] = turns
            return chat

    def chat_context(self, run_id: str, worker_id: str) -> dict:
        with self._transaction() as connection:
            self._require_worker_lease(connection, run_id, worker_id, {"starting"})
            turn = connection.execute("SELECT * FROM chat_turns WHERE run_id=?", (run_id,)).fetchone()
            if turn is None:
                raise RunStateConflict("执行不属于 Chat 会话")
            session = connection.execute(
                "SELECT snapshot_id, visibility_manifest_id FROM chat_sessions WHERE chat_id=?",
                (turn["chat_id"],),
            ).fetchone()
            previous = connection.execute("""SELECT t.acp_session_id, t.cwd, r.execution_status
                FROM chat_turns t JOIN runs r ON r.run_id=t.run_id
                WHERE t.chat_id=? AND t.turn=?""", (turn["chat_id"], turn["turn"] - 1)).fetchone()
            if turn["turn"] > 1 and (previous is None or previous["execution_status"] != "completed"
                                    or not previous["acp_session_id"] or not previous["cwd"]):
                raise RunStateConflict("上轮 ACP 会话不能恢复")
            return {
                "chat_id": turn["chat_id"],
                "snapshot_id": session["snapshot_id"] if session else None,
                "visibility_manifest_id": session["visibility_manifest_id"] if session else None,
                "expected_session": previous["acp_session_id"] if previous else None,
                "cwd": previous["cwd"] if previous else None,
            }

    def update_chat_preview(self, run_id: str, worker_id: str, preview: str) -> None:
        with self._transaction() as connection:
            self._require_worker_lease(connection, run_id, worker_id, {"running"})
            connection.execute("UPDATE chat_turns SET preview=? WHERE run_id=?", (preview[:40000], run_id))



# Web-only process-local cache; connections remain short-lived per operation.
# Re-check the authorized path and file identity on every lookup. A missing or
# replaced database is initialized again; failed initialization is never cached.
_web_store_lock = threading.Lock()
_web_store_entry: tuple[tuple, RunStore] | None = None


def _database_identity(path: Path) -> tuple | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return (str(path), info.st_dev, info.st_ino,
            getattr(info, "st_birthtime", None))


def web_run_store(workspace_root: Path) -> RunStore:
    global _web_store_entry
    with _web_store_lock:
        path = _workspace_store_path(workspace_root)
        identity = _database_identity(path)
        if identity is not None and _web_store_entry is not None and _web_store_entry[0] == identity:
            return _web_store_entry[1]
        store = RunStore(path)
        identity = _database_identity(path)
        if identity is None:
            raise RunStoreError("Run Store 初始化后数据库不存在")
        _web_store_entry = (identity, store)
        return store
